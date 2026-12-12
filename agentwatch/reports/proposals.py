"""Taches repetitives a outiller (contrat A1) : motifs qui reviennent d'une session a l'autre, et brouillons d'outils.

Deux etages, pour fusionner des sessions sans relire leurs appels :
- `session_shapes(view)` : donnees compactes d'UNE session (JSON, moins de 50 Ko pour une grosse session) : suites
  d'appels (n-grammes de formes d'appels, `automation_candidates.call_shape`), chaines d'outils MCP par serveur,
  commandes normalisees (`op_key`), signatures des paragraphes de consignes (MinHash) et empreintes des delegations a
  des sous-agents. Chaque entree porte son gain ESTIME dans la session (reports/savings.py) ;
- `mine_patterns(formes, min_sessions=3)` : motifs presents dans au moins `min_sessions` sessions distinctes, etapes
  mecaniques ou de jugement, gains sommes, artefact suggere (skill, outil MCP, script, regle) et sa justification.
`draft(motif, dossier)` ecrit les brouillons (SKILL.md, contrat d'outil MCP, extrait CLAUDE.md / AGENTS.md) sans jamais
ecraser un fichier ; `build_proposals` et `render_proposals_markdown` servent la commande `agentwatch proposals`.

# * Suites : par agent et par tour, coordination exclue ; les repetitions d'une meme forme forment une etape (lire trois
#   fichiers = `read` x3) ; une edition ou une ecriture coupe la suite (contenu compose : lire, modifier, verifier n'est
#   pas a scripter). Chaines MCP : appels d'UN serveur par agent et par tour, un appel intercale ne les coupe pas. Une
#   occurrence ne compte que si ses etapes ont coute au moins un aller-retour du modele (sinon rien a gagner).
# * Etape mecanique : meme contenu partout (seules les cibles et les reglages changent) et meme statut. Etape de
#   jugement : contenu compose par le modele qui change (requete, code, message, commande non reconnue) ou statut
#   variable (branchement). Le texte n'est jamais garde : empreintes courtes seulement.
# * Consignes : signatures MinHash des paragraphes (cle locale, contrat C4), regroupees par similarite (0,6 par defaut,
#   estimation a +/- 0,09 pres) ; delegations : empreinte exacte de la consigne transmise.
# ! Constate le 2026-12-11 : les rangs 2 a 4 (sur 50) etaient des instantanes JSON (snapshot_id, plan_revision differents a
#   chaque tour) envoyes comme messages « utilisateur » par un pilote d'agents a des sessions `codex exec`, presentes comme
#   « texte long redonne par l'utilisateur » (~970 000 tokens). Un message fait d'un objet JSON n'est plus une consigne ;
#   le message « utilisateur » d'une session non interactive vient de l'orchestrateur, et seules ses reprises EXACTES
#   comptent (ses quasi-doublons sont des instances d'un modele dont changent les identifiants ou les revisions).
# * Gains (estimations) : suites et chaines = reponses du modele evitees si les etapes partent d'un bloc (fusion : le
#   contenu reste lu) ; commandes et delegations = sortie pour ecrire le texte (longueur / 4 en bas, part de sortie de
#   la requete emettrice en haut) ; consignes = texte redonne (longueur / 4 en haut, 0 en bas : le fichier
#   d'instructions est relu a chaque session). Classement : milieu de la fourchette en tokens (entree non mise en cache
#   + sortie), puis temps, puis sessions, puis occurrences.
# ! Motifs differents non additionnables : une suite et ses sous-suites portent sur les memes appels.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable

from agentwatch import __version__
from agentwatch.core import normalize as N
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, SessionView
from agentwatch.core.usage import BYTES_PER_TOKEN, as_count
from agentwatch.detectors import automation_candidates as D
from agentwatch.detectors import base as B
from agentwatch.detectors.repeated_guidance import instructions_file
from agentwatch.reports import savings as SV

# * 2 : paragraphes des sessions non interactives sous le role de l'orchestrateur, avec leur empreinte exacte (`fp`) ;
#   messages faits d'un objet JSON ecartes.
SHAPES_VERSION = 2
PROPOSALS_VERSION = "1.1"
KINDS = ("call_sequence", "mcp_chain", "command", "guidance", "delegation")
ARTIFACTS = ("skill", "mcp_tool", "script", "rule")
DEFAULTS: dict[str, Any] = {
    "min_sessions": 3, "max_len": 4, "max_sequences": 80, "max_chains": 40, "max_commands": 30,
    "max_paragraphs": 30, "max_delegations": 20, "min_command_chars": 80, "guidance_min_chars": 80,
    "long_text_chars": 4000, "similarity": 0.6, "dominance": 0.8, "max_patterns": 50, "top": 10,
}
RANKING_CRITERIA = ["gain estime total, milieu de la fourchette (entree non mise en cache + sortie ; estimation)",
                    "temps estime, milieu de la fourchette", "sessions distinctes", "occurrences"]
_SHELL_READ_OPS = {"read", "search", "list", "vcs_read", "read_multi"}
_LOCAL_OPS = _SHELL_READ_OPS | {"run_tests", "build", "run_script", "edit", "write"}
_DELEGATION_TOOLS = {"Agent", "Task", "collaboration.spawn_agent", "collaboration.followup_task"}
_PROMPT_KEYS = ("message", "prompt", "task", "instructions")
_AGENT_TYPE_KEYS = ("subagent_type", "agent_type")
# * Tokens de l'appel court qui remplace le texte compose (nom du script ou de la tache) : retires de la borne basse.
_INVOCATION_TOKENS = {"command": 25, "delegation": 50}
_STATUS_BITS = {S.STATUS_SUCCESS: 1, S.STATUS_ERROR: 2, S.STATUS_TIMEOUT: 2, S.STATUS_DENIED: 2}
_STATUS_NAMES = ((1, "success"), (2, "error"), (4, "other"))
# * Parametres substitues (cible ou reglage) en plus de ceux du detecteur D : identifiants, chemins, noms et reglages
#   courants. Tout autre parametre qui varie est du contenu compose par le modele.
_TARGET_RE = re.compile(r"(?:^|_)(?:id|ids|path|paths|dir|dirs|name|names|file|files|url|uri)$|[a-z](?:Id|Ids|Path|Name|Url|Uri)$")
_SETTING_RE = re.compile(r"(?i)(?:^|_)(?:max|min|limit|offset|page|cursor|count|start|end|line|lines|first|last|skip|top|"
                         r"timeout|verify|confirm|refresh|stream|format|mode|depth|size|level|sort|order|arch|lang|"
                         r"language|encoding|verbose|force|recursive|results)(?:_|$)")
_VOLATILE = {"timeout", "timeout_ms", "yield_time_ms", "max_output_tokens", "run_in_background", "description"}
_SIG_HEX = 128          # * 32 valeurs de 16 bits (collector/rollouts.py, paragraph_signature)
# * Origine d'un fil Codex (session_meta.source) sans utilisateur au clavier : `codex exec`, Codex appele comme serveur MCP.
NON_INTERACTIVE_SOURCES = {"exec", "mcp"}
_SIG_BANDS = 16         # * bandes de 2 valeurs : paires candidates, verifiees ensuite sur la signature entiere
_BUCKET_COMPARE = 8


def settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Reglages `proposals.*` de la configuration, valeurs par defaut sinon (une valeur non numerique est ignoree)."""
    sec = (cfg or {}).get("proposals")
    out = dict(DEFAULTS)
    if isinstance(sec, dict):
        out.update({k: v for k, v in sec.items() if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool)})
    return out


_gap_ms = B.response_gap_ms


def _digest(obj: Any, size: int = 6) -> str:
    return hashlib.sha256(N.canonical_json(obj).encode("utf-8", "replace")).hexdigest()[:size]


def _short(text: Any, limit: int = 60) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


# ---------------------------------------------------------------------------------------------- faits par appel
def _substituted(key: str) -> bool:
    """Parametre qu'un outil prendrait en entree telle quelle (cible ou reglage), pas un contenu compose."""
    return key in D.TARGET_PARAMS or bool(_TARGET_RE.search(key) or _SETTING_RE.search(key))


def _own_param(c: Call, key: str) -> bool:
    """Parametre donne par le modele : hors cles internes et, sauf pour un outil MCP, hors cles derivees a l'ingestion."""
    return not key.startswith("_") and (bool(c.mcp_server) or key not in D.DERIVED_PARAMS)


def _param_values(c: Call) -> dict[str, Any]:
    """Parametres de l'appel, en clair ou en empreinte (jamais de texte de plus que ce que le magasin garde)."""
    plain = {k: v for k, v in c.params.items() if _own_param(c, k)}
    fps = c.params.get("_fp") if isinstance(c.params.get("_fp"), dict) else {}
    return {**plain, **{k: v for k, v in fps.items() if k not in plain}}


def _json_type(v: Any) -> str:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    if isinstance(v, (list, tuple)):
        return "array"
    return "object" if isinstance(v, dict) else "string"


def _fact(c: Call) -> tuple[str, str, int]:
    """(empreinte du contenu, empreinte de la cible, bit de statut) d'un appel. Shell : commande reconnue = son
    operation (la cible change seule) ; commande non reconnue ou script en ligne = son texte (contenu compose)."""
    bit = _STATUS_BITS.get(c.status, 4)
    if c.category == S.CAT_SHELL:
        composed = c.op in ("unknown", "other") or bool((c.op_params or {}).get("inline"))
        text = c.op_key or c.target
        return _digest(text if composed else c.op), _digest(text), bit
    values = _param_values(c)
    content = {k: v for k, v in values.items() if not _substituted(k)}
    target = {k: v for k, v in values.items() if _substituted(k) and k not in _VOLATILE}
    return _digest(content), _digest([c.target_key, target]), bit


# ---------------------------------------------------------------------------------------------- suites par session
def _runs(calls: list[Call], token: Callable[[Call], str]) -> list[tuple[str, list[Call]]]:
    """Appels consecutifs de meme jeton fusionnes en une etape (jeton, appels)."""
    runs: list[tuple[str, list[Call]]] = []
    for c in calls:
        t = token(c)
        if runs and runs[-1][0] == t:
            runs[-1][1].append(c)
        else:
            runs.append((t, [c]))
    return runs


def _work_segments(view: SessionView) -> list[list[Call]]:
    """Appels de travail par agent et par tour, dans l'ordre ; coordination exclue ; une edition ou une ecriture coupe."""
    open_: dict[tuple[str, Any], list[Call]] = {}
    out: list[list[Call]] = []
    for c in view.calls:
        if D.is_coordination(c):
            continue
        key = (c.agent_key, c.turn_index)
        if c.category in (S.CAT_EDIT, S.CAT_WRITE):
            seg = open_.pop(key, None)
            if seg:
                out.append(seg)
            continue
        open_.setdefault(key, []).append(c)
    out.extend(open_.values())
    return out


def _chain_segments(view: SessionView) -> dict[str, list[list[Call]]]:
    """Appels MCP de chaque serveur, par agent et par tour, dans l'ordre."""
    by: dict[tuple[str, str, Any], list[Call]] = defaultdict(list)
    for c in view.calls:
        if c.mcp_server and c.mcp_tool:
            by[(c.mcp_server, c.agent_key, c.turn_index)].append(c)
    out: dict[str, list[list[Call]]] = defaultdict(list)
    for (server, _agent, _turn), calls in by.items():
        out[server].append(calls)
    return out


def _flat(occ: list[list[Call]]) -> list[Call]:
    return [c for run in occ for c in run]


def _occurrences(run_lists: list[list[tuple[str, list[Call]]]], n_max: int, gap_ms: int,
                 keep: Callable[[tuple[str, ...]], bool] | None = None) -> dict[tuple[str, ...], list[list[list[Call]]]]:
    """n-grammes d'etapes (2 a `n_max`) et leurs occurrences non chevauchantes qui ont coute au moins un aller-retour du
    modele (etapes emises dans au moins deux reponses). Les allers-retours evitables de chaque n-gramme (reponses apres
    la premiere, sommees sur ses occurrences) sont ranges sous `found.rts`, calcules une seule fois."""
    found: _Found = _Found(list)
    allowed: dict[tuple[str, ...], bool] = {}
    for runs in run_lists:
        tokens = [t for t, _ in runs]
        for n in range(2, min(n_max, len(tokens)) + 1):
            for gram, positions in D.ngram_index(tokens, n).items():
                if keep is not None:
                    ok = allowed.get(gram)
                    if ok is None:
                        ok = allowed[gram] = keep(gram)
                    if not ok:
                        continue
                for p in D.non_overlapping(positions, n):
                    occ = [runs[p + j][1] for j in range(n)]
                    r = B.responses_of(_flat(occ), gap_ms)
                    if r >= 2:
                        found[gram].append(occ)
                        found.rts[gram] += r - 1
    return found


class _Found(defaultdict):
    """Occurrences par n-gramme, avec les allers-retours deja comptes (`rts`) pour ne pas refaire `responses_of`."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.rts: Counter = Counter()


def _step_code(runs: list[list[Call]], facts: dict[str, tuple[str, str, int]]) -> str:
    """Etape resumee "contenu:varie:cible:varie:statuts:min:max" (empreintes courtes, repetitions min et max)."""
    contents = sorted({facts[c.key][0] for r in runs for c in r})
    targets = sorted({facts[c.key][1] for r in runs for c in r})
    bits = 0
    for r in runs:
        for c in r:
            bits |= facts[c.key][2]
    lens = [len(r) for r in runs]
    return f"{contents[0]}:{int(len(contents) > 1)}:{targets[0]}:{int(len(targets) > 1)}:{bits}:{min(lens)}:{max(lens)}"


def _gram_entries(view: SessionView, found: dict[tuple[str, ...], list[list[list[Call]]]],
                  facts: dict[str, tuple[str, str, int]], limit: int, gap_ms: int, cfg: dict[str, Any] | None,
                  basis: str) -> tuple[list[tuple[tuple[str, ...], dict[str, Any]]], int]:
    """Entrees gardees (les plus frequentes, puis les plus couteuses en allers-retours, puis les plus courtes), avec le
    gain estime de leurs occurrences dans la session. La cle est libre (n-gramme, ou serveur + n-gramme)."""
    rows = []
    rts = getattr(found, "rts", None)
    for key, occs in found.items():
        rt = rts[key] if rts is not None and key in rts else sum(B.responses_of(_flat(o), gap_ms) - 1 for o in occs)
        rows.append(((len(occs), rt, -len(occs[0])), key, occs, rt))
    rows.sort(key=lambda r: r[0], reverse=True)
    out = []
    for _rank, key, occs, rt in rows[:limit]:
        steps = [_step_code([o[j] for o in occs], facts) for j in range(len(occs[0]))]
        est = SV.estimate_runs(view, [_flat(o) for o in occs], cfg, basis=basis)
        out.append((key, {"n": len(occs), "rt": rt, "s": steps, "sv": _pack(est)}))
    return out, max(0, len(rows) - limit)


def _shape_server(shape: str) -> str | None:
    parts = shape.split("|")
    if parts[0] in ("mcp", "mcp_read") and len(parts) > 1:
        return parts[1].split("/", 1)[0]
    if len(parts) > 2 and parts[1] == "mcp":
        return parts[2].split("/", 1)[0]
    return None


def _not_single_server(gram: tuple[str, ...]) -> bool:
    """Une suite faite des seuls outils d'UN serveur MCP releve des chaines MCP (meme contenu, mieux decoupe)."""
    servers = {_shape_server(s) for s in gram}
    return len(servers) != 1 or None in servers


def _sequences(view: SessionView, facts: dict[str, tuple[str, str, int]], st: dict[str, Any], gap_ms: int,
               cfg: dict[str, Any] | None) -> tuple[list[str], list[dict[str, Any]], int]:
    run_lists = [_runs(seg, D.call_shape) for seg in _work_segments(view)]
    found = _occurrences(run_lists, int(st["max_len"]), gap_ms, keep=_not_single_server)
    kept, dropped = _gram_entries(view, found, facts, int(st["max_sequences"]), gap_ms, cfg,
                                  "suite d'appels faite d'un bloc : reponses du modele apres la premiere de chaque occurrence")
    table: dict[str, int] = {}
    entries = []
    for gram, entry in kept:
        entries.append({"g": [table.setdefault(s, len(table)) for s in gram], **entry})
    return list(table), entries, dropped


def _chains(view: SessionView, facts: dict[str, tuple[str, str, int]], st: dict[str, Any], gap_ms: int,
            cfg: dict[str, Any] | None) -> tuple[list[dict[str, Any]], int]:
    found = _Found(list)
    for server, segs in _chain_segments(view).items():
        per_server = _occurrences([_runs(s, lambda c: str(c.mcp_tool)) for s in segs], int(st["max_len"]), gap_ms)
        for gram, occs in per_server.items():
            found[(server, *gram)] = occs
            found.rts[(server, *gram)] = per_server.rts[gram]
    kept, dropped = _gram_entries(view, found, facts, int(st["max_chains"]), gap_ms, cfg,
                                  "chaine d'outils MCP faite d'un appel : reponses du modele apres la premiere de chaque occurrence")
    return [{"srv": key[0], "g": list(key[1:]), **entry} for key, entry in kept], dropped


def _tools(view: SessionView, names: set[str]) -> dict[str, dict[str, Any]]:
    """Parametres observes (nom -> type JSON, "?" pour une valeur en empreinte) et lecture seule, par outil MCP cite."""
    out: dict[str, dict[str, Any]] = {}
    for c in view.calls:
        name = f"{c.mcp_server}/{c.mcp_tool}"
        if not (c.mcp_server and c.mcp_tool) or name not in names:
            continue
        row = out.setdefault(name, {"keys": {}, "ro": True})
        row["ro"] = row["ro"] and c.op == "mcp_read"
        for k, v in c.params.items():
            if _own_param(c, k):
                row["keys"][k] = _json_type(v)
        for k in (c.params.get("_fp") or {}):
            row["keys"].setdefault(k, "?")
    return out


def _text_tokens(chars: Any, kind: str) -> int | None:
    if not isinstance(chars, int) or isinstance(chars, bool):
        return None
    return max(0, round(chars / BYTES_PER_TOKEN) - _INVOCATION_TOKENS[kind])


def _command_label(c: Call, op_key: str) -> str:
    """Libelle d'une commande sans son texte : programmes appeles (noms seuls) et empreinte courte de `op_key`.

    # ! Pas de prefixe de la commande : il peut porter un jeton, un mot de passe ou un chemin prive, et le module ne
    #   garde que des empreintes courtes (docstring). Les programmes viennent de l'ingestion (`shell_heads`).
    """
    heads = c.params.get("shell_heads")
    if not isinstance(heads, list):
        heads = N.classify_shell(str(c.target or "")).get("heads") or []
    names = list(dict.fromkeys(str(h)[:24] for h in heads if isinstance(h, str) and h))
    shown = " + ".join(names[:3]) + (" + ..." if len(names) > 3 else "")
    return f"{_short(shown or c.op or 'commande', 50)} #{_digest(op_key)}"


# * Methode d'une estimation rendue vide par un echec interne (savings._empty, ne leve jamais).
_INTERNAL_FAILURE = "non chiffrable : erreur interne"


def _composition(view: SessionView, items: list[tuple[Call, int | None]], basis: str, failures: list[str]) -> list[Any]:
    """Gain de composition reduit a ses champs numeriques. Un echec interne (MemoryError...) est note dans `failures` :
    `session_shapes` le dit dans `error`, et ces formes ne sont pas gardees (reports/derived_cache.py)."""
    est = SV.estimate_composition(view, items, basis=basis)
    method = str(est.get("method") or "")
    if method.startswith(_INTERNAL_FAILURE):
        failures.append(method.split(" : ", 1)[1])
    return _pack(est)


def _commands(view: SessionView, st: dict[str, Any], failures: list[str]) -> tuple[list[dict[str, Any]], int]:
    """Commandes shell normalisees assez longues pour valoir un script (hors simples lectures), par `op_key`. Le libelle
    ne reprend pas la commande (programmes appeles et empreinte seulement)."""
    groups: dict[str, list[Call]] = defaultdict(list)
    for c in view.calls:
        if c.category != S.CAT_SHELL or c.op in _SHELL_READ_OPS or not c.op_key:
            continue
        if len(c.target or "") >= int(st["min_command_chars"]):
            groups[c.op_key].append(c)
    ranked = sorted(groups.items(), key=lambda kv: (len(kv[1]), len(kv[1][0].target or ""), kv[0]), reverse=True)
    out = []
    for op_key, calls in ranked[: int(st["max_commands"])]:
        bits = 0
        for c in calls:
            bits |= _STATUS_BITS.get(c.status, 4)
        sv = _composition(view, [(c, _text_tokens(len(c.target or ""), "command")) for c in calls],
                          "commande ecrite par le modele a chaque fois", failures)
        out.append({"h": _digest(op_key, 16), "op": calls[0].op, "label": _command_label(calls[0], op_key),
                    "n": len(calls), "chars": round(median(len(c.target or "") for c in calls)), "st": bits, "sv": sv})
    return out, max(0, len(ranked) - int(st["max_commands"]))


def _prompt_fp(c: Call, instructions: dict[str, dict[str, Any]]) -> tuple[str | None, int | None]:
    """Empreinte exacte de la consigne transmise (parametre en empreinte, marqueur de consigne, sinon entree entiere)
    et sa longueur quand elle est connue."""
    meta = instructions.get(c.call_id or "") or {}
    fps = c.params.get("_fp") if isinstance(c.params.get("_fp"), dict) else {}
    fp = next((str(fps[k]) for k in _PROMPT_KEYS if fps.get(k)), None) or meta.get("payload_fp") or c.input_fingerprint
    chars = meta.get("payload_chars")
    return (str(fp)[:16] if fp else None), (chars if isinstance(chars, int) and not isinstance(chars, bool) else None)


def _delegations(view: SessionView, st: dict[str, Any], failures: list[str]) -> tuple[list[dict[str, Any]], int]:
    instructions = {str(m.meta["message_id"]): m.meta for m in view.markers
                    if m.phase == S.PHASE_MESSAGE and m.meta.get("role") == "agent_instruction" and m.meta.get("message_id")}
    groups: dict[tuple[str, str | None], list[tuple[Call, int | None]]] = defaultdict(list)
    for c in view.calls:
        if c.tool_name not in _DELEGATION_TOOLS:
            continue
        fp, chars = _prompt_fp(c, instructions)
        if fp:
            agent_type = next((str(c.params[k]) for k in _AGENT_TYPE_KEYS if isinstance(c.params.get(k), str)), None)
            groups[(fp, agent_type)].append((c, chars))
    ranked = sorted(groups.items(), key=lambda kv: (len(kv[1]), kv[0][0]), reverse=True)
    out = []
    for (fp, agent_type), items in ranked[: int(st["max_delegations"])]:
        sizes = [ch for _c, ch in items if ch is not None]
        sv = _composition(view, [(c, _text_tokens(ch, "delegation")) for c, ch in items],
                          "consigne de delegation ecrite par le modele a chaque fois", failures)
        out.append({"fp": fp, "type": agent_type, "tool": items[0][0].tool_name, "n": len(items),
                    "chars": round(median(sizes)) if sizes else None, "sv": sv})
    return out, max(0, len(ranked) - int(st["max_delegations"]))


def non_interactive(view: SessionView) -> bool:
    """Session sans utilisateur au clavier (fil Codex lance par `codex exec` ou comme serveur MCP) : ses messages
    « utilisateur » sont ecrits par le programme qui la pilote."""
    return any(m.phase == S.PHASE_SESSION_START and not m.agent_id and m.meta.get("session_source") in NON_INTERACTIVE_SOURCES
               for m in view.markers)


def _paragraphs(view: SessionView, st: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Paragraphes signes des messages de l'utilisateur (fil principal) et des consignes aux sous-agents.

    Un message fait d'un objet JSON (etat structure envoye par un programme) est ecarte. Dans une session non interactive,
    le message « utilisateur » est une consigne de l'orchestrateur : son paragraphe garde son empreinte exacte (`fp`),
    seules ses reprises exactes seront reunies."""
    counts: Counter[tuple[str, str]] = Counter()
    chars: dict[tuple[str, str], int] = {}
    role: dict[tuple[str, str], str] = {}
    seen: set[str] = set()
    program = non_interactive(view)
    for m in view.markers:
        r = m.meta.get("role")
        if m.phase != S.PHASE_MESSAGE or r not in ("user", "agent_instruction") or (r == "user" and m.agent_id):
            continue
        if m.meta.get("json_object"):
            continue
        mid = str(m.meta.get("message_id") or f"{m.ns}|{m.agent_id}")
        if mid in seen:
            continue
        seen.add(mid)
        exact = program and r == "user"
        if exact:
            r = "agent_instruction"
        sizes = m.meta.get("paragraph_chars") or []
        fps = m.meta.get("paragraphs") or []
        for i, sig in enumerate(m.meta.get("paragraph_sigs") or []):
            size = sizes[i] if i < len(sizes) and isinstance(sizes[i], int) else 0
            if isinstance(sig, str) and len(sig) == _SIG_HEX and size >= int(st["guidance_min_chars"]):
                fp = fps[i] if exact and i < len(fps) and isinstance(fps[i], str) else ""
                if exact and not fp:
                    continue    # ? empreinte exacte absente : une quasi-copie d'un modele ne se distingue pas d'une reprise
                key = (sig, fp)
                counts[key] += 1
                chars[key] = size
                role.setdefault(key, str(r))
    ranked = sorted(counts, key=lambda k: (counts[k] * chars[k], chars[k], k), reverse=True)
    kept = ranked[: int(st["max_paragraphs"])]
    return ([{"sig": k[0], "chars": chars[k], "role": role[k], "n": counts[k], **({"fp": k[1]} if k[1] else {})} for k in kept],
            max(0, len(ranked) - len(kept)))


def _pack(est: dict[str, Any] | None) -> list[Any]:
    """Estimation reduite a ses champs numeriques (ordre de `savings.NUMERIC_FIELDS`)."""
    est = est if isinstance(est, dict) else {}
    out: list[Any] = []
    for k in SV.NUMERIC_FIELDS:
        v = est.get(k)
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        out.append((round(v, 4) if k.startswith("cost") else round(v)) if ok else None)
    return out


def _unpack(vals: Any) -> dict[str, Any] | None:
    if not isinstance(vals, list) or len(vals) != len(SV.NUMERIC_FIELDS):
        return None
    return {"kind": SV.KIND, "unit": SV.UNIT, **dict(zip(SV.NUMERIC_FIELDS, vals))}


def session_shapes(view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Donnees compactes d'une session pour la recherche de motifs entre sessions (contrat A1). Ne leve jamais : une
    partie qui echoue reste vide et `error` le dit (gain de composition non chiffre par un echec interne compris)."""
    st = settings(cfg)
    gap = _gap_ms(cfg)
    out: dict[str, Any] = {
        "version": SHAPES_VERSION, "client": view.client, "session_id": view.session_id, "project": view.project_dir,
        "model": view.model, "first_ns": view.first_ns, "last_ns": view.last_ns, "first_time": view.first_time,
        "last_time": view.last_time, "calls": len(view.calls), "shapes": [], "tools": {}, "sequences": [], "chains": [],
        "commands": [], "paragraphs": [], "delegations": [], "dropped": {}, "error": None}
    failures: list[str] = []
    try:
        facts = {c.key: _fact(c) for c in view.calls}
        out["shapes"], out["sequences"], out["dropped"]["sequences"] = _sequences(view, facts, st, gap, cfg)
        out["chains"], out["dropped"]["chains"] = _chains(view, facts, st, gap, cfg)
        names = {f"{e['srv']}/{t}" for e in out["chains"] for t in e["g"]}
        names |= {label for label, family in map(_shape_label, out["shapes"]) if family == "mcp"}
        out["tools"] = _tools(view, names)
        out["commands"], out["dropped"]["commands"] = _commands(view, st, failures)
        out["delegations"], out["dropped"]["delegations"] = _delegations(view, st, failures)
        out["paragraphs"], out["dropped"]["paragraphs"] = _paragraphs(view, st)
    except Exception as exc:  # ! une session illisible ne doit pas bloquer la recherche sur les autres
        out["error"] = f"erreur interne ({type(exc).__name__})"
    if failures and not out["error"]:
        out["error"] = failures[0]
    return out


def stable_shapes(_name: str, shapes: Any) -> bool:
    """Formes a garder sous `<home>/index/derived` : sans echec interne. Un echec (MemoryError d'une grosse session,
    peut-etre passager) restait sinon fige : formes vides et session comptee en erreur jusqu'au prochain changement
    de la session, du code ou de la configuration. Il est recalcule a l'appel suivant, comme avant le cache."""
    return not (isinstance(shapes, dict) and shapes.get("error"))


# ---------------------------------------------------------------------------------------------- recherche entre sessions
class _Acc:
    """Un motif en cours d'agregation : sessions, occurrences, etapes fusionnees, estimations par session."""

    def __init__(self, kind: str, raw: str, tokens: tuple[str, ...] = (), server: str | None = None) -> None:
        self.kind, self.raw, self.tokens, self.server = kind, raw, tokens, server
        self.sessions: dict[tuple[str, str], dict[str, Any]] = {}
        self.occurrences = 0
        self.round_trips = 0
        self.steps: list[dict[str, Any]] | None = None
        self.estimates: list[dict[str, Any]] = []
        self.chars: list[int] = []
        self.bits = 0
        self.extra: dict[str, Any] = {}

    def add(self, meta: dict[str, Any], entry: dict[str, Any]) -> None:
        self.sessions[meta["sid"]] = meta
        self.occurrences += as_count(entry.get("n"))
        self.round_trips += as_count(entry.get("rt"))
        self.bits |= as_count(entry.get("st"))
        if isinstance(entry.get("chars"), int) and not isinstance(entry.get("chars"), bool):
            self.chars.append(entry["chars"])
        est = _unpack(entry.get("sv"))
        if est is not None:
            self.estimates.append(est)
        if isinstance(entry.get("s"), list):
            self._merge_steps(entry["s"])

    def _merge_steps(self, codes: list[str]) -> None:
        parsed = []
        for code in codes:
            parts = str(code).split(":")
            nums = [_int_text(x) for x in parts[4:]]
            if len(parts) != 7 or None in nums:
                return          # * etapes illisibles (forme abimee) : le motif garde celles des autres sessions
            c, cv, t, tv = parts[:4]
            parsed.append({"c": {c}, "cv": cv == "1", "t": {t}, "tv": tv == "1", "st": nums[0], "lo": nums[1], "hi": nums[2]})
        if self.steps is None:
            self.steps = parsed
            return
        for acc, p in zip(self.steps, parsed):
            acc["c"] |= p["c"]
            acc["t"] |= p["t"]
            acc["cv"] = acc["cv"] or p["cv"]
            acc["tv"] = acc["tv"] or p["tv"]
            acc["st"] |= p["st"]
            acc["lo"], acc["hi"] = min(acc["lo"], p["lo"]), max(acc["hi"], p["hi"])


def _int_text(text: str) -> int | None:
    """Entier ecrit en texte (champ d'une etape codee), None s'il est illisible."""
    try:
        return int(text)
    except ValueError:
        return None


def _project_key(project: Any, case_insensitive: bool) -> str:
    if not project:
        return "(inconnu)"
    p = str(project).replace("\\", "/").rstrip("/") or "/"
    return p.lower() if case_insensitive else p


def _session_meta(sh: dict[str, Any], case_insensitive: bool) -> dict[str, Any]:
    return {"sid": (str(sh.get("client")), str(sh.get("session_id"))), "session_id": sh.get("session_id"),
            "client": sh.get("client"), "project": sh.get("project"),
            "project_key": _project_key(sh.get("project"), case_insensitive),
            "first_time": sh.get("first_time"), "last_time": sh.get("last_time")}


def _sig_values(sig: str) -> tuple[str, ...]:
    return tuple(sig[i:i + 4] for i in range(0, _SIG_HEX, 4))


def _cluster(sigs: list[str], threshold: float) -> list[int]:
    """Groupes de signatures MinHash similaires (part des valeurs egales >= seuil) : paires candidates par bandes de 2
    valeurs, verifiees sur la signature entiere, reunies par union (lien simple)."""
    values = [_sig_values(s) for s in sigs]
    parent = list(range(len(sigs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    width = _SIG_HEX // _SIG_BANDS
    buckets: dict[tuple[int, str], list[int]] = defaultdict(list)
    for i, s in enumerate(sigs):
        for b in range(_SIG_BANDS):
            bucket = buckets[(b, s[b * width:(b + 1) * width])]
            for j in bucket:
                ri, rj = find(i), find(j)
                if ri != rj and sum(x == y for x, y in zip(values[i], values[j])) >= threshold * len(values[i]):
                    parent[ri] = rj
            if len(bucket) < _BUCKET_COMPARE:
                bucket.append(i)
    return [find(i) for i in range(len(sigs))]


def _entries(value: Any, skipped: Counter) -> list[dict[str, Any]]:
    """Entrees d'une partie d'une forme (liste d'objets) ; ce qui n'est pas un objet est ignore et compte."""
    items = value if isinstance(value, list) else ([] if value in (None, "", {}) else [value])
    good = [e for e in items if isinstance(e, dict)]
    skipped["entries"] += len(items) - len(good)
    return good


def _ints(value: Any) -> list[int]:
    return [i for i in value if isinstance(i, int) and not isinstance(i, bool)] if isinstance(value, list) else []


def _collect(shapes_iter: Iterable[dict[str, Any]], st: dict[str, Any], case_insensitive: bool, skipped: Counter
             ) -> tuple[dict[tuple[Any, ...], _Acc], dict[str, dict[str, Any]], int]:
    """Agregation des formes. # ! Formes relues depuis le magasin de la console : une entree mal formee (pas un objet,
    champ d'un autre type) est ignoree et comptee dans `skipped`, jamais une exception pour toutes les sessions."""
    accs: dict[tuple[Any, ...], _Acc] = {}
    tools: dict[str, dict[str, Any]] = {}
    paragraphs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()

    def acc(key: tuple[Any, ...], kind: str, raw: str, **kw: Any) -> _Acc:
        a = accs.get(key)
        if a is None:
            a = accs[key] = _Acc(kind, raw, **kw)
        return a

    for sh in shapes_iter:
        if not isinstance(sh, dict) or sh.get("version") != SHAPES_VERSION:
            skipped["shapes"] += 1
            continue
        meta = _session_meta(sh, case_insensitive)
        if meta["sid"] in seen:
            continue        # * meme session donnee deux fois : comptee une fois
        seen.add(meta["sid"])
        table = [str(x) for x in sh["shapes"]] if isinstance(sh.get("shapes"), list) else []
        for e in _entries(sh.get("sequences"), skipped):
            gram = tuple(table[i] for i in _ints(e.get("g")) if 0 <= i < len(table))
            if len(gram) >= 2:
                acc(("call_sequence", gram), "call_sequence", "\x1f".join(gram), tokens=gram).add(meta, e)
        for e in _entries(sh.get("chains"), skipped):
            gram = tuple(str(t) for t in e["g"]) if isinstance(e.get("g"), list) else ()
            srv = e.get("srv")
            if len(gram) >= 2 and isinstance(srv, str) and srv:
                acc(("mcp_chain", srv, gram), "mcp_chain", "\x1f".join((srv, *gram)), tokens=gram, server=srv).add(meta, e)
        for e in _entries(sh.get("commands"), skipped):
            a = acc(("command", str(e.get("h"))), "command", str(e.get("h")))
            a.add(meta, e)
            a.extra.setdefault("op", e.get("op"))
            a.extra.setdefault("label", e.get("label"))
        for e in _entries(sh.get("delegations"), skipped):
            fp, typ = str(e.get("fp")), e.get("type")
            a = acc(("delegation", fp, str(typ)), "delegation", f"{fp}|{typ}")
            a.add(meta, e)
            a.extra.setdefault("type", typ)
            a.extra.setdefault("tool", e.get("tool"))
        for e in _entries(sh.get("paragraphs"), skipped):
            if isinstance(e.get("sig"), str) and len(e["sig"]) == _SIG_HEX:
                paragraphs.append((meta, e))
        for name, row in (sh["tools"].items() if isinstance(sh.get("tools"), dict) else ()):
            if not isinstance(row, dict):
                skipped["entries"] += 1
                continue
            t = tools.setdefault(str(name), {"keys": {}, "ro": True, "sessions": 0, "seen": Counter()})
            t["ro"] = t["ro"] and bool(row.get("ro"))
            t["sessions"] += 1
            for k, typ in (row["keys"].items() if isinstance(row.get("keys"), dict) else ()):
                t["seen"][k] += 1
                if t["keys"].get(k) in (None, "?"):
                    t["keys"][k] = typ
    # * Paragraphes d'un orchestrateur (empreinte exacte `fp`) : reunis par reprise exacte seulement ; les autres par
    #   similarite.
    similar = [(m, e) for m, e in paragraphs if not isinstance(e.get("fp"), str)]
    exact = [((m, e), "fp:" + e["fp"]) for m, e in paragraphs if isinstance(e.get("fp"), str)]
    roots = _cluster([e["sig"] for _m, e in similar], float(st["similarity"]))
    for (meta, e), root in [*zip(similar, roots), *exact]:
        a = acc(("guidance", root), "guidance", "")
        a.add(meta, e)
        role = e.get("role")
        a.extra.setdefault("roles", set()).add(role if role is None or isinstance(role, str) else str(role))
        # * Cle distincte pour une reprise exacte : le meme paragraphe peut aussi former un groupe par similarite.
        raw = e["sig"] if isinstance(root, int) else e["sig"] + "|exact"
        a.raw = min(a.raw or raw, raw)
    return accs, tools, len(seen)


# ---------------------------------------------------------------------------------------------- motifs publics
def _shape_label(shape: str) -> tuple[str, str]:
    """(libelle lisible, famille : mcp | shell | local | other) d'une forme d'appel (`call_shape`)."""
    parts = shape.split("|")
    head = parts[0]
    if head in ("mcp", "mcp_read") and len(parts) > 1:
        return parts[1], "mcp"
    if len(parts) > 2 and parts[1] == "shell":
        heads, _, kind = parts[2].removeprefix("cmd:").rpartition(":")
        return f"shell {heads.replace('/', ' ') or '?'}" + (f" ({kind})" if kind and kind != "None" else ""), "shell"
    if len(parts) > 2 and parts[1] == "mcp":
        return parts[2], "mcp"
    if head in _LOCAL_OPS and len(parts) > 1:
        target = parts[1]
        ext = target.removeprefix("path") if target.startswith("path") else None
        what = {"dir": "dossier", "noext": "sans extension"}.get(ext or "", f"*{ext}" if ext else _short(target, 30))
        return f"{head} {what}".strip(), "local"
    return head, "other"


def _step_kind(step: dict[str, Any], content_keys: list[str], shell_text: bool) -> tuple[str, str]:
    varies = step["cv"] or len(step["c"]) > 1
    if varies and shell_text:
        return "judgment", "commande non reconnue ou script en ligne dont le texte change : contenu compose"
    if varies:
        what = f" ({', '.join(content_keys[:4])})" if content_keys else ""
        return "judgment", f"contenu compose par le modele a chaque occurrence{what}"
    if step["st"] & 3 == 3:
        return "judgment", "statut variable selon l'occurrence, succes ou echec (branchement)"
    target = step["tv"] or len(step["t"]) > 1
    return "mechanical", "structure et contenu stables, " + ("cible variable (parametre d'entree)" if target else "cible fixe")


def _statuses(bits: int) -> list[str]:
    return [name for bit, name in _STATUS_NAMES if bits & bit]


def _steps(a: _Acc, tools: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for pos, (token, step) in enumerate(zip(a.tokens, a.steps or []), 1):
        if a.kind == "mcp_chain":
            label, family, tool = f"{a.server}/{token}", "mcp", f"{a.server}/{token}"
        else:
            label, family = _shape_label(token)
            tool = label if family == "mcp" else None
        keys = (tools.get(tool) or {}).get("keys") or {} if tool else {}
        kind, reason = _step_kind(step, sorted(k for k in keys if not _substituted(k)), family == "shell")
        out.append({"position": pos, "label": label, "family": family, "tool": tool, "kind": kind, "reason": reason,
                    "variable_target": step["tv"] or len(step["t"]) > 1, "repeat": [step["lo"], step["hi"]],
                    "statuses": _statuses(step["st"]), "params": dict(sorted(keys.items()))})
    return out


def _single_step(a: _Acc, label: str, reason: str) -> list[dict[str, Any]]:
    return [{"position": 1, "label": label, "family": a.kind, "tool": None, "kind": "mechanical", "reason": reason,
             "variable_target": False, "repeat": [1, 1], "statuses": _statuses(a.bits), "params": {}}]


def _slug(text: str, limit: int = 64, sep: str = "-") -> str:
    s = re.sub(r"[^a-z0-9]+", sep, str(text).lower()).strip(sep)
    return (s[:limit].rstrip(sep) or "motif")


def _files_for(clients: list[str]) -> str:
    files = sorted({instructions_file(c) for c in clients}) or ["AGENTS.md"]
    return " / ".join(files)


def _describe(a: _Acc, steps: list[dict[str, Any]], st: dict[str, Any], clients: list[str]) -> dict[str, Any]:
    """Libelle, artefact suggere, nom et justification d'un motif."""
    n_s, n_o, rt = len(a.sessions), a.occurrences, a.round_trips
    chars = round(median(a.chars)) if a.chars else None
    judgment = [s for s in steps if s["kind"] == "judgment"]
    if a.kind == "mcp_chain":
        tools = list(a.tokens)
        keys = sorted({k for s in judgment for k in s["params"] if not _substituted(k)})
        why = (f"Sur le serveur {a.server}, {' puis '.join(tools)} s'enchainent dans {n_s} sessions ({n_o} fois, {rt} "
               f"aller(s)-retour(s) du modele) : un outil composite (ou un parametre de {tools[-1]} qui fait l'etape "
               f"{tools[0]}) rendrait le resultat en un appel.")
        if judgment:
            why += (f" Les entrees composees par le modele ({', '.join(keys) or 'etapes de jugement'}) deviennent ses "
                    "parametres ; a verifier : le modele lit peut-etre un resultat intermediaire pour choisir la suite.")
        return {"label": f"{a.server} : " + " -> ".join(tools), "artifact": "mcp_tool",
                "artifact_name": _slug("_".join(tools), sep="_"), "rationale_fr": why}
    if a.kind == "call_sequence":
        label = " -> ".join(s["label"] for s in steps)
        local = all(s["family"] in ("local", "shell") for s in steps)
        if not judgment and local:
            why = (f"La suite {label} revient dans {n_s} sessions ({n_o} occurrences) et coute {rt} aller(s)-retour(s) du "
                   "modele entre ses etapes, toutes mecaniques : un script qui l'enchaine prend les cibles variables en "
                   "arguments et rend le resultat final en un appel.")
            return {"label": label, "artifact": "script", "artifact_name": _slug("suite " + label, 48), "rationale_fr": why}
        why = (f"La suite {label} revient dans {n_s} sessions ({n_o} occurrences) au prix de {rt} aller(s)-retour(s) du "
               "modele. ")
        why += (f"{len(judgment)} etape(s) demandent un jugement ({', '.join(s['label'] for s in judgment[:3])}) : une skill "
                "decrit l'enchainement, laisse ces choix au modele et fait partir les etapes mecaniques d'un bloc."
                if judgment else "Les etapes passent par des outils distants (MCP, web) : une skill decrit l'enchainement "
                "et les fait partir d'un bloc.")
        return {"label": label, "artifact": "skill", "artifact_name": _slug("suite " + label, 48), "rationale_fr": why}
    if a.kind == "command":
        label = f"commande {a.extra.get('op')} : {a.extra.get('label')}"
        why = (f"La meme commande normalisee ({chars} caracteres, {a.extra.get('op')}) est recomposee dans {n_s} sessions "
               f"({n_o} fois) : un script versionne (ou un alias) evite de la reecrire et de la mal recopier ; le modele n'a "
               "plus qu'a l'appeler.")
        if a.bits & 2:
            why += " Elle echoue parfois : le script peut verifier ses preconditions et rendre une erreur claire."
        return {"label": label, "artifact": "script", "artifact_name": _slug("script " + str(a.extra.get("op")) + " "
                                                                            + a.raw[:6], 48), "rationale_fr": why}
    if a.kind == "delegation":
        who = a.extra.get("type") or "un sous-agent"
        why = (f"La meme consigne de delegation (empreinte identique, ~{chars or '?'} caracteres) est envoyee a {who} dans "
               f"{n_s} sessions ({n_o} fois) : une skill ou une definition de sous-agent la porte une fois ; l'orchestrateur "
               "n'a plus qu'a nommer la tache.")
        return {"label": f"delegation a {who} (consigne identique, ~{chars or '?'} caracteres)", "artifact": "skill",
                "artifact_name": _slug(f"delegation {who} {a.raw[:6]}", 48), "rationale_fr": why}
    roles = sorted(str(r) for r in a.extra.get("roles") or ())
    who = "l'utilisateur" if roles == ["user"] else ("l'orchestrateur" if roles == ["agent_instruction"] else
                                                     "l'utilisateur et l'orchestrateur")
    head = (f"Un texte proche (similarite >= {st['similarity']}) est redonne par {who} dans {n_s} sessions ({n_o} fois, "
            f"~{chars or '?'} caracteres)")
    tail = " Texte non conserve : retrouver le message dans une session citee."
    if chars and chars >= int(st["long_text_chars"]):
        # * Un texte long redonne tel quel est plutot un document de reference colle qu'une consigne : charge a la
        #   demande (skill), il ne pese pas sur les sessions qui n'en ont pas besoin, contrairement a une regle.
        why = (f"{head} : un texte aussi long est plutot un document de reference ; une skill (fichier lu a la demande) "
               f"evite de le recoller sans peser sur les autres sessions, ce que ferait une regle de {_files_for(clients)}.")
        return {"label": f"texte long redonne par {who} (~{chars} caracteres)", "artifact": "skill",
                "artifact_name": _slug(f"reference {a.raw[:6]}", 48), "rationale_fr": why + tail}
    why = (f"{head} : l'inscrire une fois dans {_files_for(clients)} (ou une skill chargee pour ce type de tache) evite de "
           "la reecrire.")
    return {"label": f"consigne redonnee par {who} (~{chars or '?'} caracteres)", "artifact": "rule",
            "artifact_name": _slug(f"consigne {a.raw[:6]}", 48), "rationale_fr": why + tail}


def _guidance_estimate(a: _Acc) -> dict[str, Any]:
    """Une regle ecrite est relue a chaque session : seules les reprises DANS une session disparaissent."""
    repeats = max(0, a.occurrences - len(a.sessions))
    tokens = round(median(a.chars) / BYTES_PER_TOKEN * repeats) if a.chars else None
    return {"kind": SV.KIND, "unit": SV.UNIT, "estimates": len(a.sessions),
            "uncached_low": 0, "uncached_high": tokens, "cached_low": 0, "cached_high": 0, "total_low": 0,
            "total_high": tokens, "time_ms_low": None, "time_ms_high": None, "cost_usd_low": None, "cost_usd_high": None,
            "known_for": len(a.sessions) if tokens is not None else 0,
            "method": (f"estimation : haut = texte redonne {repeats} fois de plus dans une meme session (longueur mediane / "
                       f"{BYTES_PER_TOKEN}, entree du modele) ; bas = 0 ; la premiere occurrence de chaque session reste due "
                       "(la regle ecrite est relue a chaque session) ; temps de saisie et cout non chiffres")}


def _per_occurrence(total: dict[str, Any], occurrences: int) -> dict[str, Any]:
    out = {"kind": SV.KIND, "unit": SV.UNIT}
    for k in SV.NUMERIC_FIELDS:
        v = total.get(k)
        out[k] = None if v is None or not occurrences else (round(v / occurrences, 6) if k.startswith("cost")
                                                             else round(v / occurrences))
    out["method"] = f"moyenne par occurrence : total / {occurrences} occurrence(s)"
    return out


def _mid(est: dict[str, Any], prefix: str) -> float:
    lo, hi = est.get(f"{prefix}_low"), est.get(f"{prefix}_high")
    vals = [v for v in (lo, hi) if isinstance(v, (int, float))]
    return sum(vals) / len(vals) if vals else 0.0


def _rank_key(p: dict[str, Any]) -> tuple[float, float, int, int, str]:
    est = p["savings_total"]
    return (_mid(est, "uncached"), _mid(est, "time_ms"), p["sessions"], p["occurrences"], p["key"])


def _cycle(tokens: tuple[str, ...]) -> tuple[str, ...]:
    """Forme canonique d'un cycle : la plus petite rotation (A -> B -> C, B -> C -> A et C -> A -> B se confondent)."""
    return min(tokens[i:] + tokens[:i] for i in range(len(tokens))) if tokens else tokens


def _period_base(tokens: tuple[str, ...]) -> tuple[str, ...] | None:
    """Motif de base d'une suite periodique (A -> B -> A -> B, A -> B -> C -> A : base A -> B, A -> B -> C), sinon None."""
    n = len(tokens)
    for p in range(2, n):
        if all(tokens[i] == tokens[i - p] for i in range(p, n)):
            return tokens[:p]
    return None


def _prune(accs: list[_Acc], ratio: float) -> list[_Acc]:
    """Suites et chaines : retire
    - une sous-suite contenue dans une suite plus longue presente dans presque autant de sessions ET d'occurrences
      (`ratio`) : elle n'apporte rien de plus ;
    - une suite periodique (A -> B -> A -> B, ou A -> B -> C -> A) dont le cycle de base est garde : ses occurrences
      comptent deja la repetition ;
    - les rotations d'un meme cycle (A -> B et B -> A) sauf la plus frequente."""
    grams = [a for a in accs if a.kind in ("call_sequence", "mcp_chain")]
    # * Index par (type, serveur, jetons) : chaque suite ne teste que ses propres sous-suites (au plus `max_len` au
    #   carre), pas toutes les autres suites.
    index = {(a.kind, a.server, a.tokens): a for a in grams}
    dropped: set[int] = set()
    for b in grams:
        n = len(b.tokens)
        for size in range(2, n):
            for i in range(n - size + 1):
                a = index.get((b.kind, b.server, b.tokens[i:i + size]))
                if (a is not None and len(b.sessions) >= ratio * len(a.sessions)
                        and b.occurrences >= ratio * a.occurrences):
                    dropped.add(id(a))
    cycles = {(a.kind, a.server, _cycle(a.tokens)) for a in grams if id(a) not in dropped}
    for b in grams:
        base = _period_base(b.tokens)
        if base is not None and (b.kind, b.server, _cycle(base)) in cycles:
            dropped.add(id(b))
    best: dict[tuple[Any, ...], _Acc] = {}
    for a in sorted(grams, key=lambda x: (len(x.sessions), x.occurrences, x.raw), reverse=True):
        if id(a) in dropped:
            continue
        cycle = (a.kind, a.server, _cycle(a.tokens))
        if cycle in best:
            dropped.add(id(a))
        else:
            best[cycle] = a
    return [a for a in accs if id(a) not in dropped]


def _tool_facts(row: dict[str, Any] | None) -> dict[str, Any]:
    """Lecture seule (toutes les sessions) et parametres vus dans chaque session ou l'outil apparait."""
    row = row or {}
    sessions = int(row.get("sessions") or 0)
    return {"read_only": bool(row.get("ro")) and sessions > 0,
            "required": sorted(k for k, n in (row.get("seen") or {}).items() if sessions and n >= sessions)}


def _public(a: _Acc, tools: dict[str, dict[str, Any]], st: dict[str, Any]) -> dict[str, Any] | None:
    sessions = sorted(a.sessions.values(), key=lambda m: str(m.get("last_time") or ""), reverse=True)
    clients = sorted({str(m["client"]) for m in sessions})
    if a.kind in ("call_sequence", "mcp_chain"):
        steps = _steps(a, tools)
        if not steps or all(s["kind"] == "judgment" for s in steps):
            return None        # * aucune etape mecanique : rien a outiller
    else:
        steps = []
    info = _describe(a, steps, st, clients)
    if not steps:
        reason = {"command": "meme commande normalisee a chaque fois", "delegation": "meme consigne (empreinte identique)",
                  "guidance": "consigne proche d'une fois a l'autre (texte non conserve)"}[a.kind]
        steps = _single_step(a, info["label"], reason)
    total = (_guidance_estimate(a) if a.kind == "guidance" else
             SV.sum_estimates(a.estimates, f"occurrences de {len(a.sessions)} session(s), sessions disjointes"))
    times = [m["first_time"] for m in sessions if m.get("first_time")] + [m["last_time"] for m in sessions if m.get("last_time")]
    return {
        "key": f"{a.kind}:{_digest(a.raw, 12)}", "kind": a.kind, "label": info["label"], "server": a.server,
        "steps": steps, "mechanical_steps": sum(1 for s in steps if s["kind"] == "mechanical"),
        "judgment_steps": sum(1 for s in steps if s["kind"] == "judgment"),
        "occurrences": a.occurrences, "sessions": len(sessions),
        "projects": len({m["project_key"] for m in sessions}),
        "project_dirs": sorted({str(m["project"] or "(inconnu)") for m in sessions}), "clients": clients,
        "first_seen": min(times) if times else None, "last_seen": max(times) if times else None,
        "round_trips": a.round_trips if a.kind in ("call_sequence", "mcp_chain") else None,
        "chars": round(median(a.chars)) if a.chars else None,
        "savings_per_occurrence": _per_occurrence(total, a.occurrences), "savings_total": total,
        "artifact": info["artifact"], "artifact_name": info["artifact_name"], "rationale_fr": info["rationale_fr"],
        "examples": [{"session_id": m["session_id"], "client": m["client"], "project": m["project"],
                      "last_time": m["last_time"]} for m in sessions[:5]],
        "tools": {s["tool"]: _tool_facts(tools.get(s["tool"])) for s in steps if s.get("tool")},
    }


def mine_patterns(shapes_iter: Iterable[dict[str, Any]], min_sessions: int = 3,
                  cfg: dict[str, Any] | None = None, stats: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Motifs presents dans au moins `min_sessions` sessions distinctes, classes par gain estime (contrat A1). Chaque
    motif : key, kind, label, steps (mecanique | jugement), occurrences, sessions, projects, first_seen, last_seen,
    savings_per_occurrence et savings_total (estimations), artifact (skill | mcp_tool | script | rule), artifact_name,
    rationale_fr, examples. Ne leve pas sur une entree mal formee : elle est ignoree, et comptee dans `stats`
    (`skipped_shapes`, `skipped_entries`) quand l'appelant en fournit un."""
    st = settings(cfg)
    floor = max(1, int(min_sessions))
    skipped: Counter = Counter()
    accs, tools, _n = _collect(shapes_iter, st, bool((cfg or {}).get("case_insensitive_paths", False)), skipped)
    if stats is not None:
        stats.update({"skipped_shapes": skipped["shapes"], "skipped_entries": skipped["entries"]})
    kept = _prune([a for a in accs.values() if len(a.sessions) >= floor], float(st["dominance"]))
    patterns = [p for p in (_public(a, tools, st) for a in kept) if p is not None]
    patterns.sort(key=_rank_key, reverse=True)
    for rank, p in enumerate(patterns, 1):
        p["rank"] = rank
    kept_patterns = patterns[: int(st["max_patterns"])]
    # * Deux motifs differents au meme libelle (deux consignes de meme longueur...) : debut de leur cle ajoute, celui
    #   qu'accepte `--draft`.
    same = Counter(p["label"] for p in kept_patterns)
    for p in kept_patterns:
        if same[p["label"]] > 1:
            p["label"] = f"{p['label']} [{p['key'].split(':', 1)[-1][:6]}]"
    return kept_patterns


# ---------------------------------------------------------------------------------------------- rapport multi-sessions
def collect_shapes(store: Any, cfg: dict[str, Any], *, client: str | None = None, project: str | None = None,
                   since_ns: int | None = None, cache: bool = True) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Formes de chaque session du magasin dans la fenetre (dernier evenement apres `since_ns`), filtrees.

    # * Formes gardees par session sous `<home>/index/derived` (reports/derived_cache.py) : une session inchangee
    #   n'est pas rechargee ; la fenetre et `--project` se jugent avant tout chargement quand c'est sur."""
    from agentwatch.reports import derived_cache as DC
    skipped = {"client_filter": 0, "empty": 0, "out_of_window": 0, "project_filter": 0}

    def build(view: SessionView, _parts: tuple[str, ...], _client: str, _skey: str) -> dict[str, Any]:
        return {"shapes": session_shapes(view, cfg)}

    rows = [values["shapes"] for _c, _k, _base, values in
            DC.collect(store, cfg, ("shapes",), build, client=client, project=project, since_ns=since_ns,
                       skipped=skipped, keep=stable_shapes, cache=cache)]
    return rows, skipped


def build_proposals(store: Any, cfg: dict[str, Any], *, days: int = 0, client: str | None = None,
                    project: str | None = None, min_sessions: int | None = None, now_ns: int | None = None) -> dict[str, Any]:
    """Motifs repetitifs de toutes les sessions de la fenetre (`days <= 0` : toutes), prets pour `agentwatch proposals`."""
    st = settings(cfg)
    floor = int(min_sessions if min_sessions is not None else st["min_sessions"])
    now_ns = now_ns if now_ns is not None else time.time_ns()
    since_ns = now_ns - int(days) * 86_400 * 1_000_000_000 if days > 0 else None
    t0 = time.perf_counter()
    shapes, skipped = collect_shapes(store, cfg, client=client, project=project, since_ns=since_ns)
    mined: dict[str, Any] = {}
    patterns = mine_patterns(shapes, floor, cfg, stats=mined)
    return {"proposals_version": PROPOSALS_VERSION, "agentwatch_version": __version__,
            "entries_skipped": mined.get("skipped_entries", 0),
            "window": {"days": days, "since": S.now_iso(since_ns / 1e9) if since_ns is not None else None,
                       "until": S.now_iso(now_ns / 1e9), "client": client, "project": project, "min_sessions": floor},
            "sessions_analysed": len(shapes), "sessions_skipped": skipped,
            "sessions_by_client": dict(Counter(str(s.get("client")) for s in shapes)),
            "sessions_with_errors": sum(1 for s in shapes if s.get("error")),
            "ranking_criteria": RANKING_CRITERIA, "patterns": patterns, "top": int(st["top"]),
            "duration_ms": round((time.perf_counter() - t0) * 1000)}


def select_pattern(patterns: list[dict[str, Any]], ref: str | int) -> dict[str, Any] | None:
    """Motif designe par son rang (1 = premier) ou par sa cle (ou un debut de cle sans ambiguite)."""
    text = str(ref).strip()
    if text.isdigit():
        n = int(text)
        return patterns[n - 1] if 1 <= n <= len(patterns) else None
    exact = [p for p in patterns if p["key"] == text]
    if exact:
        return exact[0]
    prefix = [p for p in patterns if p["key"].startswith(text) or p["key"].split(":", 1)[-1].startswith(text)]
    return prefix[0] if len(prefix) == 1 else None


# ---------------------------------------------------------------------------------------------- rendu
_KIND_FR = {"call_sequence": "suite d'appels", "mcp_chain": "chaine MCP", "command": "commande", "guidance": "consigne",
            "delegation": "delegation"}
_ARTIFACT_FR = {"skill": "skill", "mcp_tool": "outil MCP", "script": "script", "rule": "regle (CLAUDE.md / AGENTS.md)"}


def _cell(text: Any, limit: int = 80) -> str:
    s = str(text).replace("|", "\\|").replace("\n", " ")
    return s if len(s) <= limit else s[:limit] + "..."


def pattern_lines(patterns: list[dict[str, Any]], top: int, *, draft_hint: bool = True) -> list[str]:
    """Tableau des motifs puis le detail des `top` premiers (Markdown)."""
    if not patterns:
        return ["Aucun motif ne revient dans assez de sessions : rien a outiller pour l'instant.", ""]
    out = ["| # | Motif | Type | Etapes (mecaniques / jugement) | Sessions | Projets | Occurrences | "
           "Gain estime total (tokens, estimation) | Artefact suggere | Vu du / au |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for p in patterns:
        out.append(f"| {p['rank']} | {_cell(p['label'])} | {_KIND_FR.get(p['kind'], p['kind'])} | "
                   f"{p['mechanical_steps']} / {p['judgment_steps']} | {p['sessions']} | {p['projects']} | {p['occurrences']} | "
                   f"{SV.token_range(p['savings_total']) or '-'} | {_ARTIFACT_FR.get(p['artifact'], p['artifact'])} | "
                   f"{(p['first_seen'] or '?')[:10]} / {(p['last_seen'] or '?')[:10]} |")
    out.append("")
    for p in patterns[:top]:
        out += [f"### {p['rank']}. {p['label']}", "",
                f"- {_ARTIFACT_FR.get(p['artifact'], p['artifact'])} suggere (`{p['artifact_name']}`) : {p['rationale_fr']}",
                f"- {p['sessions']} session(s), {p['projects']} projet(s) ({', '.join(f'`{d}`' for d in p['project_dirs'][:4])}), "
                f"{p['occurrences']} occurrence(s), client(s) : {', '.join(p['clients'])}"]
        for s in p["steps"]:
            rep = s["repeat"]
            times = "" if rep == [1, 1] else (f" (x{rep[0]})" if rep[0] == rep[1] else f" (x{rep[0]} a x{rep[1]})")
            kind = "mecanique" if s["kind"] == "mechanical" else "jugement"
            out.append(f"  {s['position']}. `{s['label']}`{times} - {kind} : {s['reason']}")
        out.append(f"- Total : {SV.range_text(p['savings_total'])}")
        out.append(f"- Par occurrence : {SV.range_text(p['savings_per_occurrence'])}")
        out.append("- Sessions recentes : " + ", ".join(
            f"`{str(e['session_id'])[:12]}` ({(e['last_time'] or '?')[:10]}, {e['client']})" for e in p["examples"]))
        if draft_hint:
            out.append(f"- Brouillons (SKILL.md, contrat d'outil MCP, extrait CLAUDE.md / AGENTS.md) : "
                       f"`agentwatch proposals --draft {p['key']}`")
        out.append("")
    return out


def render_proposals_markdown(report: dict[str, Any]) -> str:
    w = report["window"]
    window_txt = f"{w['days']} dernier(s) jour(s), depuis {w['since']}" if w.get("since") else "toutes les sessions enregistrees"
    by_client = ", ".join(f"{c} {n}" for c, n in sorted(report["sessions_by_client"].items())) or "aucune"
    lines = ["# AgentWatch - taches repetitives a outiller", "",
             f"- Fenetre : {window_txt} (jusqu'a {w['until']}) ; client = {w['client'] or 'tous'} ; projet = {w['project'] or 'tous'}",
             f"- Sessions lues : {report['sessions_analysed']} ({by_client}) ; motif retenu = present dans au moins "
             f"{w['min_sessions']} sessions distinctes ; {len(report['patterns'])} motif(s)",
             "- Classement : " + " > ".join(report["ranking_criteria"]) + ". Les gains sont des ESTIMATIONS (fourchette "
             "basse a haute) ; motifs differents non additionnables (une suite et ses sous-suites portent sur les memes appels).",
             "- Etape mecanique : seules les cibles et les reglages changent ; etape de jugement : contenu compose par le "
             "modele ou statut variable. Rien n'est genere ni execute sans `--draft`.", ""]
    return "\n".join(lines + pattern_lines(report["patterns"], int(report.get("top") or DEFAULTS["top"])))


# ---------------------------------------------------------------------------------------------- brouillons
def _fresh_dir(base: Path, name: str) -> Path:
    """Dossier neuf `name`, sinon `name-2`, `name-3`... : jamais un dossier existant."""
    for i in range(1, 10_000):
        target = base / (name if i == 1 else f"{name}-{i}")
        try:
            target.mkdir(parents=False, exist_ok=False)
            return target
        except FileExistsError:
            continue
    raise FileExistsError(f"aucun nom libre pour {name} dans {base}")


def _yaml_text(text: str) -> str:
    return json.dumps(" ".join(str(text).split()), ensure_ascii=True)


def _inputs(p: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Parametres d'entree observes : ceux des outils MCP des etapes, plus la cible de chaque etape a cible variable."""
    props: dict[str, dict[str, Any]] = {}
    for s in p["steps"]:
        for k, typ in (s.get("params") or {}).items():
            role = "contenu compose par le modele" if not _substituted(k) else "cible ou reglage"
            row = props.setdefault(k, {"type": "string" if typ in (None, "?") else typ, "steps": [], "role": role})
            row["steps"].append(s["position"])
        if s["variable_target"] and not s.get("params"):
            props[f"cible_etape_{s['position']}"] = {"type": "string", "steps": [s["position"]], "role": "cible variable"}
    return list(props.items())


def _skill_md(p: dict[str, Any], name: str, today: str) -> str:
    desc = (f"A utiliser pour : {p['label'].replace('->', 'puis')}. {p['rationale_fr']}")[:1000]
    lines = ["---", f"name: {name}", f"description: {_yaml_text(desc)}", "---", "",
             f"# {p['label']}", "",
             f"> Brouillon genere par AgentWatch {__version__} le {today} (motif `{p['key']}`). A relire avant usage : "
             "AgentWatch voit des formes d'appels repetees, pas le contenu des resultats ni le raisonnement du modele.", "",
             "## Quand l'utiliser", "", p["rationale_fr"], "",
             f"Vu dans {p['sessions']} session(s) ({p['projects']} projet(s)), {p['occurrences']} occurrence(s), "
             f"du {(p['first_seen'] or '?')[:10]} au {(p['last_seen'] or '?')[:10]}.", "", "## Etapes", ""]
    for s in p["steps"]:
        kind = "mecanique" if s["kind"] == "mechanical" else "jugement (laisse au modele)"
        rep = s["repeat"]
        times = "" if rep == [1, 1] else f", repetee {rep[0]} a {rep[1]} fois"
        lines.append(f"{s['position']}. `{s['label']}` - {kind}{times} : {s['reason']}.")
    inputs = _inputs(p)
    lines += ["", "## Entrees", ""]
    lines += [f"- `{k}` ({v['type']}, etape(s) {', '.join(map(str, v['steps']))}) : {v['role']}." for k, v in inputs] or [
        "- Aucune entree variable observee : a completer."]
    lines += ["", "## Verification", "",
              "- Rejouer la skill sur deux occurrences citees ci-dessous et comparer avec ce qui avait ete obtenu.",
              "- Garder au modele les etapes de jugement ; ne jamais executer une commande sans l'avoir relue.", "",
              "## Gain estime", "", f"- Total : {SV.range_text(p['savings_total'])}",
              f"- Par occurrence : {SV.range_text(p['savings_per_occurrence'])}", "", "## Sessions citees", ""]
    lines += [f"- `{e['session_id']}` ({e['client']}, {(e['last_time'] or '?')[:10]})" for e in p["examples"]]
    return "\n".join(lines) + "\n"


def _tool_contract(p: dict[str, Any], today: str) -> dict[str, Any]:
    inputs = _inputs(p)
    required = sorted({k for t in (p.get("tools") or {}).values() for k in t.get("required", [])} & {k for k, _ in inputs})
    tools = p.get("tools") or {}
    errors = [{"code": "invalid_argument", "isError": True,
               "description": "entree refusee : nommer le parametre fautif et la valeur attendue"},
              {"code": "not_found", "isError": True, "description": "cible introuvable : dire laquelle"}]
    errors += [{"code": "upstream_error", "isError": True,
                "description": f"echec observe a l'etape {s['position']} ({s['label']}) : le rendre avec isError=true et un "
                               "code stable, pas comme un succes"} for s in p["steps"] if "error" in s["statuses"]]
    return {
        "name": _slug(p["artifact_name"], 64, "_"),
        "description": f"{p['label'].replace('->', 'puis')} en un seul appel. {p['rationale_fr']}",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": required,
                        "properties": {k: {"type": v["type"], "description": f"{v['role']} (etape(s) "
                                                                             f"{', '.join(map(str, v['steps']))})"}
                                       for k, v in inputs}},
        "output": {"type": "object", "description": f"resultat de la derniere etape ({p['steps'][-1]['label']}) ; les "
                                                    "resultats intermediaires restent internes a l'outil"},
        "errors": errors,
        "annotations": {"readOnlyHint": bool(tools) and all(t.get("read_only") for t in tools.values())},
        "x-agentwatch": {"status": "brouillon", "generated": today, "pattern_key": p["key"], "kind": p["kind"],
                         "steps": [{"position": s["position"], "label": s["label"], "kind": s["kind"]} for s in p["steps"]],
                         "sessions": p["sessions"], "occurrences": p["occurrences"],
                         "savings_total": {k: p["savings_total"].get(k) for k in ("kind", "unit", *SV.NUMERIC_FIELDS, "method")}},
    }


def _snippet(p: dict[str, Any], file_name: str, name: str, today: str) -> str:
    head = [f"<!-- AgentWatch {__version__}, {today} : brouillon a relire avant de l'ajouter a {file_name} (motif {p['key']}) -->",
            f"## {p['label']}", ""]
    if p["artifact"] == "rule":
        example = p["examples"][0] if p["examples"] else {}
        body = [f"- A COMPLETER : la consigne redonnee dans {p['sessions']} sessions (~{p.get('chars') or '?'} caracteres ; "
                f"texte non conserve par AgentWatch : le retrouver dans la session `{example.get('session_id')}` du "
                f"{(example.get('last_time') or '?')[:10]})."]
    elif p["artifact"] == "mcp_tool":
        body = [f"- Pour {p['label']}, appeler l'outil `{_slug(p['artifact_name'], 64, '_')}` du serveur {p.get('server')} "
                "(un appel) plutot que les outils un par un."]
    elif p["artifact"] == "script":
        body = [f"- Pour {p['label']}, lancer le script `{name}` (a creer dans le projet) plutot que de recomposer la "
                "commande ou la suite d'appels."]
    else:
        body = [f"- Pour {p['label']}, suivre la skill `{name}` : elle enchaine les etapes mecaniques d'un bloc."]
    return "\n".join(head + body) + "\n"


def draft(pattern: dict[str, Any], out_dir: str | Path) -> list[str]:
    """Ecrit dans un dossier NEUF de `out_dir` (suffixe -2, -3... si le nom est pris) : SKILL.md (squelette, en-tete
    name / description, etapes), mcp_tool.json (contrat : nom, description, schema d'entree des parametres observes,
    sortie, erreurs) et l'extrait CLAUDE.md et/ou AGENTS.md selon les clients du motif. Ne remplace jamais un fichier.
    Retourne les chemins ecrits."""
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    target = _fresh_dir(base, _slug(pattern.get("artifact_name") or pattern.get("key") or "motif"))
    name = target.name[:64]
    today = time.strftime("%Y-%m-%d")
    files = [("SKILL.md", _skill_md(pattern, name, today)),
             ("mcp_tool.json", json.dumps(_tool_contract(pattern, today), indent=2, ensure_ascii=True) + "\n")]
    for file_name in sorted({instructions_file(c) for c in pattern.get("clients") or []} or {"AGENTS.md"}):
        files.append((file_name.replace(".md", ".snippet.md"), _snippet(pattern, file_name, name, today)))
    paths = []
    for file_name, text in files:
        path = target / file_name
        with open(path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        paths.append(str(path))
    return paths
