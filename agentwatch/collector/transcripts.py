"""Transcripts de Claude Code : sessions completes importees sans hooks (contrats C1 a C6), et lecture de l'usage.

# * Le hook ne recoit aucun compte de tokens et ne voit rien d'une session anterieure a son installation ; le
#   transcript JSONL que le client ecrit de toute facon contient tout (voir claude_reader). Lecture seule, jamais
#   dans le hook ; le fichier n'est jamais modifie.
# * Decouverte : `<projets>/<slug>/<session>.jsonl` (fil principal), `<slug>/<session>/subagents/**/agent-*.jsonl`
#   (sous-agents, avec leur `agent-*.meta.json`) et `<slug>/<session>/subagents/model-calls/*.record` (requetes au modele
#   hors conversation : resumes de compaction, comptes avec le fil principal, voir CR.ModelCallsReader). Tout chemin passe par `longpath` : 265 transcripts de sous-agents
#   sur 847 (et 1 fil principal sur 114) atteignent 260 caracteres (releve du 2026-12-07) et etaient ignores en silence.
# * Import incremental (`import_changed`) : `<home>/import/claude-transcripts.json` (index : signature
#   taille + date de chaque fichier, octet lu, requete encore ouverte) ; l'etat de lecture de chaque fichier est a
#   part (`<home>/import/claude-transcripts/`), un passage sans changement ne lit que l'index et la liste des dossiers.
#   Evenements ecrits en un segment JSONL par session et par passage (`_Writer`, `EventStore.write_import_lines`).
# * Session deja suivie par les hooks : rien n'est double (contrat C4) ; s'ajoutent l'usage, l'inventaire du contexte,
#   les messages, et les appels (ou la moitie d'appel), debuts de session, tours, compactions et sous-agents que les
#   hooks n'ont pas ecrits (`CR.HookSeen`). Hooks lances en arriere-plan : un debut ou une fin d'appel qu'ils n'ont pas
#   encore ecrit est retenu `transcripts.hook_grace_s` (30 s) puis ecrit seulement s'ils ne l'ont toujours pas.
# * Reprise ou bifurcation : l'historique recopie au debut du transcript est marque `inherited_from_parent` et hors des
#   totaux (contrat C7, `_lineage`) ; le sens de la copie se lit dans le contenu (requetes, puis lignes), pas dans les
#   dates des fichiers.
# * `parse_transcript`, `attribute_calls`, `totals` : lecture historique de l'usage par requete (inspection,
#   claude_context, exemples), inchangee.
# ! Seuls des nombres, des identifiants et des empreintes sont extraits : jamais le texte des invites, des reponses ni
#   des resultats d'outils.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from agentwatch import CLIENT_CLAUDE_CODE
from agentwatch.collector import claude_reader as CR
from agentwatch.collector import privacy as P
from agentwatch.collector.claude_reader import as_count as _int
from agentwatch.collector.rollout_io import iso_to_ns
from agentwatch.collector.store import (ORIGIN_HOOKS, SEGMENTS_DIRNAME, SPOOL_DIRNAME, EventStore, atomic_write_json,
                                        encode_import_event, event_origin, longpath, session_key, shortpath,
                                        spool_name_info)
from agentwatch.core import normalize as N
from agentwatch.core import schema as S
from agentwatch.core.correlate import SessionView

METHOD = ("part de l'entree non mise en cache de la requete qui a consomme le resultat (partagee entre les resultats "
          "consommes ensemble) + part de la sortie de la requete qui a emis l'appel ; inclut ce qui s'est ajoute au "
          "contexte au meme moment")
STATE_DIRNAME, STATE_FILENAME, STATES_DIRNAME = "import", "claude-transcripts.json", "claude-transcripts"
INDEX_VERSION = 1
# * Version du lecteur, gardee dans l'entree d'index de chaque fichier (`reader`) : celle qui a ecrit ses premiers
#   evenements. Un fichier lu par une version anterieure garde ses anciens evenements (le premier evenement d'un
#   identifiant gagne) : `agentwatch reimport` met ses segments de cote et relit sa session (collector/reimport.py).
#   A augmenter quand une correction change les evenements de lignes deja lues. 2 : sens d'une reprise lu dans les
#   requetes, etat d'echec d'une reponse MCP, liens des sous-agents de workflow et des fils lances, messages JSON.
READER_VERSION = 2
SEGMENT_SUFFIX = "-transcript"
MODEL_CALLS_DIRNAME = "model-calls"        # * `<session>/subagents/model-calls/*.record` : requetes hors conversation
FLUSH_EVENTS = 20_000                      # * evenements gardes en memoire (encodes) avant d'ecrire un segment
FLUSH_BYTES = 16 * 1024 * 1024             # * ... ou octets de leurs lignes (`_Writer`)
_SLUG_RE = re.compile(r"[^A-Za-z0-9]")
# (cle AgentWatch, cle du transcript)
_USAGE_KEYS: tuple[tuple[str, str], ...] = (("input_tokens", "input_tokens"), ("cache_creation_tokens", "cache_creation_input_tokens"),
                                            ("cache_read_tokens", "cache_read_input_tokens"), ("output_tokens", "output_tokens"))
_MAX_WARNINGS = 5
AGENTS_PER_MARKER = 32                     # * totaux de sous-agents par marqueur de session (~1 Ko chacun, C3)
SESSION_USAGE_S = 60.0                     # * session active : son total (C3) reecrit au plus toutes les 60 s
HEAD_SCAN_BYTES = 4 * 1024 * 1024          # * premiere requete d'un transcript cherchee dans ses 4 premiers Mo
_UUID_RE = re.compile(rb'"uuid"\s*:\s*"([^"\\]{1,80})"')
_IMPORT_SUFFIXES = (SEGMENT_SUFFIX + ".jsonl", "-rollout.jsonl")
_HOOK_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_HEAD_CACHE: dict[str, tuple[int, str | None]] = {}
_UUID_CACHE: dict[tuple[tuple[str, int, int], ...], set[str]] = {}
_PROFILE_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_INDEX_CACHE: dict[str, tuple[tuple[int, int] | None, dict[str, Any]]] = {}
_SAVED_AT: dict[str, float] = {}
_DIRTY: set[str] = set()           # * index modifie en memoire, ecriture differee (`_commit_index`) : `flush_index`


def _section(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    v = cfg.get(name)
    return v if isinstance(v, dict) else {}


def _setting(cfg: dict[str, Any], name: str, default: float) -> float:
    try:
        v = float(_section(cfg, "transcripts").get(name, default))
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def claude_projects_dir(cfg: dict[str, Any]) -> Path:
    custom = _section(cfg, "transcripts").get("claude_projects_dir")
    return Path(os.path.expanduser(str(custom))) if custom else Path.home() / ".claude" / "projects"


def project_slug(project_dir: str) -> str:
    """Nom du dossier de transcripts d'un projet : tout caractere non alphanumerique devient '-'
    (observe : G:\\UnrealEngine\\Unearthed -> G--UnrealEngine-Unearthed)."""
    return _SLUG_RE.sub("-", N._expand_tilde(project_dir))


# --------------------------------------------------------------------------- decouverte
def _entries(path: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(longpath(path)) as it:
            return list(it)
    except OSError:
        return []


def _rel(path: str, root: str) -> str:
    """Cle relative (separateur '/') d'un chemin construit sous `root` par `scandir`."""
    # * simple decoupe du prefixe : `relpath` (normcase de chaque composant) coutait ~40 % d'un passage sans
    #   nouveaute du collecteur continu (un millier de fichiers, toutes les 10 s)
    prefix = root.rstrip("\\/") + os.sep
    rel = path[len(prefix):] if path.startswith(prefix) else os.path.relpath(path, root)
    return rel.replace("\\", "/")


def _file_row(e: os.DirEntry[str], root: str, kind: str, session_id: str, agent_id: str | None) -> dict[str, Any] | None:
    try:
        st = e.stat()
    except OSError:
        return None
    path = shortpath(e.path)
    return {"key": _rel(path, root), "path": path, "kind": kind, "session_id": session_id, "agent_id": agent_id,
            "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns), "meta_path": None}


def _subagent_rows(sdir: str, root: str, session_id: str, out: dict[str, dict[str, Any]]) -> None:
    """Transcripts `agent-<id>.jsonl` sous `<session>/subagents`, a toute profondeur (workflows/<wf>/...), et requetes
    au modele hors conversation (`model-calls/*.record`, genre "calls")."""
    stack = [sdir]
    while stack:
        metas: dict[str, str] = {}
        rows: list[dict[str, Any]] = []
        cur = stack.pop()
        calls_dir = os.path.basename(cur) == MODEL_CALLS_DIRNAME
        for e in _entries(cur):
            name = e.name
            if e.is_dir(follow_symlinks=False):
                stack.append(shortpath(e.path))
            elif name.startswith("agent-") and name.endswith(".meta.json"):
                metas[name[len("agent-"):-len(".meta.json")]] = shortpath(e.path)
            elif name.startswith("agent-") and name.endswith(".jsonl"):
                row = _file_row(e, root, "sub", session_id, name[len("agent-"):-len(".jsonl")])
                if row is not None:
                    rows.append(row)
            elif calls_dir and name.endswith(".record"):
                row = _file_row(e, root, "calls", session_id, None)
                if row is not None:
                    out[row["key"]] = row
        for row in rows:
            row["meta_path"] = metas.get(row["agent_id"])
            out[row["key"]] = row


def discover_transcripts(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Tous les transcripts du dossier des projets : {cle relative: {key, path, kind main|sub, session_id, agent_id,
    size, mtime_ns, meta_path}}. Liste des dossiers seulement (dates et tailles sans ouvrir de fichier)."""
    root = os.path.abspath(str(claude_projects_dir(cfg)))
    out: dict[str, dict[str, Any]] = {}
    for project in _entries(root):
        if not project.is_dir():
            continue
        for e in _entries(shortpath(project.path)):
            if e.name.endswith(".jsonl") and e.is_file():
                row = _file_row(e, root, "main", e.name[:-len(".jsonl")], None)
                if row is not None:
                    out[row["key"]] = row
            elif e.is_dir(follow_symlinks=False):
                sdir = os.path.join(shortpath(e.path), "subagents")
                if os.path.isdir(longpath(sdir)):
                    _subagent_rows(sdir, root, e.name, out)
    return out


def _fs_path(path: str) -> Path:
    """Chemin utilisable tel quel par `open` : prefixe `\\\\?\\` au-dela de la limite de Windows (MAX_PATH)."""
    return Path(longpath(path) if len(path) >= 248 else path)


def find_transcripts(project_dir: str | None, session_id: str | None, cfg: dict[str, Any],
                     stored_path: str | None = None) -> tuple[Path | None, list[Path]]:
    """(transcript principal, transcripts des sous-agents). Le chemin transmis par le hook
    (`session_meta.transcript_path`, masque par ~) prime ; sinon derivation projet + session."""
    main: str | None = None
    if stored_path:
        p = os.path.abspath(N._expand_tilde(N.to_posix(stored_path)))
        if os.path.isfile(longpath(p)):
            main = p
    if main is None and project_dir and session_id:
        cand = os.path.join(os.path.abspath(str(claude_projects_dir(cfg))), project_slug(project_dir), f"{session_id}.jsonl")
        if os.path.isfile(longpath(cand)):
            main = cand
    if main is None:
        return None, []
    rows: dict[str, dict[str, Any]] = {}
    sdir = os.path.join(main[:-len(".jsonl")] if main.endswith(".jsonl") else main, "subagents")
    _subagent_rows(sdir, os.path.dirname(main), os.path.basename(main)[:-len(".jsonl")], rows)
    return _fs_path(main), [_fs_path(r["path"]) for r in sorted(rows.values(), key=lambda r: r["path"]) if r["kind"] == "sub"]


# --------------------------------------------------------------------------- relecture du resultat d'un appel
SOURCE_TEXT_CHARS = 200_000     # * texte entier d'un resultat (Claude Code coupe deja une sortie de commande a 30 000)


def _session_files(cfg: dict[str, Any], session_id: str, project_dir: str | None) -> dict[str, str]:
    """{nom de fichier: chemin} des transcripts d'une session (fil principal et sous-agents, workflows compris). Le
    dossier du projet derive de `project_dir` ; a defaut (dossier de travail change, chemin masque), celui des dossiers
    de projets qui contient `<session>.jsonl`."""
    main, subs = find_transcripts(project_dir, session_id, cfg)
    if main is None:
        for project in _entries(os.path.abspath(str(claude_projects_dir(cfg)))):
            cand = os.path.join(shortpath(project.path), f"{session_id}.jsonl")
            if project.is_dir() and os.path.isfile(longpath(cand)):
                main, subs = find_transcripts(None, session_id, cfg, stored_path=cand)
                break
    return {os.path.basename(str(p)): str(p) for p in ([main, *subs] if main is not None else [])}


def read_call_source(cfg: dict[str, Any] | None, src: Any, session_id: str | None, project_dir: str | None,
                     call_id: str | None, key: bytes | None, cache: dict[str, Any] | None = None,
                     max_chars: int = SOURCE_TEXT_CHARS) -> tuple[str | None, bool]:
    """Texte du resultat d'un appel Claude Code, relu dans le bloc tool_result de son transcript (`evidence.source_end`
    : fichier et octet de la ligne), secrets masques. Rend `(texte, complet)` comme `rollouts.read_call_source`, ou
    `(None, False)` sans jamais lever : transcript introuvable, octet perime, bloc absent.

    # ! Constate le 2026-12-11 (430e9532) : la relecture ne cherchait que des rollouts Codex. Les 24 recherches Bash en
    #   code 1 au resume tronque restaient indeterminees alors que leur texte entier etait dans le transcript.
    # * `complet` porte sur le texte ENTIER du resultat, pas sur un debut : il est rendu jusqu'a `max_chars`.
    """
    if (key is None or not isinstance(src, dict) or not src.get("file") or not isinstance(src.get("offset"), int)
            or not session_id or not call_id):
        return None, False
    store = cache if cache is not None else {}
    slot = f"<transcripts claude {session_id}>"     # * cle reservee du cache : jamais un nom de fichier
    if slot not in store:
        try:
            store[slot] = _session_files(cfg or {}, str(session_id), project_dir)
        except Exception:  # noqa: BLE001 - une relecture facultative ne doit jamais faire echouer un rapport
            store[slot] = {}
    path = (store[slot] or {}).get(os.path.basename(str(src["file"])))
    if not path:
        return None, False
    try:
        with open(longpath(path), "rb") as fh:
            fh.seek(int(src["offset"]))
            o = json.loads(fh.readline(CR.MAX_LINE_BYTES))
    except (OSError, ValueError, TypeError, RecursionError):
        return None, False
    msg = o.get("message") if isinstance(o, dict) and isinstance(o.get("message"), dict) else {}
    content = msg.get("content") if isinstance(msg.get("content"), list) else []
    block = next((b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
                  and b.get("tool_use_id") == call_id), None)
    if block is None:
        return None, False
    text = CR.result_parts(block.get("content"))[0]
    return P.mask_secrets(text[:max_chars], key), len(text) <= max_chars


# --------------------------------------------------------------------------- lecture historique de l'usage
def _usage_observation(msg: dict[str, Any], lineno: int) -> dict[str, Any]:
    """Conserver uniquement les compteurs et les preuves structurelles de leur statut."""
    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
    iterations = usage.get("iterations")
    has_iterations = isinstance(iterations, list) and bool(iterations)
    # Une iteration message unique permet de constater une contradiction, sans
    # reconstruire le compteur principal ni supposer comment sommer plusieurs iterations.
    iteration = (iterations[0] if has_iterations and len(iterations) == 1
                 and isinstance(iterations[0], dict) and iterations[0].get("type") == "message" else {})
    return {"line": lineno, "usage": {k: _int(usage.get(src)) for k, src in _USAGE_KEYS},
            "terminal": isinstance(msg.get("stop_reason"), str) and bool(msg["stop_reason"]),
            "has_iterations": has_iterations,
            "single_iteration_usage": {k: _int(iteration.get(src)) for k, src in _USAGE_KEYS} if iteration else None}


def _arbitrate_usage(req: dict[str, Any]) -> None:
    observations = req["usage_observations"]
    terminal = [o for o in observations if o["terminal"]]
    selected = terminal or observations
    req["usage_source_lines"] = [o["line"] for o in selected]
    req["usage_basis"] = ("terminal_with_iterations" if terminal and all(o["has_iterations"] for o in terminal)
                          else "terminal" if terminal else "observations_without_terminal")
    conflicts: list[dict[str, Any]] = []
    for key, _ in _USAGE_KEYS:
        values: dict[int, list[int]] = {}
        for observation in selected:
            value = observation["usage"][key]
            if value is not None:
                values.setdefault(value, []).append(observation["line"])
        mismatch: dict[tuple[int, int], list[int]] = {}
        for observation in selected:
            iteration = observation["single_iteration_usage"]
            value = observation["usage"][key]
            other = iteration.get(key) if iteration else None
            if value is not None and other is not None and value != other:
                mismatch.setdefault((value, other), []).append(observation["line"])
        if len(values) > 1:
            conflicts.append({"field": key, "reason": "disagreeing_observations",
                              "values": [{"value": value, "source_lines": lines} for value, lines in sorted(values.items())]})
        for (value, other), lines in mismatch.items():
            conflicts.append({"field": key, "reason": "top_level_iteration_mismatch", "source_lines": lines,
                              "top_level_value": value, "single_iteration_value": other})
        req["usage"][key] = next(iter(values)) if len(values) == 1 and not mismatch else None
    req["usage_conflicts"] = conflicts


def parse_transcript(path: Path, max_bytes: int = 0) -> dict[str, Any]:
    """Requetes API du transcript : usage, appels emis, resultats consommes. Aucun texte conserve. `max_bytes` (0 :
    aucune borne) n'est plus applique par l'import, qui lit en flux un fichier de toute taille."""
    coverage: dict[str, Any] = {"line_types": {}, "ignored_types": {}, "invalid_json_lines": 0,
                                "non_object_lines": 0, "incomplete_lines": 0, "compaction_lines": [],
                                "synthetic_assistant_lines": 0}
    out: dict[str, Any] = {"path": shortpath(str(path)), "requests": [], "agent_id": None, "warnings": [], "lines": 0, "bytes": 0,
                           "coverage": coverage}
    fs = longpath(os.path.abspath(str(path)))
    try:
        out["bytes"] = os.stat(fs).st_size
    except OSError as exc:
        out["warnings"].append(f"{path.name} : {exc}")
        return out
    if max_bytes and out["bytes"] > max_bytes:
        out["warnings"].append(f"{path.name} : {out['bytes']} octets > transcripts.max_bytes ({max_bytes}), ignore")
        return out
    requests: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending: list[str] = []
    lineno = 0
    try:
        with open(fs, "r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw in enumerate(fh, 1):
                if not raw.endswith("\n"):
                    coverage["incomplete_lines"] += 1
                    if len(out["warnings"]) < _MAX_WARNINGS:
                        out["warnings"].append(f"{path.name}:{lineno} : derniere ligne incomplete ignoree (ecriture en cours possible)")
                    break
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    o = json.loads(raw)
                except ValueError:
                    coverage["invalid_json_lines"] += 1
                    if len(out["warnings"]) < _MAX_WARNINGS:
                        out["warnings"].append(f"{path.name}:{lineno} : ligne JSON invalide ignoree")
                    continue
                if not isinstance(o, dict):
                    coverage["non_object_lines"] += 1
                    continue
                if out["agent_id"] is None and isinstance(o.get("agentId"), str):
                    out["agent_id"] = o["agentId"]
                msg = o.get("message") if isinstance(o.get("message"), dict) else {}
                content = msg.get("content")
                kind = o.get("type")
                label = kind if isinstance(kind, str) else "(absent)"
                coverage["line_types"][label] = coverage["line_types"].get(label, 0) + 1
                if kind not in ("user", "assistant"):
                    coverage["ignored_types"][label] = coverage["ignored_types"].get(label, 0) + 1
                if kind == "system" and o.get("subtype") == "compact_boundary":
                    coverage["compaction_lines"].append(lineno)
                if kind == "assistant" and msg.get("model") == "<synthetic>":
                    # Message local du client, toujours present dans le transcript et
                    # son export, mais sans requete API ni consommation des resultats en attente.
                    coverage["synthetic_assistant_lines"] += 1
                    continue
                if kind == "user":
                    if isinstance(content, list):
                        for b in content:
                            if isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str):
                                pending.append(b["tool_use_id"])
                elif kind == "assistant":
                    rid = o.get("requestId") or msg.get("id") or o.get("uuid")
                    if not isinstance(rid, str):
                        continue
                    req = requests.get(rid)
                    if req is None:
                        req = {"request_id": rid, "timestamp": o.get("timestamp") if isinstance(o.get("timestamp"), str) else None,
                               "model": msg.get("model") if isinstance(msg.get("model"), str) else None,
                               "usage": {k: None for k, _ in _USAGE_KEYS}, "usage_observations": [],
                               "tool_uses": [], "consumed": [],
                               "source_lines": [], "first_line": lineno, "last_line": lineno}
                        requests[rid] = req
                        order.append(rid)
                    # Une copie historique peut repeter une requete deja connue apres
                    # ses resultats. Les rattacher a cette identite, sans les laisser
                    # fuir vers la prochaine requete ni doubler les resultats copies.
                    for tool_id in pending:
                        if tool_id not in req["consumed"]:
                            req["consumed"].append(tool_id)
                    pending = []
                    req["source_lines"].append(lineno)
                    req["last_line"] = lineno
                    req["usage_observations"].append(_usage_observation(msg, lineno))
                    if isinstance(content, list):
                        for b in content:
                            if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str) and b["id"] not in req["tool_uses"]:
                                req["tool_uses"].append(b["id"])
    except OSError as exc:
        out["warnings"].append(f"{path.name} : lecture interrompue ({exc})")
    out["requests"] = [requests[r] for r in order]
    for req in out["requests"]:
        _arbitrate_usage(req)
    out["lines"] = lineno
    return out


def attribute_calls(parsed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Usage par tool_use_id, selon la methode decrite en tete de module (parts egales, lecture historique)."""
    per: dict[str, dict[str, Any]] = {}
    for req in parsed["requests"]:
        u = req["usage"]
        inp, cc, outp = u.get("input_tokens"), u.get("cache_creation_tokens"), u.get("output_tokens")
        uncached = inp + cc if isinstance(inp, int) and isinstance(cc, int) else None
        n = len(req["consumed"])
        for tid in req["consumed"]:
            per.setdefault(tid, {}).update({
                "uncached_input_tokens": uncached // n if uncached is not None else None,
                "input_tokens": inp // n if isinstance(inp, int) else None,
                "cache_creation_tokens": cc // n if isinstance(cc, int) else None,
                "consumers": n, "consumer_request_id": req["request_id"], "consumer_timestamp": req["timestamp"],
                "consumer_source_lines": req.get("source_lines", [])})
        m = len(req["tool_uses"])
        for tid in req["tool_uses"]:
            per.setdefault(tid, {}).update({"output_tokens": outp // m if isinstance(outp, int) else None,
                                            "emitters": m, "emitter_request_id": req["request_id"],
                                            "emitter_source_lines": req.get("source_lines", []), "model": req["model"]})
    return per


def totals(parsed: dict[str, Any]) -> dict[str, Any]:
    """Totaux complets, ou None ; les sommes partielles restent identifiees comme telles.

    Un zero ecrit par le client est connu. Un champ absent (ou invalide) n'est jamais un zero.
    `missing_requests` compte les requetes auxquelles manque au moins un champ d'usage.
    """
    requests = parsed["requests"]
    n = len(requests)
    values = {k: [r["usage"][k] for r in requests if isinstance(r["usage"].get(k), int)] for k, _ in _USAGE_KEYS}
    observed = {k: sum(v) if v else None for k, v in values.items()}
    complete = sum(all(isinstance(r["usage"].get(k), int) for k, _ in _USAGE_KEYS) for r in requests)
    has_values = any(values.values())
    t: dict[str, Any] = {k: sum(v) if n and len(v) == n else None for k, v in values.items()}
    t["requests"] = n
    t["total_tokens"] = sum(t[k] for k, _ in _USAGE_KEYS) if n and complete == n else None
    t["observed_totals"] = observed
    t["observed_tokens"] = sum(v for v in observed.values() if v is not None) if has_values else None
    t["usage_coverage"] = {"requests": n, "complete_requests": complete, "missing_requests": n - complete,
                           "field_requests": {k: len(v) for k, v in values.items()},
                           "status": "complete" if n and complete == n else "partial" if has_values else "missing"}
    return t


# --------------------------------------------------------------------------- ce que les hooks ont deja ecrit
def hook_calls(store: EventStore, session_id: str | None) -> CR.HookSeen | None:
    """None si la session n'a aucun evenement de hook ; sinon un `CR.HookSeen` : {tool_use_id: {"agent", "start",
    "end"}} des appels vus par les hooks, plus leurs debuts de session, tours, compactions, sous-agents et la periode
    couverte (spool et segments qui ne sont pas des imports). Seuls les fichiers nouveaux depuis le dernier appel de ce
    processus sont lus (un segment n'est jamais reecrit ; un fichier du spool non plus)."""
    from agentwatch.collector import session_index as SI
    skey = session_key(session_id)
    if ORIGIN_HOOKS not in SI.session_summary(store.home_s, CLIENT_CLAUDE_CODE, skey, write=False).get("origins", {}):
        return None
    if len(_HOOK_CACHE) > 256:
        _HOOK_CACHE.clear()          # * collecteur de longue duree : memoire bornee, relecture complete au besoin
    cache = _HOOK_CACHE.setdefault((os.path.abspath(store.home_s), skey), {"seen": set(), "calls": CR.HookSeen()})
    seen, calls = cache["seen"], cache["calls"]
    spool = os.path.join(store.home_s, SPOOL_DIRNAME, CLIENT_CLAUDE_CODE, skey)
    for e in _entries(spool):
        name = e.name
        if name in seen or not name.endswith(".json") or name.startswith("_") or spool_name_info(name)[1] != ORIGIN_HOOKS:
            continue
        try:
            with open(e.path, "rb") as fh:
                calls.note(json.loads(fh.read()))
        except (OSError, ValueError):
            continue
        seen.add(name)
    seg_dir = os.path.join(store.home_s, SEGMENTS_DIRNAME, CLIENT_CLAUDE_CODE, skey)
    for e in _entries(seg_dir):
        name = e.name
        if name in seen or not name.startswith("segment-") or not name.endswith(".jsonl") or name.endswith(_IMPORT_SUFFIXES):
            continue
        try:
            with open(e.path, "rb") as fh:
                for line in fh:
                    try:
                        calls.note(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            continue
        seen.add(name)
    return calls


# --------------------------------------------------------------------------- etat de l'import
def state_path(home: str) -> str:
    return os.path.join(home, STATE_DIRNAME, STATE_FILENAME)


def load_index(home: str) -> dict[str, Any]:
    try:
        with open(longpath(state_path(home)), "rb") as fh:
            obj = json.loads(fh.read())
    except (OSError, ValueError):
        return {"v": INDEX_VERSION, "files": {}, "sessions": {}}
    if not isinstance(obj, dict) or obj.get("v") != INDEX_VERSION:
        return {"v": INDEX_VERSION, "files": {}, "sessions": {}}
    obj.setdefault("files", {})
    obj.setdefault("sessions", {})
    return obj


def save_index(home: str, index: dict[str, Any]) -> None:
    os.makedirs(longpath(os.path.join(home, STATE_DIRNAME)), exist_ok=True)
    atomic_write_json(state_path(home), index)
    from agentwatch.collector import reimport as RI
    RI.note(home, CLIENT_CLAUDE_CODE, RI.claude_readers(index))     # * sessions lues par un lecteur anterieur


def _index_sig(home: str) -> tuple[int, int] | None:
    try:
        st = os.stat(longpath(state_path(home)))
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _index_for(home: str) -> dict[str, Any]:
    """Index en memoire tant que le fichier n'a pas change sur disque (un autre processus l'a reecrit : relu)."""
    sig = _index_sig(home)
    hit = _INDEX_CACHE.get(home)
    if hit is not None and hit[0] == sig:
        return hit[1]
    index = load_index(home)
    _INDEX_CACHE[home] = (sig, index)
    return index


def _commit_index(home: str, index: dict[str, Any], cfg: dict[str, Any], out: dict[str, Any], force: bool) -> None:
    """Ecrit l'index, au plus toutes les `transcripts.index_save_s` secondes pendant un suivi continu (sinon ~1 Mo
    reecrit a chaque passage de 2 s tant qu'une session est active) ; toujours pour un premier passage du processus,
    un fichier nouveau ou oublie, un import ponctuel ou un total de session ecrit. L'ecriture differee est faite au
    passage suivant (meme sans lecture) une fois le delai ecoule, et a l'arret du collecteur (`flush_index`)."""
    now = time.monotonic()
    if not force and home in _SAVED_AT and now - _SAVED_AT[home] < _setting(cfg, "index_save_s", 10):
        _DIRTY.add(home)
        return
    try:
        save_index(home, index)
    except OSError as exc:
        out["errors"].append(f"etat de l'import non enregistre : {type(exc).__name__}: {exc}")
        return
    _DIRTY.discard(home)
    _SAVED_AT[home] = now
    _INDEX_CACHE[home] = (_index_sig(home), index)


def flush_index(home: str | None = None) -> None:
    """Enregistre l'index garde en memoire dont l'ecriture a ete differee (`home`, ou tous) : a appeler avant de rendre
    le verrou. Ne leve pas. L'ecriture differee ne couvre que les signatures et positions de lecture (un fichier
    rouvert est relu sans doublon, par identifiant) : un total de session ecrit est enregistre aussitot."""
    for h in [h for h in list(_DIRTY) if home is None or h == home]:
        hit = _INDEX_CACHE.get(h)
        if hit is None:
            _DIRTY.discard(h)
            continue
        try:
            save_index(h, hit[1])
        except OSError:
            continue
        _DIRTY.discard(h)
        _SAVED_AT[h] = time.monotonic()
        _INDEX_CACHE[h] = (_index_sig(h), hit[1])


def mark_reimported(home: str, session_id: str, current: bool = False) -> None:
    """Session relue entierement hors du suivi incremental (`import_session`) : ses prochaines lectures incrementales
    ecartent les identifiants deja ecrits, jusqu'a avoir lu chacun de ses fichiers jusqu'au bout. `current` : la session
    n'avait aucun evenement de transcript avant cette lecture (tous viennent de ce lecteur). Sous le verrou du
    collecteur (aucun autre processus ne reecrit l'index en meme temps)."""
    index = load_index(home)
    sess = index["sessions"].setdefault(session_id, {})
    sess["dedupe"] = True
    if current:
        sess["reader"] = READER_VERSION
    save_index(home, index)
    _DIRTY.discard(home)
    _INDEX_CACHE[home] = (_index_sig(home), index)


def mark_for_reimport(home: str, session_ids: set[str], kept: set[str] = frozenset(),
                      groups: list[list[str]] | None = None) -> int:
    """Marque pour relecture (`agentwatch reimport`) les sessions `session_ids` : l'entree d'index de chacun de leurs
    fichiers est remplacee par une marque (relu depuis son debut au prochain passage, quelle que soit la fenetre) et la
    session attend que ses anciens segments soient mis de cote (`_set_aside`). Le travail de la session garde ce qu'il
    faut pour tout remettre en place (`_undo_group`) : entrees d'index d'avant (`prev`), champs de la session (`sess`),
    numero fixe du dossier des anciens segments (`id`), groupe de reprises relu avec elle (`group`, `groups`). Une
    session deja en cours de relecture n'est pas marquee a nouveau (ses fichiers deja relus le restent). `kept` :
    sessions gardees telles quelles (fichier source absent ou illisible), plus annoncees. Rend le nombre de fichiers
    marques. Sous le verrou du collecteur.
    ! Groupe dont une session a perdu un fichier (`forgotten`, `stale_lost` : oublie depuis le plan) : jamais marque,
      garde tel quel. Relu sans ce fichier (absent du travail, la mise de cote ne le verrait pas manquer), ses
      evenements ne seraient plus que dans les segments mis de cote."""
    index = load_index(home)
    files, sessions = index["files"], index["sessions"]
    group_of = {m: sorted(g) for g in (groups or []) for m in g}
    lost = {sid for sid in session_ids
            if any((sessions.get(m) or {}).get("forgotten") or (sessions.get(m) or {}).get("stale_lost")
                   for m in group_of.get(sid, [sid]))}
    fresh = {sid for sid in session_ids - lost if not isinstance((sessions.get(sid) or {}).get("reimport"), dict)}
    kept = set(kept) | {sid for sid in lost if not isinstance((sessions.get(sid) or {}).get("reimport"), dict)}
    job_id = time.time_ns()
    prevs: dict[str, dict[str, Any]] = {}
    marked = 0
    for k, e in list(files.items()):
        sid = e.get("session_id")
        if sid in fresh and not e.get("reimport"):
            prevs.setdefault(sid, {})[k] = e
            files[k] = {"reimport": True, "session_id": sid, "agent_id": e.get("agent_id"), "kind": e.get("kind")}
            marked += 1
    for sid in fresh:
        sess = sessions.setdefault(sid, {})
        saved = {n: v for n, v in sess.items() if n != "reimport"}
        for name in ("dedupe", "reimport_kept"):
            sess.pop(name, None)
        sess["reimport"] = {"moved": False, "id": job_id, "group": group_of.get(sid, [sid]), "prev": prevs.get(sid, {}),
                            "sess": saved}
    # * Session deja en cours de relecture dont le groupe s'agrandit (reprise nee depuis) : son travail note tout le
    #   groupe, sinon la fin de sa relecture ne terminerait pas celle de la nouvelle (annoncee commencee pour toujours).
    for sid in session_ids - fresh - lost:
        job = (sessions.get(sid) or {}).get("reimport")
        if isinstance(job, dict) and sid in group_of:
            job["group"] = sorted({str(m) for m in (job.get("group") or [sid])} | set(group_of[sid]))
    for sid in kept:
        sessions.setdefault(sid, {})["reimport_kept"] = True
    save_index(home, index)
    _DIRTY.discard(home)
    _INDEX_CACHE[home] = (_index_sig(home), index)
    return marked


def settle_reimport(home: str, cfg: dict[str, Any], undo: list[list[str]] = ()) -> tuple[list[str], bool]:
    """Avant de marquer (`agentwatch reimport`) : relectures commencees dont un fichier a disparu depuis la marque
    annulees (`_forget_missing`, puis les groupes `undo` vus par le plan), groupes dont plus aucun fichier n'est
    marque termines. Rend (erreurs, index change : le plan, fait avant, est a refaire). Sous le verrou du collecteur."""
    index = load_index(home)
    if not any(isinstance((s or {}).get("reimport"), dict) for s in index["sessions"].values()):
        return [], False
    store = EventStore(home, cfg)
    errors: list[str] = []
    before = json.dumps(index, sort_keys=True)
    root = os.path.abspath(str(claude_projects_dir(cfg)))
    _forget_missing(store, index, discover_transcripts(cfg), root, errors)
    for group in undo:
        members = sorted({m for sid in group for m in _group_of(index["sessions"], sid)})
        if members:
            _undo_group(store, index, members, errors, (), root)
    for sid in list(index["sessions"]):
        _end_group(index, sid)
    changed = json.dumps(index, sort_keys=True) != before
    if changed and not _save_now(home, index, errors):
        errors.append("etat de l'import non enregistre")
    return list(dict.fromkeys(errors)), changed     # * annulation refusee vue par `_forget_missing` puis par le plan


def _state_file(home: str, key: str) -> str:
    return os.path.join(home, STATE_DIRNAME, STATES_DIRNAME, P.sha256_hex(key.encode("utf-8"))[:24] + ".json")


def _load_state(home: str, key: str) -> dict[str, Any] | None:
    """Etat de lecture d'un fichier, None s'il manque (relecture complete, identifiants stables : sans doublon utile).
    # * Il fait foi, meme en avance sur l'index : il n'est ecrit qu'apres le segment de ses evenements (fsync), et
    #   l'index peut avoir quelques secondes de retard (ecriture espacee, `_commit_index`)."""
    try:
        with open(longpath(_state_file(home, key)), "rb") as fh:
            st = json.loads(fh.read())
    except (OSError, ValueError):
        return None
    return st if isinstance(st, dict) else None


def _save_state(home: str, key: str, st: dict[str, Any]) -> None:
    path = _state_file(home, key)
    os.makedirs(longpath(os.path.dirname(path)), exist_ok=True)
    atomic_write_json(path, st, fsync=False)


def _read_sidecar(path: str | None) -> dict[str, Any]:
    """Faits du fichier `agent-<id>.meta.json` : type, profondeur, appel lanceur, modele (jamais la description)."""
    if not path:
        return {}
    try:
        with open(longpath(path), "rb") as fh:
            o = json.loads(fh.read())
    except (OSError, ValueError):
        return {}
    if not isinstance(o, dict):
        return {}
    depth = o.get("spawnDepth")
    return {"agent_type": CR._str(o.get("agentType")), "spawn_depth": depth if isinstance(depth, int) and not isinstance(depth, bool) else None,
            "tool_use_id": CR._str(o.get("toolUseId")), "model": CR._str(o.get("model"))}


# --------------------------------------------------------------------------- import d'une session
def _info(row: dict[str, Any], meta: dict[str, Any], spawned: dict[str, str]) -> dict[str, Any]:
    return {"session_id": row["session_id"], "agent_id": row["agent_id"], "agent_type": meta.get("agent_type"),
            "spawn_depth": meta.get("spawn_depth"), "parent_tool_use_id": meta.get("tool_use_id"), "rel": row["key"],
            "path": row["path"], "spawned": spawned}


def _agent_entry(row: dict[str, Any], meta: dict[str, Any], summ: dict[str, Any]) -> dict[str, Any]:
    """Totaux d'un sous-agent (contrat C3), avec les anciennes cles (entree brute) gardees."""
    return {**summ["raw"], "total_tokens": summ["total_tokens"], "usage_coverage": summ["usage_coverage"],
            "agent_type": meta.get("agent_type"), "model": summ.get("model") or meta.get("model"),
            "parent_tool_use_id": meta.get("tool_use_id"), "spawn_depth": meta.get("spawn_depth"),
            "totals": {k: summ["totals"][k] for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                                                     "output_tokens", "cache_write_5m", "cache_write_1h")},
            "requests": summ["requests"], "first_ns": summ.get("first_ns"), "last_ns": summ.get("last_ns"),
            "transcript": row["key"]}


def _sum_known(values: list[Any]) -> int | None:
    """Somme, ou None si une valeur manque (un champ absent n'est jamais un zero)."""
    return None if any(not isinstance(v, int) for v in values) else sum(values)


def merge_summaries(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Resume du lecteur (`CR.TranscriptReader.summary`) de deux fichiers du meme fil : requetes ajoutees, champs sommes
    s'ils sont connus des deux cotes (un cote sans requete n'apporte rien), couverture recalculee. Le modele, les heures
    et la copie d'historique restent ceux de `a`, completes par `b`.
    # ! Cles dans un ordre fixe (celles de `a`, puis celles de `b` seulement) : parcourues dans un ensemble, leur ordre
    #   changeait d'un processus a l'autre (graine du hachage des chaines), et avec lui les octets du total de session
    #   (C3) ecrit et des rapports JSON, a identifiant d'evenement egal."""
    na, nb = int(a.get("requests") or 0), int(b.get("requests") or 0)
    if not nb:
        return a
    if not na:
        return {**b, "copied": a.get("copied"), "model": a.get("model") or b.get("model")}

    def add(x: Any, y: Any) -> int | None:
        return x + y if isinstance(x, int) and isinstance(y, int) else None

    def merged(x: Any, y: Any) -> dict[str, int | None]:
        x, y = x or {}, y or {}
        return {k: add(x.get(k), y.get(k)) for k in dict.fromkeys([*x, *y])}
    ca, cb = a.get("usage_coverage") or {}, b.get("usage_coverage") or {}
    fa, fb = ca.get("field_requests") or {}, cb.get("field_requests") or {}
    fields = {k: int(fa.get(k) or 0) + int(fb.get(k) or 0) for k in dict.fromkeys([*fa, *fb])}
    complete = int(ca.get("complete_requests") or 0) + int(cb.get("complete_requests") or 0)
    observed = [v for v in (a.get("observed_tokens"), b.get("observed_tokens")) if isinstance(v, int)]
    n = na + nb
    out = dict(a)
    out.update({
        "requests": n, "model": a.get("model") or b.get("model"),
        "first_ns": min((v for v in (a.get("first_ns"), b.get("first_ns")) if v), default=None),
        "last_ns": max((v for v in (a.get("last_ns"), b.get("last_ns")) if v), default=None),
        "totals": merged(a.get("totals"), b.get("totals")),
        "raw": merged(a.get("raw"), b.get("raw")),
        "total_tokens": add(a.get("total_tokens"), b.get("total_tokens")),
        "observed_tokens": sum(observed) if observed else None,
        "usage_coverage": {"requests": n, "complete_requests": complete, "missing_requests": n - complete,
                           "field_requests": fields,
                           "status": "complete" if complete == n else "partial" if observed else "missing"}})
    return out


def session_usage_events(session_id: str, files: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
                         key: bytes, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Total de la session (contrat C3) : fil principal (usage) et un total par sous-agent (`session_meta.agents`).
    `files` : [(fichier decouvert, faits du .meta.json, resume du lecteur)].

    # * Sous-agents par paquets de `AGENTS_PER_MARKER` (ordre de leur premiere requete) : le premier paquet sur le
    #   marqueur du fil principal, les suivants sur des marqueurs de session sans total (`requests` 0, sans
    #   `usage_coverage`), `agents_part` [rang, nombre]. Un seul marqueur portait tout : au-dela d'environ 295
    #   sous-agents il depassait `max_event_bytes` (reduit, totaux perdus). Les lecteurs (correlate, tokens, stats)
    #   prennent deja, pour chaque agent, l'entree qui compte le plus de requetes parmi tous les marqueurs.
    # * Identifiant = empreinte du contenu de chaque marqueur : un paquet inchange n'est pas reecrit."""
    from agentwatch.collector.ingest import sanitize_event
    main = next(((r, s) for r, _m, s in files if r["kind"] == "main"), None)
    agents = sorted(((r["agent_id"], _agent_entry(r, m, s)) for r, m, s in files if r["kind"] == "sub" and s.get("requests")),
                    key=lambda kv: (kv[1].get("first_ns") or 0, str(kv[0])))
    calls = [s for r, _m, s in files if r["kind"] == "calls" and s.get("requests")]
    if main is None and not agents and not calls:
        return []
    chunks = [dict(agents[i:i + AGENTS_PER_MARKER]) for i in range(0, len(agents), AGENTS_PER_MARKER)] or [{}]
    n = len(chunks)
    summ = main[1] if main else {"requests": 0, "totals": {}, "total_tokens": None, "observed_tokens": None,
                                 "usage_coverage": {"requests": 0, "status": "missing"}, "model": None}
    for c in calls:
        summ = merge_summaries(summ, c)
    usage = {"scope": "session", "source": CR.SOURCE, "thread_id": session_id, "agent_id": None, "format": "claude_message",
             "requests": summ["requests"], **summ["totals"], "reasoning_output_tokens": 0,
             "total_tokens": summ["total_tokens"], "observed_tokens": summ["observed_tokens"],
             "usage_coverage": summ["usage_coverage"]}
    meta: dict[str, Any] = {"transcript": os.path.basename(main[0]["path"]) if main else None,
                            "subagent_transcripts": sum(1 for r, _m, _s in files if r["kind"] == "sub"), "agents": chunks[0]}
    if calls:
        # * Requetes hors conversation (resumes de compaction) : comprises dans le total ci-dessus, detaillees ici.
        meta["model_calls"] = {"requests": sum(int(c["requests"]) for c in calls),
                               **{k: _sum_known([c["totals"].get(k) for c in calls])
                                  for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")}}
    if n > 1:
        meta["agents_part"] = [0, n]
    if summ.get("copied"):
        # * Historique recopie d'une session anterieure (reprise, bifurcation) : hors du total ci-dessus (contrat C7).
        meta["copied_history"] = summ["copied"]
    # ! Sans requete (session interrompue), la derniere ligne datee ; sans ligne datee, la date du fichier. L'heure de
    #   l'import ferait passer une vieille session pour la plus recente (liste, `report --latest`, retention).
    last = max((s.get("last_ns") or s.get("last_line_ns") or 0 for _r, _m, s in files), default=0) or None
    if last is None:
        if not summ["requests"] and not agents:
            return []           # * rien de date ni de compte (resume seul, instantane de fichiers) : pas de session fantome
        last = max((int(r.get("mtime_ns") or 0) for r, _m, _s in files), default=0) or None
    out = []
    for i, chunk in enumerate(chunks):
        if i == 0:
            u, m, tag = usage, meta, "session-usage"
        else:
            u = {"scope": "session", "source": CR.SOURCE, "thread_id": session_id, "agent_id": None,
                 "format": "claude_message", "requests": 0}
            m, tag = {"agents": chunk, "agents_part": [i, n]}, "session-usage-agents"
        ev = S.empty_event()
        ev.update({"source": S.SOURCE_IMPORT, "client": CLIENT_CLAUDE_CODE, "session_id": session_id, "phase": S.PHASE_USAGE,
                   "hook_event_name": "transcript_session_usage", "model": summ.get("model") if i == 0 else None,
                   "usage": u, "session_meta": m})
        ev["event_id"] = P.sha256_hex(f"transcript|{session_id}|{tag}|{json.dumps([u, m], sort_keys=True)}".encode("utf-8"))[:32]
        if last:
            ev["received_time_ns"], ev["received_time"] = last, S.now_iso(last / 1e9)
        ev["evidence"]["import_source"] = CR.SOURCE
        out.append(sanitize_event(ev, key, cfg))
    return out


def _read_one(row: dict[str, Any], info: dict[str, Any], key: bytes, cfg: dict[str, Any], state: dict[str, Any] | None,
              hooks: CR.HookSeen | None, now_ns: int, max_bytes: int = 0,
              hold: bool = True) -> tuple[CR.TranscriptReader, dict[str, Any]]:
    """Un passage du lecteur sur un fichier. `hold` (suivi incremental d'une session avec hooks) : debuts et fins pas
    encore ecrits par les hooks retenus `transcripts.hook_grace_s` (voir CR.TranscriptReader._held)."""
    hold_ns = int(_setting(cfg, "hook_grace_s", CR.HOOK_GRACE_NS / 1e9) * 1e9) if hold and hooks is not None else 0
    cls = CR.ModelCallsReader if row["kind"] == "calls" else CR.TranscriptReader
    reader = cls(info, key, cfg, state, hooks, now_ns=now_ns, hold_ns=hold_ns)
    got = reader.read_new_lines(int(_setting(cfg, "max_line_bytes", CR.MAX_LINE_BYTES)), max_bytes)
    reader.finish_pass(now_ns, int(_setting(cfg, "request_idle_s", CR.REQUEST_IDLE_NS / 1e9) * 1e9), row.get("mtime_ns"))
    return reader, got


# --------------------------------------------------------------------------- reprise ou bifurcation (contrat C7)
# * Un transcript repris (`--resume`, `--continue`) ou bifurque recopie a son debut l'historique de la session d'origine,
#   ligne a ligne (memes uuid et requestId). Ses lignes recopiees sont reconnues par leur uuid, cherche dans les
#   transcripts principaux du meme dossier de projet qui commencent par la MEME requete et dont il est la copie.
# ! Le sens de la copie se lit dans le contenu (`_copy_direction`), jamais dans les dates des fichiers : sous Linux,
#   Python n'a pas de date de creation et la date de modification est celle de la copie des fichiers (sauvegarde,
#   synchronisation). Constate le 2026-12-11 : 3 groupes de reprises sur 5 lus a l'envers, une session d'origine a 0
#   requete et sa reprise comptee pour tout l'historique.
def _head_rid(path: str) -> str | None:
    """Identifiant de la premiere requete d'un transcript (`HEAD_SCAN_BYTES` lus au plus) ; garde en memoire (il ne
    change plus une fois ecrit), relu seulement si le fichier a change sans en avoir."""
    try:
        size = os.path.getsize(longpath(path))
    except OSError:
        return None
    hit = _HEAD_CACHE.get(path)
    if hit is not None and (hit[1] is not None or hit[0] == size):
        return hit[1]
    rid = None
    try:
        with open(longpath(path), "rb") as fh:
            read = 0
            while rid is None and read < HEAD_SCAN_BYTES:
                line = fh.readline(CR.MAX_LINE_BYTES + 1)
                if not line:
                    break
                read += len(line)
                if b'"assistant"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                msg = o.get("message") if isinstance(o, dict) and isinstance(o.get("message"), dict) else None
                if msg is not None and o.get("type") == "assistant" and msg.get("model") != "<synthetic>":
                    rid = CR._str(o.get("requestId")) or CR._str(msg.get("id"))
    except OSError:
        return None
    if len(_HEAD_CACHE) > 8192:
        _HEAD_CACHE.clear()
    _HEAD_CACHE[path] = (size, rid)
    return rid


def _birth_ns(path: str) -> int | None:
    """Date de creation du fichier la ou le systeme la donne, sinon sa date de modification. ! Ne departage que deux
    transcripts aux requetes identiques (`_lineage`) : elle ne dit rien du sens d'une copie de fichiers."""
    try:
        st = os.stat(longpath(path))
    except OSError:
        return None
    born = getattr(st, "st_birthtime_ns", None)
    if born is None and os.name == "nt":
        born = st.st_ctime_ns                 # * Windows avant Python 3.12 : date de creation
    return int(born if born is not None else st.st_mtime_ns)


def _profile(path: str) -> dict[str, Any] | None:
    """Requetes d'un transcript dans l'ordre du fichier : {"rids", "set", "ts" (heure de leur premiere ligne),
    "last_ns", "path"} ; None s'il est illisible. En cache tant qu'il ne change pas (taille, date)."""
    try:
        st = os.stat(longpath(path))
    except OSError:
        return None
    sig = (path, int(st.st_size), int(st.st_mtime_ns))
    hit = _PROFILE_CACHE.get(sig)
    if hit is not None:
        return hit
    rids: list[str] = []
    times: list[int | None] = []
    seen: set[str] = set()
    try:
        with open(longpath(path), "rb") as fh:
            for line in iter(lambda: fh.readline(CR.MAX_LINE_BYTES + 1), b""):
                if b'"assistant"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                msg = o.get("message") if isinstance(o, dict) and isinstance(o.get("message"), dict) else None
                if msg is None or o.get("type") != "assistant" or msg.get("model") == "<synthetic>":
                    continue
                rid = CR._str(o.get("requestId")) or CR._str(msg.get("id"))
                if rid and rid not in seen:
                    seen.add(rid)
                    rids.append(rid)
                    times.append(iso_to_ns(o.get("timestamp")))
    except OSError:
        return None
    known = [t for t in times if t is not None]
    out = {"rids": rids, "set": seen, "ts": times, "last_ns": max(known) if known else None, "path": path}
    if len(_PROFILE_CACHE) >= 16:
        _PROFILE_CACHE.clear()
    _PROFILE_CACHE[sig] = out
    return out


_LINES_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def _turn(o: dict[str, Any]) -> str | None:
    """Place d'une ligne dans la conversation (`_line_profile`) : requete d'une reponse du modele, "" pour une autre
    ligne de conversation, None pour une ligne hors conversation."""
    kind = o.get("type")
    if kind == "user":
        return ""
    if kind != "assistant":
        return None
    msg = o.get("message") if isinstance(o.get("message"), dict) else None
    if msg is None or msg.get("model") == "<synthetic>":
        return ""
    return CR._str(o.get("requestId")) or CR._str(msg.get("id")) or ""


def _line_profile(path: str) -> dict[str, Any] | None:
    """Lignes d'un transcript qui portent un uuid, dans l'ordre du fichier : {"rids" (leurs uuid), "set", "ts" (heure
    de chacune), "last_ns"}, meme forme que `_profile`, et "turn" : pour chacune, la requete d'une reponse du modele
    (ligne assistant non synthetique), "" pour une autre ligne de conversation (invite, resultat d'outil, notification,
    reponse synthetique), None pour le reste (systeme, piece jointe) ; None s'il est illisible. En cache tant qu'il ne
    change pas.
    # * Lu seulement quand les requetes ne tranchent pas (`_by_lines`, `_origin_by_lines`) : deux transcripts encore
    #   jamais lus dont l'un contient toutes les requetes de l'autre."""
    try:
        st = os.stat(longpath(path))
    except OSError:
        return None
    sig = (path, int(st.st_size), int(st.st_mtime_ns))
    hit = _LINES_CACHE.get(sig)
    if hit is not None:
        return hit
    uuids: list[str] = []
    times: list[int | None] = []
    turns: list[str | None] = []
    try:
        with open(longpath(path), "rb") as fh:
            for line in iter(lambda: fh.readline(CR.MAX_LINE_BYTES + 1), b""):
                if b'"uuid"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                uid = CR._str(o.get("uuid")) if isinstance(o, dict) else None
                if uid:
                    uuids.append(uid)
                    times.append(iso_to_ns(o.get("timestamp")))
                    turns.append(_turn(o))
    except OSError:
        return None
    known = [t for t in times if t is not None]
    out = {"rids": uuids, "set": set(uuids), "ts": times, "last_ns": max(known) if known else None, "turn": turns}
    if len(_LINES_CACHE) >= 8:
        _LINES_CACHE.clear()
    _LINES_CACHE[sig] = out
    return out


_NO_EXTRA = object()


def _first_extra(p: dict[str, Any], other: dict[str, Any]) -> Any:
    """Heure de la premiere requete (ou ligne, `_line_profile`) de `p` absente de `other` (None si non datee) ;
    `_NO_EXTRA` s'il n'y en a pas."""
    theirs = other["set"]
    return next((t for r, t in zip(p["rids"], p["ts"]) if r not in theirs), _NO_EXTRA)


def _by_lines(a: dict[str, Any], b: dict[str, Any]) -> bool | None:
    """Sens de la copie d'apres les lignes (uuid) de deux transcripts aux memes requetes : True si `b` recopie `a`,
    False si `a` recopie `b`, None si les lignes ne tranchent pas (memes lignes, heures absentes).

    # * Chacun a des lignes propres (invite de la reprise, lignes de l'origine non recopiees : resume de fin de tour,
    #   branche abandonnee) : l'origine est celui dont la premiere ligne propre est la plus ancienne, la reprise n'ecrit
    #   les siennes qu'au moment de la copie.
    # * L'un contient toutes les lignes de l'autre : si le plus grand a une ligne propre anterieure a la derniere du plus
    #   petit, c'est l'origine (branche sautee, puis lignes recopiees). Sinon rien ne tranche (None) : le plus grand a
    #   continue le plus petit, ou le plus petit est une reprise encore sans ligne propre qui a laisse la fin de son
    #   origine.
    # ! Seulement sans requete propre de part et d'autre : quand l'un en a, ses lignes seules decident
    #   (`_origin_by_lines`)."""
    la, lb = _line_profile(a["path"]), _line_profile(b["path"])
    if la is None or lb is None:
        return None
    fa, fb = _first_extra(la, lb), _first_extra(lb, la)
    if fa is None or fb is None:
        return None
    if fa is not _NO_EXTRA and fb is not _NO_EXTRA:
        return None if fa == fb else bool(fa < fb)
    if fa is not _NO_EXTRA:                              # * b est contenu dans a
        return True if lb["last_ns"] is not None and fa < lb["last_ns"] else None
    if fb is not _NO_EXTRA:                              # * a est contenu dans b
        return False if la["last_ns"] is not None and fb < la["last_ns"] else None
    return None


def _origin_by_lines(big: dict[str, Any], small: dict[str, Any]) -> bool:
    """`big`, qui a toutes les requetes de `small` et d'autres, est l'origine d'apres ses propres lignes (absentes de
    `small`) : True si la premiere est anterieure a la derniere ligne commune, ou si sa premiere ligne propre de
    conversation est la reponse du modele a une requete propre ; False sinon (rien ne tranche, illisible).

    # * Une reprise n'ecrit ses lignes qu'apres la copie, donc apres toutes les lignes communes ; et elle commence par
    #   le message qui la lance (invite, notification) ou une reponse synthetique, jamais par une reponse du modele a
    #   l'historique recopie. Constate le 2026-12-12 sur 748cfe7b -> 41c442be : la bifurcation recopie l'invite encore
    #   sans reponse, y repond `<synthetic>` ("No response requested."), l'origine y repond (sa 1re requete propre).
    # ! Les lignes propres de `small` ne comptent pas : sans requete, elles peuvent etre ecrites dans l'origine apres
    #   la copie (commande locale, invite interrompue, ligne systeme), et la premiere ligne propre la plus ancienne
    #   faisait alors de la reprise l'origine."""
    lb, ls = _line_profile(big["path"]), _line_profile(small["path"])
    if lb is None or ls is None:
        return False
    theirs = ls["set"]
    mine = [(t, turn) for uid, t, turn in zip(lb["rids"], lb["ts"], lb["turn"]) if uid not in theirs]
    if not mine:
        return False
    shared = [t for uid, t in zip(ls["rids"], ls["ts"]) if t is not None and uid in lb["set"]]
    first = mine[0][0]
    if first is not None and shared and first < max(shared):
        return True
    turn = next((turn for _t, turn in mine if turn is not None), None)
    return bool(turn) and turn in big["set"] and turn not in small["set"]


def _larger_is_origin(big: dict[str, Any], small: dict[str, Any], extra: int | None) -> bool | None:
    """`big` a toutes les requetes de `small` et d'autres (la premiere datee `extra`) : True si `big` est l'origine
    (`small` le recopie), False si `big` a continue `small`, None si rien ne tranche.

    # * Le plus grand a continue le plus petit, sauf si son contenu montre qu'il est l'origine :
    #   - requete propre au milieu de l'historique commun (anterieure a la derniere de `small`) : `small` a saute une
    #     branche (89af983b) ;
    #   - ses lignes (`_origin_by_lines`) : une reprise lue avant sa premiere reponse n'a que des requetes recopiees, et
    #     son origine peut en avoir apres la derniere recopiee. Constate le 2026-12-12 : la 70e requete de 75db8032
    #     n'est pas dans sa reprise 36e019a5 (branche abandonnee, puis lignes recopiees) ; lue avant sa premiere
    #     reponse, la reprise passait pour l'origine et comptait tout l'historique, pour toujours (sa part n'est plus
    #     revue une fois une requete lue).
    # ! Les lignes propres du plus petit ne renversent jamais la regle : une ligne sans requete ecrite dans l'origine
    #   apres le debut de la reprise (revue du 2026-12-12) faisait de la reprise l'origine de tout l'historique. Une
    #   reprise lue avant sa premiere reponse, dont l'origine finit par une invite et sa reponse non recopiees sans
    #   ligne recopiee apres, a la meme forme vue de l'autre cote (des requetes propres d'un cote, puis une ligne sans
    #   requete de l'autre) : elle suit la regle des requetes, sauf si l'origine repond a une invite recopiee.
    # ! Sans rien qui tranche, jamais un repli sur les dates des fichiers : sur un dossier recopie elles sont celles de
    #   la copie (2cd0fb76 et 17cbec2b lus a l'envers)."""
    if extra is not None and small["last_ns"] is not None and extra < small["last_ns"]:
        return True
    if _origin_by_lines(big, small):
        return True
    if extra is None or small["last_ns"] is None:
        return None
    return False


def _copy_direction(a: dict[str, Any], b: dict[str, Any]) -> bool | None:
    """Sens de la copie entre deux transcripts qui commencent par la meme requete, d'apres leur contenu : True si `b`
    recopie `a`, False si `a` recopie `b`, None si le contenu ne tranche pas (memes lignes, heures absentes).

    # * La copie reprend les requetes de l'origine (sauf une branche abandonnee : constate, la 28e requete de 89af983b
    #   n'est dans aucune de ses deux reprises) puis ajoute les siennes, toutes posterieures au moment de la copie.
    #   - Chacun a des requetes propres : l'origine est celui dont la premiere requete propre est la plus ancienne (la
    #     copie n'ajoute les siennes qu'apres le moment de la copie).
    #   - L'un contient toutes les requetes de l'autre : `_larger_is_origin` (requetes, puis lignes du plus grand).
    #   - Memes requetes (reprise lue avant sa premiere reponse, origine sans requete apres la derniere recopiee) : les
    #     lignes (`_by_lines`) ; si elles ne tranchent pas, la date de creation des fichiers departage (`_lineage`).
    # * Meme regle dans les deux sens : `_copy_direction(b, a)` est l'inverse, le resultat ne depend pas de l'ordre de
    #   lecture."""
    ea, eb = _first_extra(a, b), _first_extra(b, a)
    if ea is _NO_EXTRA and eb is _NO_EXTRA:
        return _by_lines(a, b)
    if ea is not _NO_EXTRA and eb is not _NO_EXTRA:
        if ea is None or eb is None or ea == eb:
            return None
        return bool(ea < eb)
    if eb is not _NO_EXTRA:                              # * a est contenu dans b
        v = _larger_is_origin(b, a, eb)
        return None if v is None else not v
    return _larger_is_origin(a, b, ea)                   # * b est contenu dans a


def _uuid_set(paths: list[str]) -> set[str]:
    """uuid de toutes les lignes des transcripts `paths` (et des objets imbriques : sans effet), en cache tant
    qu'aucun ne change."""
    sig: list[tuple[str, int, int]] = []
    for p in paths:
        try:
            st = os.stat(longpath(p))
        except OSError:
            continue
        sig.append((p, int(st.st_size), int(st.st_mtime_ns)))
    hit = _UUID_CACHE.get(tuple(sig))
    if hit is not None:
        return hit
    out: set[str] = set()
    for p, _size, _mtime in sig:
        try:
            with open(longpath(p), "rb") as fh:
                for line in iter(lambda: fh.readline(CR.MAX_LINE_BYTES + 1), b""):
                    out.update(m.decode("utf-8", "replace") for m in _UUID_RE.findall(line))
        except OSError:
            continue
    if len(_UUID_CACHE) >= 8:
        _UUID_CACHE.clear()
    _UUID_CACHE[tuple(sig)] = out
    return out


def _needs_lineage(state: dict[str, Any] | None) -> bool:
    """Le lecteur ne sait pas encore si le debut du fichier est recopie (fichier neuf, aucune requete lue), ou peut
    encore lire des lignes recopiees (fin de la copie pas encore atteinte, voir CR.TranscriptReader._check_copied)."""
    if state is None:
        return True
    copy = state.get("copy")
    return (copy is None and not state.get("first_rid")) or (isinstance(copy, dict) and copy.get("done") is False)


def _lineage(row: dict[str, Any], siblings: list[dict[str, Any]], files: dict[str, Any]) -> dict[str, Any] | None:
    """Transcripts dont `row` recopie le debut : {"uuids" (de toutes leurs lignes), "from" (leurs sessions), "paths"} ;
    None s'il n'y en a pas. `siblings` : transcripts principaux du meme dossier de projet ; `files` : index (identifiant
    de premiere requete et part deja fixee des transcripts deja lus).

    # * Un transcript deja lu a fixe sa part : il ne recopie `row` que s'il l'a dit (`copied.from` de son resume) ;
    #   sinon il compte lui-meme ce qu'il partage avec `row`, qui le recopie donc (reprise lue en direct, encore sans
    #   requete propre). Entre deux transcripts encore jamais lus, le contenu decide (`_copy_direction`) ; la date de
    #   creation (a defaut, de modification) ne departage que des requetes identiques. Le resultat ne depend ni de
    #   l'ordre de lecture ni des dates des fichiers : chaque requete commune est comptee une fois."""
    def first(r: dict[str, Any]) -> str | None:
        return (files.get(r["key"]) or {}).get("first_rid") or _head_rid(r["path"])
    rid = first(row)
    if not rid:
        return None
    sources = []
    mine: dict[str, Any] | None = None
    for r in siblings:
        if r["key"] == row["key"] or r.get("kind") != "main" or first(r) != rid:
            continue
        entry = files.get(r["key"]) or {}
        if entry.get("first_rid"):
            copied = ((entry.get("summary") or {}).get("copied") or {}).get("from") or []
            if str(row["session_id"]) not in copied:
                sources.append(r)
            continue
        mine = mine or _profile(row["path"])
        theirs = _profile(r["path"])
        verdict = _copy_direction(theirs, mine) if theirs and mine else None
        if verdict is None:
            b, own = _birth_ns(r["path"]), _birth_ns(row["path"])
            verdict = b is not None and own is not None and (b, r["key"]) < (own, row["key"])
        if verdict:
            sources.append(r)
    if not sources:
        return None
    paths = sorted(r["path"] for r in sources)
    return {"uuids": _uuid_set(paths), "from": sorted(str(r["session_id"]) for r in sources), "paths": paths}


def _with_lineage(info: dict[str, Any], row: dict[str, Any], state: dict[str, Any] | None,
                  siblings: list[dict[str, Any]] | None, files: dict[str, Any]) -> dict[str, Any]:
    if row["kind"] != "main" or not _needs_lineage(state):
        return info
    copy = (state or {}).get("copy")
    if isinstance(copy, dict) and copy.get("paths"):
        # * Copie dont la fin n'est pas encore lue : origines deja decidees, seul l'ensemble de leurs uuid est relu (en
        #   cache tant qu'elles ne changent pas).
        return {**info, "copied_uuids": _uuid_set(list(copy["paths"])), "copy_from": list(copy.get("from") or []),
                "copy_paths": list(copy["paths"])}
    if not siblings:
        return info
    found = _lineage(row, siblings, files)
    if found is not None:
        info = {**info, "copied_uuids": found["uuids"], "copy_from": found["from"], "copy_paths": found["paths"]}
    return info


def _note_bad_lines(store: EventStore, row: dict[str, Any], reader: CR.TranscriptReader) -> None:
    """Premieres lignes au format inattendu d'un fichier : un incident au journal (une fois, pas a chaque passage)."""
    if reader.new_bad_lines and reader.st["bad_lines"] == reader.new_bad_lines:
        bad = reader.st.get("bad_line") or {}
        store.write_diagnostic("transcript_bad_line", {"client": CLIENT_CLAUDE_CODE, "source": CR.SOURCE,
                                                       "file": os.path.basename(row["path"]), "line": bad.get("line"),
                                                       "error": bad.get("error"), "count": reader.new_bad_lines})


class _Writer:
    """Evenements d'une session ecrits par lots (un segment par lot), filtres par identifiant deja present.

    # * Chaque evenement est encode des son ajout (reduit ou ecarte au-dela de `max_event_bytes`, comme
    #   `EventStore.write_import_events`) : le lot garde ses lignes, pas les evenements, puis le segment est ecrit ligne
    #   a ligne. Lot ecrit apres un ajout qui atteint `FLUSH_EVENTS` evenements ou `FLUSH_BYTES` octets. Constate le
    #   2026-12-11 (session 430e9532, 305 sous-agents) : 19 848 evenements gardes en dicts, puis encodes et joints,
    #   fixaient le pic de memoire de l'import (203 a 214 Mo)."""

    def __init__(self, store: EventStore, session_id: str, existing: set[str] | None = None) -> None:
        from agentwatch.collector import session_index as SI
        self.store, self.session_id, self.existing = store, session_id, existing
        self._si = SI
        self.limit = int(store.config.get("max_event_bytes", 0) or 0)
        self._reset()
        self.stats = {"events": 0, "written": 0, "skipped": 0, "reduced": 0, "dropped": 0}

    def _reset(self) -> None:
        self.lines: list[bytes] = []
        self.nbytes = 0
        self.summary = self._si.empty()
        self.reduced = self.dropped = 0

    def add(self, events: list[dict[str, Any]]) -> None:
        self.stats["events"] += len(events)
        for ev in events:
            if self.existing is not None:
                if ev["event_id"] in self.existing:
                    self.stats["skipped"] += 1
                    continue
                self.existing.add(ev["event_id"])
            line, reduced = encode_import_event(ev, self.limit)
            if line is None:
                self.dropped += 1
                continue
            self.reduced += reduced
            self.lines.append(line)
            self.nbytes += len(line)
            self._si.add(self.summary, ev.get("received_time_ns"), event_origin(ev))
        if len(self.lines) >= FLUSH_EVENTS or self.nbytes >= FLUSH_BYTES:
            self.flush()

    def flush(self) -> None:
        if not self.lines and not self.dropped:
            return
        self.store.write_import_lines(CLIENT_CLAUDE_CODE, self.session_id, self.lines, self.summary, SEGMENT_SUFFIX,
                                      self.dropped)
        self.stats["written"] += len(self.lines)
        self.stats["reduced"] += self.reduced
        self.stats["dropped"] += self.dropped
        self._reset()


def _transcript_segments(store: EventStore, session_id: str) -> list[str]:
    """Segments d'import de transcript d'une session (noms)."""
    seg_dir = os.path.join(store.segments_s, CLIENT_CLAUDE_CODE, session_key(session_id))
    try:
        with os.scandir(longpath(seg_dir)) as it:
            return [e.name for e in it if e.name.startswith("segment-") and e.name.endswith(SEGMENT_SUFFIX + ".jsonl")]
    except OSError:
        return []


def _imported_ids(store: EventStore, session_id: str) -> set[str] | None:
    """Identifiants deja ecrits depuis les transcripts d'une session que l'index incremental ne connait pas encore
    (`import-transcripts --session`, version precedente, arret avant l'enregistrement de l'index). None : aucun segment.
    # * Sans ce filtre, la premiere lecture incrementale recopiait toute la session : analyse juste (dedoublonnage par
    #   event_id) mais stockage double et compteurs d'evenements faux."""
    seg_dir = os.path.join(store.segments_s, CLIENT_CLAUDE_CODE, session_key(session_id))
    try:
        with os.scandir(longpath(seg_dir)) as it:
            names = [e.name for e in it if e.name.startswith("segment-") and e.name.endswith(SEGMENT_SUFFIX + ".jsonl")]
    except OSError:
        return None
    if not names:
        return None
    ids: set[str] = set()
    for name in names:
        try:
            with open(longpath(os.path.join(seg_dir, name)), "rb") as fh:
                for line in fh:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and isinstance(ev.get("event_id"), str):
                        ids.add(ev["event_id"])
        except OSError:
            continue
    return ids


def _over(budget: dict[str, Any] | None, out: dict[str, Any]) -> bool:
    """Passage borne (collecteur continu) : echeance `budget["deadline"]` (horloge `time.monotonic()`) passee, alors
    qu'un fichier au moins a deja ete ouvert (chaque passage avance)."""
    deadline = (budget or {}).get("deadline")
    return deadline is not None and out["files_opened"] > 0 and time.monotonic() >= deadline


def _usage_due(sess: dict[str, Any], entries: list[dict[str, Any]], now_ns: int, cfg: dict[str, Any]) -> bool:
    """Total de session (C3) a reecrire : session au repos (aucune requete ouverte ni evenement retenu), premier
    total, ou dernier ecrit il y a plus de `transcripts.session_usage_s`. ! Sans cette borne, chaque passage de 2 s
    d'une session active ajoutait une copie complete du marqueur ; le dernier etat est toujours ecrit au repos."""
    if not any(e.get("open") or e.get("held_ns") for e in entries):
        return True
    if not (sess.get("usage_eids") or sess.get("usage_eid")):
        return True
    return now_ns - int(sess.get("usage_ns") or 0) >= int(_setting(cfg, "session_usage_s", SESSION_USAGE_S) * 1e9)


def _entry_reader(prev: dict[str, Any] | None, state: dict[str, Any] | None, earlier: bool,
                  sess: dict[str, Any]) -> int | None:
    """Version du lecteur qui a ecrit les premiers evenements d'un fichier lu dans ce passage (None : inconnue, a relire).

    # * Fichier repris a son octet : celle de son entree (le debut a ete lu avant) ; sans entree (index en retard :
    #   l'etat de lecture est ecrit juste apres les segments, l'index jusqu'a 30 s plus tard pendant un rattrapage),
    #   celle de son etat de lecture : un arret entre les deux ne fait pas passer une session de ce lecteur pour
    #   ancienne ; un etat d'une version precedente n'en a pas (a relire). Fichier marque pour relecture, ou lu depuis
    #   son debut sans evenement anterieur de la session : ce lecteur. Lu depuis son debut alors que la session a deja
    #   des evenements que l'index ne rattache a aucun fichier (`import-transcripts --session`, version anterieure) :
    #   ces evenements gagnent (le premier d'un identifiant), sauf s'ils viennent de ce lecteur (`sess["reader"]`)."""
    prev = prev or {}
    if prev.get("reimport"):
        return READER_VERSION
    if state and int(state.get("offset") or 0) > 0:
        return prev.get("reader") if prev else state.get("reader")
    if not earlier or sess.get("reader") == READER_VERSION:
        return READER_VERSION
    return None


def _save_now(home: str, index: dict[str, Any], errors: list[str]) -> bool:
    """Index enregistre sans delai (etape d'une relecture : la suivante n'est faite qu'une fois celle-ci ecrite)."""
    try:
        save_index(home, index)
    except OSError as exc:
        errors.append(f"index non enregistre ({type(exc).__name__}: {exc})")
        return False
    _DIRTY.discard(home)
    _SAVED_AT[home] = time.monotonic()
    _INDEX_CACHE[home] = (_index_sig(home), index)
    return True


def _group_of(sessions: dict[str, Any], session_id: str) -> list[str]:
    """Sessions relues avec `session_id` (groupe de reprises : la part de chacune depend des autres), dont la relecture
    est en cours : fermeture des groupes notes dans leurs travaux."""
    out: set[str] = set()
    todo = [session_id]
    while todo:
        m = todo.pop()
        job = (sessions.get(m) or {}).get("reimport")
        if m in out or not isinstance(job, dict):
            continue
        out.add(m)
        todo.extend(str(x) for x in (job.get("group") or ()))
    return sorted(out)


def _missing_files(index: dict[str, Any], group: list[str], root: str) -> list[str]:
    """Fichiers d'un groupe en cours de relecture (entrees de l'index, et celles d'avant la marque) dont l'absence est
    constatee (`stat`). Dossier des projets absent (disque non monte) : rien."""
    if not os.path.isdir(longpath(root)):
        return []
    members = set(group)
    keys = {k for k, e in index["files"].items() if e.get("session_id") in members}
    for m in group:
        keys.update(((index["sessions"].get(m) or {}).get("reimport") or {}).get("prev") or {})
    gone = []
    for k in sorted(keys):
        try:
            os.stat(longpath(os.path.join(root, *k.split("/"))))
        except FileNotFoundError:
            gone.append(k)
        except OSError:
            pass
    return gone


def _job_dir(home: str, session_id: str, job: dict[str, Any]) -> str | None:
    """Dossier des anciens segments d'une relecture (fixe : numero du travail ; travail d'une version precedente : le
    dossier enregistre)."""
    from agentwatch.collector import reimport as RI
    if job.get("id"):
        return RI.job_dest(home, CLIENT_CLAUDE_CODE, session_id, job["id"])
    return job.get("moved_to")


def _set_aside(store: EventStore, index: dict[str, Any], session_id: str, out: dict[str, Any], root: str) -> bool:
    """Session marquee pour relecture (`reimport`), avant de lire un de ses fichiers : tout son groupe de reprises est
    mis de cote d'un coup. Chaque fichier du groupe doit encore exister (sinon la relecture est annulee,
    `_undo_group`). Puis, par session : etats de lecture et segments d'import de transcript deplaces (jamais
    supprimes, voir `reimport.set_aside`) dans le dossier fixe du travail ; l'index est enregistre aussitot
    (deplacement fait une seule fois : les segments ecrits ensuite sont ceux de la relecture). Hooks et spool restent
    en place. Interruption entre deux deplacements : le passage suivant deplace le reste dans le meme dossier.
    False : rien n'est relu ce passage-ci."""
    from agentwatch.collector import reimport as RI
    home, files, sessions = store.home_s, index["files"], index["sessions"]
    group = _group_of(sessions, session_id)
    gone = _missing_files(index, group, root)
    if gone:
        _undo_group(store, index, group, out["errors"], gone, root)    # * gardee telle quelle (comptee, `doctor`)
        return False
    todo = [m for m in group if not sessions[m]["reimport"].get("moved")]
    legacy = [m for m in todo if not sessions[m]["reimport"].get("id")]
    for m in legacy:
        sessions[m]["reimport"]["id"] = time.time_ns()     # * travail d'une version precedente : dossier fixe d'abord
    if legacy and not _save_now(home, index, out["errors"]):
        return False
    dests: dict[str, str | None] = {}
    for m in todo:
        states = [_state_file(home, k) for k, e in files.items() if e.get("session_id") == m and e.get("reimport")]
        outcome, dest = RI.set_aside(store, CLIENT_CLAUDE_CODE, m, SEGMENT_SUFFIX,
                                     RI.job_dest(home, CLIENT_CLAUDE_CODE, m, sessions[m]["reimport"]["id"]), states)
        if outcome == "failed":
            msg = f"session {m} : anciens segments non deplaces ({dest}) ; relue au prochain passage"
            if msg not in out["errors"]:
                out["errors"].append(msg)     # * une fois, pas une par session du groupe
            return False
        dests[m] = dest
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for m in todo:
        sess = sessions[m]
        for name in ("usage_eids", "usage_eid", "usage_ns"):
            sess.pop(name, None)      # * total de session (C3) a reecrire : l'ancien est parti avec les segments
        sess["reimport"].update(moved=True, moved_to=dests[m], time=now)
        sess.update(dedupe=True, reader=READER_VERSION)
    return _save_now(home, index, out["errors"])


def _undo_group(store: EventStore, index: dict[str, Any], group: list[str], errors: list[str],
                gone: list[str] | tuple[str, ...], root: str) -> bool:
    """Relecture d'un groupe annulee (un de ses transcripts a disparu depuis la marque) : chaque session redevient
    exactement ce qu'elle etait avant (anciens segments, etats de lecture, entrees d'index), gardee telle quelle
    (`reimport_kept`) ; rien n'est supprime. Etapes, chacune reprise telle quelle apres une interruption :
    1. relecture deja commencee : ses segments mis de cote (`<dossier>-relecture`) et ses etats de lecture retires
       (sauf ceux qui seront remis), enregistre (`undo`) avant 2. anciens segments et etats remis depuis le dossier du
       travail, puis 3. index d'avant la marque. Un fichier disparu est compte (`forgotten`). False : etape refusee,
       retentee au passage suivant."""
    from agentwatch.collector import reimport as RI
    home, files, sessions = store.home_s, index["files"], index["sessions"]
    group = [m for m in group if isinstance((sessions.get(m) or {}).get("reimport"), dict)]
    started = [m for m in group if sessions[m]["reimport"].get("moved") and sessions[m]["reimport"].get("undo") is not True]
    fresh = [m for m in started if not sessions[m]["reimport"].get("undo")]
    if fresh:
        # ! Intention enregistree AVANT le premier deplacement (voir `rollouts.undo_reimport`) : coupee ensuite,
        #   l'annulation est finie au passage suivant meme si le transcript est revenu.
        for m in fresh:
            sessions[m]["reimport"]["undo"] = "aside"
        if not _save_now(home, index, errors):
            for m in fresh:
                sessions[m]["reimport"].pop("undo", None)
            return False
    for m in started:
        job = sessions[m]["reimport"]
        dest = _job_dir(home, m, job) or RI.job_dest(home, CLIENT_CLAUDE_CODE, m, f"annule-{time.time_ns()}")
        err = RI.move_new_aside(store, CLIENT_CLAUDE_CODE, m, SEGMENT_SUFFIX, dest)
        if err:
            errors.append(f"session {m} : relecture non annulee ({err}) ; retentee au prochain passage")
            return False
        held = os.path.join(dest, RI.STATES_SUBDIR)
        for k, e in files.items():
            if e.get("session_id") == m and not os.path.exists(longpath(os.path.join(held, os.path.basename(_state_file(home, k))))):
                _unlink_state(home, k)    # * etat de la relecture : la position lue n'est plus celle des anciens segments
    if started:
        for m in started:
            sessions[m]["reimport"]["undo"] = True
        if not _save_now(home, index, errors):
            return False
    states_dir = os.path.join(home, STATE_DIRNAME, STATES_DIRNAME)
    for m in group:
        dest = _job_dir(home, m, sessions[m]["reimport"])
        err = RI.move_back(store, CLIENT_CLAUDE_CODE, m, SEGMENT_SUFFIX, dest, states_dir) if dest else None
        if err:
            errors.append(f"session {m} : anciens segments non remis ({err}) ; retente au prochain passage")
            return False
    lost = set(gone) | set(_missing_files(index, group, root))
    for m in group:
        job = sessions[m]["reimport"]
        prev = job.get("prev")
        restored = {k: e for k, e in (prev or {}).items() if k not in lost}
        for k in [k for k, e in files.items() if e.get("session_id") == m and k not in restored]:
            files.pop(k)              # * fichier lu depuis la marque : ses evenements sont dans la relecture mise de cote
            _unlink_state(home, k)
        for k in lost & set(prev or {}):
            _unlink_state(home, k)
        files.update(restored)
        sess = dict(job.get("sess") or {})
        sess["reimport_kept"] = True
        for k in sorted(lost & set(prev or {})):
            _note_forgotten(sess, k, prev[k])
            sess["stale_lost"] = True
        if prev is None or any(not os.path.exists(longpath(_state_file(home, k))) for k in restored):
            sess["dedupe"] = True     # * etat de lecture absent : relu sans doublon (identifiants deja ecrits ecartes)
        sessions[m] = sess
    return _save_now(home, index, errors)


def _note_forgotten(sess: dict[str, Any], key: str, entry: dict[str, Any]) -> None:
    """Fichier oublie (disparu) : compte dans sa session ; transcript principal : sa premiere requete aussi, qui garde
    la session dans son groupe de reprises (`reimport.plan_claude`) une fois l'entree retiree."""
    sess["forgotten"] = int(sess.get("forgotten") or 0) + 1
    if entry.get("kind") == "main" and entry.get("first_rid"):
        sess["forgotten_head"] = [key.rsplit("/", 1)[0], str(entry["first_rid"])]


def _unlink_state(home: str, key: str) -> None:
    try:
        os.unlink(longpath(_state_file(home, key)))
    except OSError:
        pass


def _end_group(index: dict[str, Any], session_id: str) -> None:
    """Relecture terminee quand chaque session de son groupe est mise de cote et que plus aucun de leurs fichiers ne
    porte la marque : travaux retires (jusque-la, ils gardent de quoi annuler tout le groupe)."""
    sessions = index["sessions"]
    group = _group_of(sessions, session_id)
    if not group or any(not sessions[m]["reimport"].get("moved") or sessions[m]["reimport"].get("undo") for m in group):
        return
    members = set(group)
    if any(e.get("reimport") and e.get("session_id") in members for e in index["files"].values()):
        return
    for m in group:
        sessions[m].pop("reimport", None)


def _session_pass(store: EventStore, cfg: dict[str, Any], key: bytes, index: dict[str, Any], session_id: str,
                  rows: list[dict[str, Any]], todo: set[str], now_ns: int, out: dict[str, Any],
                  budget: dict[str, Any] | None = None, siblings: dict[str, list[dict[str, Any]]] | None = None,
                  root: str | None = None) -> None:
    """Lit les fichiers modifies d'une session (principal d'abord), ecrit ses evenements, puis met l'index a jour.
    `budget` : {"deadline", "max_bytes"} d'un passage borne ; les fichiers non lus restent a lire (index inchange).
    `siblings` : {dossier de projet: transcripts principaux} (historique recopie d'une session anterieure)."""
    home, files = store.home_s, index["files"]
    max_bytes = int((budget or {}).get("max_bytes") or 0)
    hooks = hook_calls(store, session_id)
    metas = {r["key"]: (_read_sidecar(r["meta_path"]) if r["key"] in todo or "meta" not in files.get(r["key"], {})
                        else files[r["key"]]["meta"]) for r in rows if r["kind"] == "sub"}
    spawned = {m["tool_use_id"]: r["agent_id"] for r in rows if (m := metas.get(r["key"])) and m.get("tool_use_id")}
    # * Session jamais vue par l'index, ou relue entierement a part (`import_session`) : ce qui est deja ecrit n'est pas
    #   reecrit. Le filtre reste actif (`dedupe`) tant qu'un de ses fichiers n'est pas lu jusqu'au bout (tranches,
    #   fichiers reportes a un passage suivant).
    sess = index["sessions"].setdefault(session_id, {})
    job = sess.get("reimport")
    if isinstance(job, dict) and job.get("undo"):
        return                    # * annulation de la relecture commencee, etape refusee : rien n'est relu avant sa fin
    if isinstance(job, dict) and not job.get("moved") and not _set_aside(
            store, index, session_id, out, root or os.path.abspath(str(claude_projects_dir(cfg)))):
        return                    # * anciens segments pas encore mis de cote : rien n'est relu (passage suivant)
    known = any(r["key"] in files for r in rows)
    existing = _imported_ids(store, session_id) if not known or sess.get("dedupe") else None
    earlier = bool(existing)      # * evenements deja ecrits que l'index ne rattache a aucun fichier (`_entry_reader`)
    writer = _Writer(store, session_id, existing)
    updates: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    pending = sorted((r for r in rows if r["key"] in todo), key=lambda r: (r["kind"] != "main", r["key"]))
    for i, row in enumerate(pending):
        if _over(budget, out):
            out["deferred"] += len(pending) - i
            break
        k = row["key"]
        state = _load_state(home, k)
        info = _with_lineage(_info(row, metas.get(k, {}), spawned), row, state,
                             (siblings or {}).get(k.rsplit("/", 1)[0]), files)
        out["files_opened"] += 1
        try:
            reader, got = _read_one(row, info, key, cfg, state, hooks, now_ns, max_bytes)
        except OSError as exc:
            out["errors"].append(f"{k} : {type(exc).__name__}: {exc}")
            continue
        writer.add(reader.events)
        _note_bad_lines(store, row, reader)
        out["bad_lines"] += reader.new_bad_lines
        # * Un fichier ouvert sans ligne nouvelle (requete a clore, evenement retenu) n'est pas une lecture : sinon le
        #   collecteur continu ne ralentirait jamais.
        out["files_read"] += bool(got["lines"])
        out["lines"] += got["lines"]
        out["bytes"] += got["bytes"]
        out["more"] += got["more"]
        if got["lines"]:
            out["read_paths"].append(row["path"])
        # * Signature gardee meme si la derniere ligne est incomplete : relu quand le fichier change, ou pour clore sa
        #   requete une fois inactif (`_plan`), pas a chaque passage. Seule une lecture bornee (`more`) reste a finir.
        sig = None if got["more"] else [row["size"], row["mtime_ns"]]
        entry = {"sig": sig, "session_id": session_id, "agent_id": row["agent_id"], "kind": row["kind"],
                 "offset": reader.st["offset"], "open": reader.is_open(), "last_ns": reader.st["last_ns"],
                 "held_ns": reader.held_since(), "first_rid": reader.st["first_rid"],
                 "meta": metas.get(k, {}), "summary": reader.summary()}
        version = _entry_reader(files.get(k), state, earlier, sess)
        if version is not None:
            entry["reader"] = version
            reader.st["reader"] = version     # * aussi dans l'etat de lecture, ecrit avant l'index (`_entry_reader`)
        else:
            reader.st.pop("reader", None)
        updates[k] = (reader.st, entry)
    entries = [updates[r["key"]][1] if r["key"] in updates else files.get(r["key"], {}) for r in rows]
    summaries = [(r, metas.get(r["key"], {}), e.get("summary")) for r, e in zip(rows, entries)]
    old_ids = list(sess.get("usage_eids") or ([sess["usage_eid"]] if sess.get("usage_eid") else []))
    usage_evs = session_usage_events(session_id, [s for s in summaries if s[2]], key, cfg) if updates else []
    if usage_evs and not _usage_due(sess, entries, now_ns, cfg):
        usage_evs = []
    writer.add([ev for i, ev in enumerate(usage_evs) if i >= len(old_ids) or ev["event_id"] != old_ids[i]])
    try:
        writer.flush()
        store.merge_import_segments(CLIENT_CLAUDE_CODE, session_id, SEGMENT_SUFFIX, int(_setting(cfg, "max_segments", 30)))
    except OSError as exc:
        out["errors"].append(f"session {session_id} : ecriture impossible ({type(exc).__name__}: {exc}), relue au prochain passage")
        return
    for k, (st, entry) in updates.items():
        try:
            _save_state(home, k, st)
        except OSError as exc:
            out["errors"].append(f"{k} : etat non enregistre ({type(exc).__name__})")
            continue
        files[k] = entry
    if usage_evs:
        sess["usage_eids"] = [ev["event_id"] for ev in usage_evs]
        sess["usage_ns"] = now_ns
        sess.pop("usage_eid", None)
        out["usage_written"] = True      # * index a enregistrer sans delai : sinon un redemarrage reecrirait ce total
    if isinstance(sess.get("reimport"), dict):
        _end_group(index, session_id)    # * relecture : chaque fichier marque du groupe est relu (au moins en partie)
    if existing is not None:
        # * Filtre garde tant qu'un fichier de la session n'est pas lu jusqu'a sa fin ACTUELLE (tranche, fichier
        #   reporte, fichier qui a grandi depuis sa derniere lecture) ou garde des evenements en attente des hooks :
        #   ils seraient sinon ecrits une seconde fois au passage suivant.
        done = all((e := files.get(r["key"]) or {}).get("sig") == [r["size"], r["mtime_ns"]] and e.get("held_ns") is None
                   for r in rows)
        if done:
            sess.pop("dedupe", None)
        else:
            sess["dedupe"] = True
    else:
        sess.pop("dedupe", None)
    for name in ("written", "reduced", "dropped"):
        out[f"events_{name}" if name == "written" else f"{name}_events"] += writer.stats[name]
    out["open_files"] += sum(1 for _st, e in updates.values() if e["open"])


def _plan(found: dict[str, dict[str, Any]], index: dict[str, Any], now_ns: int, idle_ns: int,
          days: float | None, hold_ns: int = CR.HOOK_GRACE_NS) -> tuple[dict[str, list[dict[str, Any]]], dict[str, set[str]], dict[str, int]]:
    """(fichiers par session, fichiers a lire par session, compteurs). Un fichier est lu s'il est nouveau, si sa
    signature a change, si sa derniere requete attend d'etre close (fichier inactif depuis `idle_ns`), ou si un
    evenement retenu pour les hooks a fini d'attendre (`hold_ns`). `days` ne borne que la premiere decouverte d'une
    session : une session deja importee est suivie quel que soit son age."""
    files = index["files"]
    by_session: dict[str, list[dict[str, Any]]] = {}
    for row in found.values():
        by_session.setdefault(row["session_id"], []).append(row)
    cutoff = time.time_ns() - int(days * 86400e9) if days else None
    todo: dict[str, set[str]] = {}
    stats = {"skipped_unchanged": 0, "outside_window": 0}
    for sid, rows in by_session.items():
        known = any(r["key"] in files for r in rows) or bool((index["sessions"].get(sid) or {}).get("reimport"))
        if not known and cutoff is not None and max(r["mtime_ns"] for r in rows) < cutoff:
            stats["outside_window"] += len(rows)
            continue
        for r in rows:
            e = files.get(r["key"])
            due = e is not None and ((e.get("open") and now_ns - int(e.get("last_ns") or r["mtime_ns"]) > idle_ns)
                                     or (e.get("held_ns") is not None and now_ns - int(e["held_ns"]) >= hold_ns))
            if e is None or e.get("sig") != [r["size"], r["mtime_ns"]] or due:
                todo.setdefault(sid, set()).add(r["key"])
            else:
                stats["skipped_unchanged"] += 1
    return by_session, todo, stats


def _forget_missing(store: EventStore | str, index: dict[str, Any], found: dict[str, dict[str, Any]], root: str,
                    errors: list[str] | None = None) -> int:
    """Fichiers disparus (nettoyage du client), absence confirmee par `stat` : leur etat est retire ; leurs evenements
    importes restent. La session en garde la trace (`forgotten`, et pour un transcript principal sa premiere requete,
    `forgotten_head`, qui le garde dans son groupe de reprises) : `reimport` ne la relira jamais en partie, ce qui
    perdrait les evenements du fichier disparu (quelle que soit la version du lecteur qui l'a lu). Un fichier d'une
    session en cours de relecture : la relecture de son groupe est annulee (`_undo_group`).
    ! Dossier des projets absent (disque non monte, reglage errone) : rien n'est oublie, sinon tout serait relu."""
    if not os.path.isdir(longpath(root)):
        return 0
    if isinstance(store, str):
        store = EventStore(store, {})
    errors = [] if errors is None else errors
    home, sessions = store.home_s, index["sessions"]
    gone = []
    for k in [k for k in index["files"] if k not in found]:
        # ! Un dossier illisible un instant (verrou, droits) est liste vide (`_entries`) : seul un fichier dont
        #   l'absence est constatee est oublie, sinon toute la session serait relue (et ses totaux recomptes).
        try:
            os.stat(longpath(os.path.join(root, *k.split("/"))))
        except FileNotFoundError:
            gone.append(k)
        except OSError:
            pass
    # * annulation commencee (1re etape faite) : terminee meme si le fichier disparu est revenu depuis
    undo: set[str] = {sid for sid, s in sessions.items() if isinstance(s, dict) and isinstance(s.get("reimport"), dict)
                      and s["reimport"].get("undo")}
    for k in gone:
        e = index["files"][k]
        sid = str(e.get("session_id"))
        sess = sessions.setdefault(sid, {})
        if isinstance(sess.get("reimport"), dict):
            undo.add(sid)             # * entree retiree et comptee par l'annulation (retentee tant qu'elle echoue)
            continue
        index["files"].pop(k)
        _note_forgotten(sess, k, e)
        if "offset" in e and e.get("reader") != READER_VERSION:
            sess["stale_lost"] = True
        _unlink_state(home, k)
    for sid in sorted(undo):
        group = _group_of(sessions, sid)
        if group:
            _undo_group(store, index, group, errors, gone, root)
    return len(gone)


LIVE_NS = 600 * 1_000_000_000         # * session modifiee depuis moins de 10 min : en cours


def live_first(todo: dict[str, set[str]], by_session: dict[str, list[dict[str, Any]]], files: dict[str, Any],
               now_ns: int) -> list[str]:
    """Ordre des sessions d'un passage : d'abord le direct (session deja suivie dont un fichier lu jusqu'au bout a
    grandi, ou session modifiee depuis moins de 10 min), puis les fichiers a finir (lus par tranches, requete a clore),
    puis les sessions jamais lues, la plus recente d'abord (rattrapage : l'historique recent apparait en premier). Les
    sessions sont independantes : l'ordre ne change pas les evenements."""
    def rank(sid: str) -> tuple[int, int]:
        newest = max(r["mtime_ns"] for r in by_session[sid])
        grown = any((files.get(k) or {}).get("sig") for k in todo[sid])
        known = any(r["key"] in files for r in by_session[sid])
        return (0 if grown or newest >= now_ns - LIVE_NS else 1 if known else 2), -newest
    return sorted(todo, key=rank)


def import_changed(home: str, cfg: dict[str, Any], days: float | None = None, progress: Any = None,
                   store: EventStore | None = None, deadline: float | None = None,
                   max_bytes: int = 0, only: set[str] | None = None) -> dict[str, Any]:
    """Passage incremental sur tous les transcripts decouverts : seuls les fichiers nouveaux ou modifies sont ouverts,
    dans l'ordre `live_first`. Un passage sans changement ne lit que l'index et la liste des dossiers, et ne reecrit rien.

    `progress(etat)` recoit apres chaque session {sessions_done, sessions_total, files_read, events_written}.
    # * Passage borne (collecteur continu) : passe `deadline` (horloge `time.monotonic()`), aucun nouveau fichier n'est
    #   commence (`deferred` : fichiers laisses au passage suivant) ; `max_bytes` borne les octets lus par fichier
    #   (`more` : fichiers a finir, lus par tranches).
    Resultat : files_checked, files_opened, files_read (fichiers ou une ligne nouvelle a ete lue), skipped_unchanged,
    outside_window, sessions, lines, bytes, events_written, reduced_events, dropped_events, open_files, forgotten,
    deferred, more, bad_lines (lignes au format inattendu, sautees), read_paths, errors, duration_ms. Ne leve pas pour
    un fichier illisible. `only` : ces sessions seulement (`reimport`)."""
    t0 = time.perf_counter()
    store = store or EventStore(home, cfg)
    home = store.home_s
    found = discover_transcripts(cfg)
    index = _index_for(home)
    known = len(index["files"])
    now_ns = time.time_ns()
    idle_ns = int(_setting(cfg, "request_idle_s", CR.REQUEST_IDLE_NS / 1e9) * 1e9)
    hold_ns = int(_setting(cfg, "hook_grace_s", CR.HOOK_GRACE_NS / 1e9) * 1e9)
    root = os.path.abspath(str(claude_projects_dir(cfg)))
    errors: list[str] = []
    forgotten = _forget_missing(store, index, found, root, errors)     # * avant le plan : relecture annulee comprise
    by_session, todo, plan_stats = _plan(found, index, now_ns, idle_ns, days, hold_ns)
    if only is not None:
        todo = {sid: keys for sid, keys in todo.items() if sid in only}
    out: dict[str, Any] = {"files_checked": len(found), "files_opened": 0, "files_read": 0, **plan_stats,
                           "sessions": len(todo), "lines": 0, "bytes": 0, "events_written": 0, "reduced_events": 0,
                           "dropped_events": 0, "open_files": 0, "forgotten": forgotten,
                           "deferred": 0, "more": 0, "bad_lines": 0, "read_paths": [], "errors": errors}
    if todo:
        key = P.ensure_key(home)
        order = live_first(todo, by_session, index["files"], now_ns)
        budget = {"deadline": deadline, "max_bytes": max_bytes}
        siblings: dict[str, list[dict[str, Any]]] = {}
        for r in found.values():
            if r["kind"] == "main":
                siblings.setdefault(r["key"].rsplit("/", 1)[0], []).append(r)
        last_save = time.perf_counter()
        for i, sid in enumerate(order, 1):
            if _over(budget, out):
                out["deferred"] += sum(len(todo[s]) for s in order[i - 1:])
                break
            try:
                _session_pass(store, cfg, key, index, sid, by_session[sid], todo[sid], now_ns, out, budget, siblings, root)
            except Exception as exc:  # noqa: BLE001 - une session illisible ne bloque pas les autres
                out["errors"].append(f"session {sid} : {type(exc).__name__}: {exc}")
            if time.perf_counter() - last_save > 30:
                _commit_index(home, index, cfg, out, force=True)       # * import long : un arret ne fait pas tout relire
                last_save = time.perf_counter()
            if progress is not None:
                progress({"sessions_done": i, "sessions_total": len(order), "files_read": out["files_read"],
                          "events_written": out["events_written"]})
    if todo or out["forgotten"]:
        _record_run(index, out)
        # * Ecriture differee seulement pour le collecteur continu (`deadline`) ; un import ponctuel enregistre tout
        #   avant de finir, et un total de session ecrit l'est aussitot (sinon reecrit au redemarrage).
        _commit_index(home, index, cfg, out, force=bool(out["forgotten"]) or len(index["files"]) != known
                      or deadline is None or bool(out.pop("usage_written", False)))
    elif home in _DIRTY:
        _commit_index(home, index, cfg, out, force=False)     # * session au repos : l'ecriture differee ne traine pas
    out.pop("usage_written", None)
    out["duration_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out


def _record_run(index: dict[str, Any], out: dict[str, Any]) -> None:
    """Trace du passage (`doctor`, sante) ; les erreurs passees sont gardees (20 au plus) avec leur date."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    index["last_run"] = {"time": now, "files_checked": out["files_checked"], "files_read": out["files_read"],
                         "lines": out["lines"], "events": out["events_written"], "errors": len(out["errors"])}
    if out["events_written"]:
        index["last_import"] = {"time": now, "files": out["files_read"], "events": out["events_written"]}
    if out["errors"]:
        index["errors"] = ([{"time": now, "error": e[:300]} for e in out["errors"]] + list(index.get("errors") or []))[:20]


# --------------------------------------------------------------------------- import d'une session (commande)
def _session_rows(cfg: dict[str, Any], view: SessionView) -> list[dict[str, Any]]:
    """Fichiers d'une session connue du store : chemin du SessionStart des hooks, projet + session, sinon recherche
    de l'identifiant dans tous les projets."""
    stored = next((m.meta.get("transcript_path") for m in view.markers if m.phase == S.PHASE_SESSION_START and m.meta.get("transcript_path")), None)
    main, subs = find_transcripts(view.project_dir, view.session_id, cfg, stored)
    if main is not None:
        root = os.path.abspath(str(claude_projects_dir(cfg)))
        out = []
        for p, kind in [(main, "main"), *[(s, "sub") for s in subs]]:
            path = shortpath(str(p))
            try:
                st = os.stat(longpath(path))
            except OSError:
                continue
            rel = os.path.relpath(path, root).replace("\\", "/") if path.lower().startswith(root.lower()) else os.path.basename(path)
            name = os.path.basename(path)
            out.append({"key": rel, "path": path, "kind": kind, "session_id": view.session_id,
                        "agent_id": name[len("agent-"):-len(".jsonl")] if kind == "sub" else None,
                        "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns),
                        "meta_path": path[:-len(".jsonl")] + ".meta.json" if kind == "sub" else None})
        calls: dict[str, dict[str, Any]] = {}
        main_s = shortpath(str(main))
        _subagent_rows(os.path.join(main_s[:-len(".jsonl")], "subagents"), root, str(view.session_id), calls)
        out.extend(r for r in sorted(calls.values(), key=lambda r: r["key"]) if r["kind"] == "calls")
        return out
    return [r for r in discover_transcripts(cfg).values() if view.session_id and r["session_id"] == view.session_id]


def import_session(store: EventStore, cfg: dict[str, Any], client: str, skey: str, view: SessionView,
                   existing_ids: set[str]) -> dict[str, Any]:
    """Importe la session complete depuis ses transcripts (relecture entiere, sans l'etat incremental) ; idempotent :
    identifiants derives du contenu, un evenement deja present (`existing_ids`) n'est pas reecrit. A appeler sous le
    verrou du collecteur (`follow.FollowLock`) : la session est marquee pour que le suivi incremental n'en reecrive
    rien (`mark_reimported`)."""
    summary: dict[str, Any] = {"client": client, "session": skey, "transcript": None, "subagent_transcripts": 0, "requests": 0,
                               "total_tokens": None, "observed_tokens": None, "usage_coverage": None, "copied": None,
                               "calls_matched": 0, "calls_without_hook_events": 0, "written": 0, "skipped": 0,
                               "warnings": []}
    if client != CLIENT_CLAUDE_CODE:
        summary["warnings"].append("transcripts lus pour claude-code seulement (rollouts Codex non lus)")
        return summary
    rows = _session_rows(cfg, view)
    main = next((r for r in rows if r["kind"] == "main"), None)
    if main is None or not view.session_id:
        summary["warnings"].append(f"transcript introuvable (projet {view.project_dir!r}, session {view.session_id!r}, "
                                   f"dossier {claude_projects_dir(cfg)})")
        return summary
    key = P.ensure_key(store.home_s)
    hooks = hook_calls(store, view.session_id)
    metas = {r["key"]: _read_sidecar(r["meta_path"]) for r in rows if r["kind"] == "sub"}
    spawned = {m["tool_use_id"]: r["agent_id"] for r in rows if (m := metas.get(r["key"])) and m.get("tool_use_id")}
    first = not _transcript_segments(store, view.session_id)    # * aucun evenement d'un lecteur anterieur
    writer = _Writer(store, view.session_id, existing_ids)
    summaries = []
    now_ns = time.time_ns()
    siblings = _main_siblings(main)
    files = _index_for(store.home_s)["files"]        # * part deja fixee des transcripts lus par le suivi (`_lineage`)
    for row in sorted(rows, key=lambda r: (r["kind"] != "main", r["key"])):
        info = _with_lineage(_info(row, metas.get(row["key"], {}), spawned), row, None, siblings, files)
        try:
            # * Relecture complete sans etat : rien n'est retenu pour les hooks (aucun passage suivant pour l'ecrire).
            reader, _got = _read_one(row, info, key, cfg, None, hooks, now_ns, hold=False)
        except OSError as exc:
            summary["warnings"].append(f"{os.path.basename(row['path'])} : {type(exc).__name__}: {exc}")
            continue
        writer.add(reader.events)
        summaries.append((row, metas.get(row["key"], {}), reader.summary()))
        summary["calls_matched"] += reader.st["allocations"]          # * appels avec une part d'usage attribuee
        summary["calls_without_hook_events"] += reader.calls_without_hooks()
        summary["warnings"].extend(_reader_warnings(row, reader))
    thread = next((s for r, _m, s in summaries if r is main), None)
    for r, _m, s in summaries:
        if r["kind"] == "calls" and thread is not None:
            thread = merge_summaries(thread, s)          # * requetes hors conversation : comptees avec le fil principal
    if thread is not None:
        summary.update({k: thread[k] for k in ("requests", "total_tokens", "observed_tokens", "usage_coverage", "copied")})
    writer.add(session_usage_events(view.session_id, summaries, key, cfg))
    try:
        writer.flush()
        if writer.stats["written"]:
            # * Le suivi incremental reprendra a ses propres positions : il doit ecarter ce qui vient d'etre ecrit.
            mark_reimported(store.home_s, view.session_id, current=first)
    except OSError as exc:
        summary["warnings"].append(f"ecriture impossible ({type(exc).__name__}: {exc})")
    summary.update({"transcript": main["path"], "subagent_transcripts": sum(1 for r in rows if r["kind"] == "sub"),
                    "written": writer.stats["written"],
                    "skipped": writer.stats["skipped"]})
    if writer.stats["dropped"]:
        summary["warnings"].append(f"{writer.stats['dropped']} evenement(s) trop volumineux ecarte(s) (max_event_bytes)")
    return summary


def _main_siblings(main: dict[str, Any]) -> list[dict[str, Any]]:
    """Transcripts principaux du dossier de projet de `main` (reprise ou bifurcation, voir `_lineage`), avec les cles
    de l'index (`<projet>/<fichier>`)."""
    folder = os.path.dirname(main["path"])
    prefix = main["key"].rsplit("/", 1)[0] + "/" if "/" in main["key"] else ""
    rows = [{"key": prefix + e.name, "path": os.path.join(folder, e.name), "kind": "main",
             "session_id": e.name[:-len(".jsonl")]}
            for e in _entries(folder) if e.name.endswith(".jsonl") and e.is_file()]
    return [r if r["session_id"] != main["session_id"] else {**r, "key": main["key"]} for r in rows]


def _reader_warnings(row: dict[str, Any], reader: CR.TranscriptReader) -> list[str]:
    name, counts, out = os.path.basename(row["path"]), reader.st["counts"], []
    for label in ("<ligne JSON invalide>", "<ligne JSON non objet>", "<ligne trop longue, ignoree>",
                  "<ligne au format inattendu, ignoree>"):
        if counts.get(label):
            out.append(f"{name} : {counts[label]} {label.strip('<>')}")
    if reader.st["tail_partial"]:
        out.append(f"{name} : derniere ligne incomplete ignoree (ecriture en cours possible)")
    if reader.st["req"] is not None:
        out.append(f"{name} : derniere requete encore ouverte (fichier actif) : lue au prochain import")
    return out
