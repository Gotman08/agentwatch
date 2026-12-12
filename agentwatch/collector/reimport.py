"""Relecture des sessions importees par une version anterieure des lecteurs (rollouts Codex, transcripts Claude Code).

# * Pourquoi : l'etat d'import marque un fichier comme lu, et le dedoublonnage par `event_id` garde le PREMIER
#   evenement d'un identifiant (analyse, fusion des segments, console). Une correction du lecteur ne touchait donc jamais
#   les lignes deja lues : constate le 2026-12-12 sur un store construit par la version 1.0.0, echecs d'exec et ancien
#   format Codex absents (39 867 appels / 1 500 erreurs au lieu de 40 090 / 1 727), reprises Claude lues a l'envers
#   (2cd0fb76 a 0 appel au lieu de 164), fausses repetitions d'echec MCP. Chaque fichier garde la version du lecteur
#   qui a ecrit ses premiers evenements (`reader` dans son etat : rollouts.READER_VERSION, transcripts.READER_VERSION).
# * `agentwatch reimport` relit ces sessions : session Codex (fil racine et ses sous-agents) ou groupe de reprises Claude
#   (sessions d'un meme dossier de projet qui commencent par la meme requete, ou liees par une copie : la part de chacune
#   depend des autres, elles sont relues ensemble). Etapes, chacune reprise telle quelle apres une interruption :
#   1. marque : l'etat de chaque fichier est remplace par une marque `reimport` (enregistre avant tout deplacement) ;
#   2. l'import lui-meme (cette commande, le collecteur ou le rattrapage avant `sessions`), avant de lire le premier
#      fichier marque d'une session, DEPLACE ses segments d'import (jamais supprimes, `set_aside`) sous
#      `<home>/import/retired-sessions/reimport/<client>/`, une seule fois, puis relit chaque fichier depuis son debut.
#   Segments des hooks et spool restent en place. Un marqueur `_reimport.json` dans le dossier de la session dit a la
#   console de reprendre cette session de zero.
# ! Une session dont un fichier source a disparu (Claude Code efface les vieux transcripts) ou est illisible n'est pas
#   relue : ses anciennes donnees restent, elle est comptee (`kept`) et n'est plus annoncee.
# * `sessions` et `doctor` disent en une ligne combien de sessions restent a relire ; le compte est garde dans
#   `<home>/import/readers.json`, reecrit par l'import seulement quand il change (`note`).
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable

from agentwatch import CLIENT_CLAUDE_CODE, CLIENT_CODEX
from agentwatch.collector.store import EventStore, atomic_write_json, longpath, session_key

READERS_NAME = "readers.json"
MARKER_NAME = "_reimport.json"        # * dans le dossier de segments d'une session relue (console : a reprendre)
RETIRED_DIRNAME = "retired-sessions"
REIMPORT_DIRNAME = "reimport"
KINDS = ("stale", "pending", "kept")
_NOTED: dict[tuple[str, str], dict[str, int]] = {}


# --------------------------------------------------------------------------- sessions a relire (compte)
def _home_s(home: Any) -> str:
    return os.fspath(home)


def readers_path(home: Any) -> str:
    return os.path.join(_home_s(home), "import", READERS_NAME)


def codex_readers(state: dict[str, Any]) -> dict[str, set[str]]:
    """Sessions Codex dont un fichier a ete lu par un lecteur anterieur (`stale`), en cours de relecture (`pending`) ou
    gardees telles quelles par `reimport` (`kept` : fichier source absent ou illisible)."""
    from agentwatch.collector import rollouts as R
    stale: set[str] = set()
    pending: set[str] = {str(s) for s in (state.get("reimport") or {})}
    for k, st in (state.get("files") or {}).items():
        if not isinstance(st, dict):
            continue
        if st.get("reimport"):
            pending.add(str(st["reimport"]))
        elif "offset" in st and st.get("reader") != R.READER_VERSION:
            stale.add(_codex_root(k, st))
    kept = stale & {str(s) for s in (state.get("reimport_kept") or [])}
    return {"stale": stale - kept - pending, "pending": pending, "kept": kept}


def _codex_root(key: str, st: dict[str, Any]) -> str:
    """Session d'un rollout d'apres son etat (sans rien lire) ; page lue comme un fil a part : son fil."""
    from agentwatch.collector import rollouts as R
    tid = R.rollout_ids(key)[0]
    if R.phantom_of(key, st):
        return str(tid)
    return str((st.get("meta") or {}).get("root_id") or tid)


def claude_readers(index: dict[str, Any]) -> dict[str, set[str]]:
    """Sessions Claude Code dont un fichier a ete lu par un lecteur anterieur, en cours de relecture, ou gardees."""
    from agentwatch.collector import transcripts as T
    stale: set[str] = set()
    pending: set[str] = set()
    for e in (index.get("files") or {}).values():
        if not isinstance(e, dict):
            continue
        sid = str(e.get("session_id"))
        if e.get("reimport"):
            pending.add(sid)
        elif "offset" in e and e.get("reader") != T.READER_VERSION:
            stale.add(sid)
    kept: set[str] = set()
    for sid, sess in (index.get("sessions") or {}).items():
        if isinstance(sess, dict):
            if isinstance(sess.get("reimport"), dict):
                pending.add(sid)
            if sess.get("reimport_kept"):
                kept.add(sid)
    kept &= stale
    return {"stale": stale - kept - pending, "pending": pending, "kept": kept}


def _counts(readers: dict[str, set[str]]) -> dict[str, int]:
    return {k: len(readers.get(k) or ()) for k in KINDS}


def _read_sidecar(home: Any) -> dict[str, Any]:
    try:
        with open(longpath(readers_path(home)), "rb") as fh:
            obj = json.loads(fh.read())
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def note(home: Any, client: str, readers: dict[str, set[str]]) -> None:
    """Compte des sessions a relire d'un client, ecrit dans `import/readers.json` seulement s'il a change (l'import
    appelle ceci a chaque enregistrement de son etat : quelques microsecondes, aucune ecriture le plus souvent)."""
    home_s = _home_s(home)
    counts = _counts(readers)
    if _NOTED.get((home_s, client)) == counts:
        return
    data = _read_sidecar(home_s)
    if data.get(client) != counts:
        data[client] = counts
        try:
            os.makedirs(longpath(os.path.dirname(readers_path(home_s))), exist_ok=True)
            atomic_write_json(readers_path(home_s), data, fsync=False)
        except OSError:
            return            # ? simple compte : recalcule au prochain enregistrement de l'etat
    _NOTED[(home_s, client)] = counts


def note_once(home: Any, client: str, compute: Callable[[], dict[str, set[str]]]) -> None:
    """`note` une fois par processus (passage sans rien a enregistrer : store d'une version anterieure jamais compte)."""
    if (_home_s(home), client) not in _NOTED:
        note(home, client, compute())


def counts_from_states(home: Any, clients: tuple[str, ...] = (CLIENT_CODEX, CLIENT_CLAUDE_CODE)) -> dict[str, dict[str, int]]:
    """Comptes recalcules depuis les etats d'import (sans rien ecrire : `doctor`)."""
    from agentwatch.collector import rollouts as R
    from agentwatch.collector import transcripts as T
    out: dict[str, dict[str, int]] = {}
    if CLIENT_CODEX in clients:
        out[CLIENT_CODEX] = _counts(codex_readers(R.load_state(_home_s(home))))
    if CLIENT_CLAUDE_CODE in clients:
        out[CLIENT_CLAUDE_CODE] = _counts(claude_readers(T.load_index(_home_s(home))))
    return out


def stored_counts(home: Any) -> dict[str, dict[str, int]]:
    """Comptes de `import/readers.json` ; le client qui n'y est pas encore est recalcule depuis son etat (sans ecrire)."""
    data = _read_sidecar(home)
    out = {c: data[c] for c in (CLIENT_CODEX, CLIENT_CLAUDE_CODE) if isinstance(data.get(c), dict)}
    missing = tuple(c for c in (CLIENT_CODEX, CLIENT_CLAUDE_CODE) if c not in out)
    if missing:
        out.update(counts_from_states(home, missing))
    return out


def notice(counts: dict[str, dict[str, int]]) -> str | None:
    """Une ligne si des sessions restent a relire (ou une relecture est inachevee) ; None sinon."""
    from agentwatch.config import command
    stale = {c: int(n.get("stale") or 0) for c, n in counts.items() if int(n.get("stale") or 0)}
    pending = sum(int(n.get("pending") or 0) for n in counts.values())
    parts = []
    if stale:
        parts.append(f"{sum(stale.values())} session(s) importee(s) par une version precedente d'AgentWatch ("
                     + ", ".join(f"{c} {n}" for c, n in sorted(stale.items())) + ") : echecs d'exec et ancien format "
                     "Codex, reprises Claude, liens de sous-agents et signalements peuvent y etre faux")
    if pending:
        parts.append(f"relecture de {pending} session(s) commencee, pas terminee")
    if not parts:
        return None
    return " ; ".join(parts) + f" ; `{command('reimport')}` les relit (anciens segments gardes a part)"


# --------------------------------------------------------------------------- mise de cote des anciens segments
def retired_root(home: Any, client: str) -> str:
    return os.path.join(_home_s(home), "import", RETIRED_DIRNAME, REIMPORT_DIRNAME, client)


def set_aside(store: EventStore, client: str, session_id: str, suffix: str) -> tuple[str, str | None]:
    """Deplace (jamais ne supprime) les segments d'import `segment-<n>-<pid><suffix>.jsonl` d'une session sous
    `<home>/import/retired-sessions/reimport/<client>/<session>-<horodatage>/` ; les autres fichiers (hooks, index)
    restent. Ecrit le marqueur `_reimport.json` du dossier (la console reprend la session de zero). Rend (issue,
    chemin ou motif) : `moved`, `absent` (aucun segment d'import), `failed` (deplacement refuse : rien n'est relu,
    retente au passage suivant ; ce qui a deja ete deplace reste de cote)."""
    skey = session_key(session_id)
    seg = os.path.join(store.segments_s, client, skey)
    pattern = re.compile(r"\Asegment-[0-9]+-[0-9]+" + re.escape(suffix) + r"\.jsonl\Z")
    try:
        names = sorted(n for n in os.listdir(longpath(seg)) if pattern.match(n))
    except FileNotFoundError:
        return "absent", None
    except OSError as exc:
        return "failed", f"{type(exc).__name__}: {exc}"
    if not names:
        return "absent", None
    dest = os.path.join(retired_root(store.home_s, client), f"{skey}-{time.time_ns()}")
    try:
        os.makedirs(longpath(dest))
        for n in names:
            os.replace(longpath(os.path.join(seg, n)), longpath(os.path.join(dest, n)))
    except OSError as exc:
        return "failed", f"{type(exc).__name__}: {exc}"
    try:
        atomic_write_json(os.path.join(seg, MARKER_NAME), {"time_ns": time.time_ns(), "segments": len(names),
                                                           "moved_to": os.path.relpath(dest, store.home_s)})
    except OSError:
        pass        # ? la console garderait les anciens evenements de cette session jusqu'a sa prochaine relecture
    return "moved", dest


# --------------------------------------------------------------------------- plan
def _readable(path: str) -> bool:
    from agentwatch.collector import rollout_io as RIO
    if RIO.is_compressed(path) and not RIO.zstd_support()[0]:
        return False
    try:
        with open(longpath(path), "rb") as fh:
            fh.read(1)
    except OSError:
        return False
    return True


def plan_codex(home: Any, cfg: dict[str, Any], session: str | None = None) -> dict[str, Any]:
    """Sessions Codex a relire : {"units": [{sessions, paths, keys, pending}], "kept": [{sessions, reason, files}]}."""
    from agentwatch.collector import rollouts as R
    state = R.load_state(_home_s(home))
    files = state.setdefault("files", {})
    found = R.discover_rollouts(cfg)
    R.adopt_moved(files, found)
    by_key = {R.state_key(p): p for p in found}
    groups: dict[str, dict[str, Any]] = {}
    for k, st in files.items():
        if not isinstance(st, dict):
            continue
        if st.get("reimport"):
            sid = str(st["reimport"])
        else:
            path = by_key.get(k)
            sid = str(R._root_of(path, state) if path else _codex_root(k, st))
        g = groups.setdefault(sid, {"keys": [], "stale": False, "pending": False})
        g["keys"].append(k)
        if st.get("reimport"):
            g["pending"] = True
        elif "offset" in st and st.get("reader") != R.READER_VERSION:
            g["stale"] = True
    for sid in state.get("reimport") or {}:
        groups.setdefault(str(sid), {"keys": [], "stale": False, "pending": False})["pending"] = True
    wanted = {sid for sid, g in groups.items() if (g["stale"] or g["pending"]) and (not session or sid.startswith(session))}
    extra: dict[str, list[str]] = {}
    if wanted:
        for p in found:
            k = R.state_key(p)
            if k not in files:
                root = R._root_of(p, state)       # * fil jamais lu de la session : lu avec elle
                if root in wanted:
                    extra.setdefault(str(root), []).append(p)
    units, kept = [], []
    for sid in sorted(wanted):
        g = groups[sid]
        missing = [k for k in g["keys"] if k not in by_key]
        paths = [by_key[k] for k in g["keys"] if k in by_key] + extra.get(sid, [])
        bad = [p for p in paths if not _readable(p)]
        if (missing or bad) and not g["pending"]:
            kept.append({"sessions": [sid], "reason": "fichier source absent" if missing else "fichier source illisible",
                         "files": [os.path.basename(x) for x in (missing or bad)][:5]})
            continue
        units.append({"sessions": [sid], "keys": list(g["keys"]), "paths": paths, "pending": g["pending"],
                      "missing": missing})
    return {"units": units, "kept": kept, "state": state}


def plan_claude(home: Any, cfg: dict[str, Any], session: str | None = None) -> dict[str, Any]:
    """Groupes de sessions Claude Code a relire ensemble : {"units": [{sessions, paths, pending}], "kept": [...]}."""
    from agentwatch.collector import transcripts as T
    index = T.load_index(_home_s(home))
    files, sessions = index["files"], index["sessions"]
    found = T.discover_transcripts(cfg)
    rows: dict[str, list[dict[str, Any]]] = {}
    for r in found.values():
        rows.setdefault(str(r["session_id"]), []).append(r)
    entries: dict[str, list[str]] = {}
    stale: set[str] = set()
    pending: set[str] = {sid for sid, s in sessions.items() if isinstance(s, dict) and isinstance(s.get("reimport"), dict)}
    for k, e in files.items():
        sid = str(e.get("session_id"))
        entries.setdefault(sid, []).append(k)
        if e.get("reimport"):
            pending.add(sid)
        elif "offset" in e and e.get("reader") != T.READER_VERSION:
            stale.add(sid)
    # * Groupes de reprises : meme dossier de projet et meme premiere requete (comme `_lineage`), ou copie declaree.
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    heads: dict[tuple[str, str], str] = {}
    mains = {k: e for k, e in files.items() if e.get("kind") == "main"}
    for r in found.values():
        if r["kind"] == "main" and r["key"] not in mains:
            mains[r["key"]] = {"session_id": r["session_id"]}
    for k, e in mains.items():
        sid = str(e.get("session_id"))
        find(sid)
        rid = e.get("first_rid") or (T._head_rid(found[k]["path"]) if k in found else None)
        if rid:
            head = (k.rsplit("/", 1)[0], str(rid))
            if head in heads:
                union(sid, heads[head])
            else:
                heads[head] = sid
    for e in files.values():
        for src in (((e.get("summary") or {}).get("copied") or {}).get("from") or []):
            union(str(e.get("session_id")), str(src))
    members: dict[str, set[str]] = {}
    for sid in set(parent) | stale | pending:
        members.setdefault(find(sid), set()).add(sid)
    wanted = {sid for sid in stale | pending if not session or sid.startswith(session)}
    done: set[str] = set()
    units, kept = [], []
    for sid in sorted(wanted):
        root = find(sid)
        if root in done:
            continue
        done.add(root)
        group = sorted(members[root])
        busy = any(m in pending for m in group)
        lost = [m for m in group if (sessions.get(m) or {}).get("stale_lost")]
        gone = [k for m in group for k in entries.get(m, []) if k not in found]
        absent = [m for m in group if m not in rows]
        paths = [r["path"] for m in group for r in rows.get(m, [])]
        bad = [p for p in paths if not _readable(p)]
        if (lost or gone or absent or bad) and not busy:
            reason = ("transcript disparu" if lost or gone or absent else "transcript illisible")
            kept.append({"sessions": group, "reason": reason,
                         "files": ([os.path.basename(k) for k in gone] or [m[:8] for m in lost + absent]
                                   or [os.path.basename(p) for p in bad])[:5]})
            continue
        units.append({"sessions": group, "paths": paths, "pending": busy})
    # * Session dont tous les transcripts ont disparu apres une lecture anterieure : rien a relire, comptee.
    for sid, s in sessions.items():
        if isinstance(s, dict) and s.get("stale_lost") and sid not in parent and (not session or sid.startswith(session)):
            kept.append({"sessions": [sid], "reason": "transcripts disparus", "files": []})
    return {"units": units, "kept": kept}


# --------------------------------------------------------------------------- marque et relecture
def mark_codex(home: Any, plan: dict[str, Any]) -> int:
    """Remplace l'etat de chaque fichier des sessions a relire par la marque `reimport` (etat enregistre avant tout
    deplacement). Une session deja en cours de relecture n'est pas marquee a nouveau. Rend le nombre de fichiers
    marques."""
    from agentwatch.collector import rollouts as R
    state = plan["state"]
    files = state.setdefault("files", {})
    marked = 0
    for unit in plan["units"]:
        sid = unit["sessions"][0]
        if unit["pending"]:
            for k in unit["missing"]:
                if isinstance(files.get(k), dict) and files[k].get("reimport"):
                    files.pop(k)     # * fichier disparu pendant la relecture : rien a relire, la relecture peut finir
            continue
        for k in unit["keys"]:
            st = files.get(k)
            if not isinstance(st, dict) or st.get("reimport"):
                continue
            phantom = R.phantom_of(k, st)
            if phantom:
                state.setdefault("phantom_pages", {})[k] = phantom     # * retiree juste avant la relecture de la page
            files[k] = {"reimport": sid}
            marked += 1
        state.setdefault("reimport", {}).setdefault(sid, {})
    kept = {s for unit in plan["kept"] for s in unit["sessions"]}
    planned = {s for unit in plan["units"] for s in unit["sessions"]}
    state["reimport_kept"] = sorted((set(state.get("reimport_kept") or []) - planned) | kept)
    if not state["reimport_kept"]:
        state.pop("reimport_kept")
    R.save_state(_home_s(home), state)
    return marked


def run_codex(store: EventStore, cfg: dict[str, Any], plan: dict[str, Any], sink: Any = None) -> dict[str, Any]:
    """Relit les fichiers des sessions marquees (tous, jusqu'au bout). `sink` : voir `rollouts.import_rollouts`."""
    from agentwatch.collector import rollouts as R
    paths = [p for unit in plan["units"] for p in unit["paths"]]
    if not paths:
        return {"files": 0, "events": 0, "errors": [], "reimported_sessions": []}
    rcfg = cfg.get("rollouts") if isinstance(cfg.get("rollouts"), dict) else {}
    with R.background_priority(bool(rcfg.get("background_priority", True))):
        return R.import_rollouts(store, cfg, paths, sink=sink, max_bytes=0)


def mark_claude(home: Any, plan: dict[str, Any]) -> int:
    from agentwatch.collector import transcripts as T
    wanted = {s for unit in plan["units"] for s in unit["sessions"]}
    kept = {s for unit in plan["kept"] for s in unit["sessions"]}
    return T.mark_for_reimport(_home_s(home), wanted, kept)


def run_claude(store: EventStore, cfg: dict[str, Any], plan: dict[str, Any], progress: Any = None) -> dict[str, Any]:
    from agentwatch.collector import transcripts as T
    wanted = {s for unit in plan["units"] for s in unit["sessions"]}
    if not wanted:
        return {"files_read": 0, "events_written": 0, "errors": []}
    try:
        return T.import_changed(store.home_s, cfg, days=None, progress=progress, store=store, only=wanted)
    finally:
        T.flush_index(store.home_s)
