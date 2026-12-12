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
#   1. marque : l'etat de chaque fichier est remplace par une marque `reimport` ; l'etat precedent est garde dans le
#      travail de la session (`prev`), avec un numero fixe (`id`) qui nomme le dossier des anciens segments
#      (enregistre avant tout deplacement) ;
#   2. l'import lui-meme (cette commande, le collecteur ou le rattrapage avant `sessions`), avant de lire le PREMIER
#      fichier de la session (marque ou non : sous-agent ne depuis la marque, fil jamais lu), verifie que chacun de ses
#      fichiers existe encore, puis DEPLACE ses segments d'import (jamais supprimes, `set_aside`) sous
#      `<home>/import/retired-sessions/reimport/<client>/<session>-<id>/`, une seule fois (Claude Code : tout le
#      groupe de reprises d'un coup, avec les etats de lecture), puis relit chaque fichier depuis son debut.
#   Segments des hooks et spool restent en place. Un marqueur `_reimport.json` dans le dossier de la session dit a la
#   console de reprendre cette session de zero.
# ! Une session dont un fichier source a disparu (Claude Code efface les vieux transcripts, Codex archive un fil) ou
#   est illisible n'est pas relue : ses anciennes donnees restent, elle est comptee (`kept`) et n'est plus annoncee.
#   Avant la marque : fichier connu de l'etat absent, fichier oublie par l'index (`forgotten`, ou source d'un
#   evenement des segments que plus aucun fichier ne porte : store d'une version qui n'en gardait pas trace).
#   Apres la marque (relecture interrompue puis fichier efface, ou rollout marque compresse sans decompresseur ici) :
#   la relecture est ANNULEE (`undo`) : segments de la relecture partielle mis de cote a leur tour
#   (`<session>-<id>-relecture`), anciens segments et etats remis en place. Chaque etape est reprise telle quelle
#   apres une interruption (dossier fixe, deplacements refaits sans doublon). `mark_claude` refait le plan si le
#   reglage d'avant la marque a change l'index (fichier efface pendant la phase Codex) ; un groupe dont une session a
#   perdu un fichier n'est jamais marque.
# ! Dossier source absent en entier (disque non monte, HOME errone, store d'une autre machine) : rien n'a disparu, rien
#   n'est relu ni garde ; les sessions restent a relire (et annoncees) jusqu'au retour du dossier.
# * `doctor` et les commandes d'analyse (sessions, report, trends, mcp, proposals, compare) disent en une ligne
#   combien de sessions restent a relire ; le compte est garde dans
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
    roots = R._thread_roots(state.get("files") or {})
    for k, st in (state.get("files") or {}).items():
        if not isinstance(st, dict):
            continue
        if st.get("reimport"):
            pending.add(str(st["reimport"]))
        elif "offset" in st and st.get("reader") != R.READER_VERSION:
            stale.add(_codex_root(k, st, roots))
    kept = stale & {str(s) for s in (state.get("reimport_kept") or [])}
    return {"stale": stale - kept - pending, "pending": pending, "kept": kept}


def _codex_root(key: str, st: dict[str, Any], roots: dict[str, str] | None = None) -> str:
    """Session d'un rollout d'apres son etat (sans rien lire) ; page lue comme un fil a part : la session de son fil
    (`roots`, voir `rollouts._thread_roots` : celle d'un sous-agent est celle de son parent), a defaut son fil."""
    from agentwatch.collector import rollouts as R
    tid = R.rollout_ids(key)[0]
    if R.phantom_of(key, st):
        return str((roots or {}).get(str(tid), tid))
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
            if sess.get("reimport_kept") or sess.get("forgotten") or sess.get("stale_lost"):
                kept.add(sid)       # * fichier disparu : `reimport` ne peut pas la relire en entier, rien a annoncer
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


STATES_SUBDIR = "states"          # * etats de lecture deplaces avec les segments (transcripts Claude Code)
UNDONE_SUFFIX = "-relecture"      # * segments d'une relecture annulee, a cote des anciens


def job_dest(home: Any, client: str, session_id: str, job_id: Any) -> str:
    """Dossier des anciens segments d'une relecture, fixe pour un travail : un deplacement interrompu reprend dans le
    meme dossier, et une annulation sait ou les reprendre."""
    return os.path.join(retired_root(home, client), f"{session_key(session_id)}-{job_id}")


def _segment_pattern(suffix: str) -> re.Pattern[str]:
    return re.compile(r"\Asegment-[0-9]+-[0-9]+" + re.escape(suffix) + r"\.jsonl\Z")


def _write_marker(store: EventStore, seg: str, dest: str | None, segments: int) -> None:
    try:
        atomic_write_json(os.path.join(seg, MARKER_NAME), {"time_ns": time.time_ns(), "segments": segments,
                                                           "moved_to": os.path.relpath(dest, store.home_s) if dest else None})
    except OSError:
        pass        # ? la console garderait les anciens evenements de cette session jusqu'a sa prochaine relecture


def set_aside(store: EventStore, client: str, session_id: str, suffix: str, dest: str | None = None,
              states: tuple[str, ...] | list[str] = ()) -> tuple[str, str | None]:
    """Deplace (jamais ne supprime) les segments d'import `segment-<n>-<pid><suffix>.jsonl` d'une session sous `dest`
    (par defaut `<home>/import/retired-sessions/reimport/<client>/<session>-<horodatage>/`), et les fichiers d'etat de
    lecture `states` sous `dest/states` ; les autres fichiers (hooks, index) restent. Ecrit le marqueur
    `_reimport.json` du dossier (la console reprend la session de zero). Rend (issue, chemin ou motif) : `moved`,
    `absent` (aucun segment d'import ni etat a deplacer ; chemin : `dest` s'il existe deja, deplacement interrompu
    puis repris), `failed` (deplacement refuse : rien n'est relu, retente au passage suivant ; ce qui a deja ete
    deplace reste de cote, dans le meme dossier)."""
    skey = session_key(session_id)
    seg = os.path.join(store.segments_s, client, skey)
    pattern = _segment_pattern(suffix)
    try:
        names = sorted(n for n in os.listdir(longpath(seg)) if pattern.match(n))
    except FileNotFoundError:
        names = []
    except OSError as exc:
        return "failed", f"{type(exc).__name__}: {exc}"
    dest = dest or os.path.join(retired_root(store.home_s, client), f"{skey}-{time.time_ns()}")
    moving = [p for p in states if os.path.exists(longpath(p))]
    if not names and not moving:
        return "absent", (dest if os.path.isdir(longpath(dest)) else None)
    try:
        os.makedirs(longpath(dest), exist_ok=True)
        if moving:
            os.makedirs(longpath(os.path.join(dest, STATES_SUBDIR)), exist_ok=True)
        for p in moving:
            os.replace(longpath(p), longpath(os.path.join(dest, STATES_SUBDIR, os.path.basename(p))))
        for n in names:
            os.replace(longpath(os.path.join(seg, n)), longpath(os.path.join(dest, n)))
    except OSError as exc:
        return "failed", f"{type(exc).__name__}: {exc}"
    if names:
        _write_marker(store, seg, dest, len(names))
    return "moved", dest


def move_new_aside(store: EventStore, client: str, session_id: str, suffix: str, dest: str) -> str | None:
    """Annulation d'une relecture, 1re etape : les segments d'import ecrits depuis la mise de cote (relecture
    partielle) sont deplaces sous `<dest>-relecture` (jamais supprimes). Rend None, ou le motif d'un echec."""
    seg = os.path.join(store.segments_s, client, session_key(session_id))
    pattern = _segment_pattern(suffix)
    try:
        names = sorted(n for n in os.listdir(longpath(seg)) if pattern.match(n))
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    if not names:
        return None
    aside = dest + UNDONE_SUFFIX
    try:
        os.makedirs(longpath(aside), exist_ok=True)
        for n in names:
            os.replace(longpath(os.path.join(seg, n)), longpath(os.path.join(aside, n)))
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def move_back(store: EventStore, client: str, session_id: str, suffix: str, dest: str,
              states_dir: str | None = None) -> str | None:
    """Annulation d'une relecture, 2e etape : anciens segments (et etats de lecture, sous `states_dir`) remis en place
    depuis `dest`, puis le marqueur `_reimport.json` reecrit (la console reprend la session). Reprise sans risque :
    un fichier deja remis n'est plus dans `dest`. Rend None, ou le motif d'un echec."""
    seg = os.path.join(store.segments_s, client, session_key(session_id))
    pattern = _segment_pattern(suffix)
    sdir = os.path.join(dest, STATES_SUBDIR)
    try:
        names = sorted(n for n in os.listdir(longpath(dest)) if pattern.match(n))
    except FileNotFoundError:
        names = []
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    try:
        held = sorted(os.listdir(longpath(sdir))) if states_dir else []
    except FileNotFoundError:
        held = []
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    try:
        if held:
            os.makedirs(longpath(states_dir), exist_ok=True)
            for n in held:
                os.replace(longpath(os.path.join(sdir, n)), longpath(os.path.join(states_dir, n)))
        if names:
            os.makedirs(longpath(seg), exist_ok=True)
            for n in names:
                os.replace(longpath(os.path.join(dest, n)), longpath(os.path.join(seg, n)))
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    for d in (sdir, dest):
        try:
            os.rmdir(longpath(d))         # * dossier VIDE seulement
        except OSError:
            pass
    if os.path.isdir(longpath(seg)):
        _write_marker(store, seg, None, len(names))
    return None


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


def _folder_absent(what: str, path: str, waiting: list[str]) -> list[str]:
    """Ligne du plan : dossier source absent, rien n'est relu, les sessions restent a relire (et annoncees)."""
    if not waiting:
        return []
    return [f"dossier des {what} absent ({path}) : rien n'est relu, {len(waiting)} session(s) restent a relire "
            "(disque non monte, HOME ou dossier configure errone ?)"]


def plan_codex(home: Any, cfg: dict[str, Any], session: str | None = None) -> dict[str, Any]:
    """Sessions Codex a relire : {"units": [{sessions, paths, keys, pending}], "kept": [{sessions, reason, files,
    undo}], "waiting", "notes"}. `undo` : relecture commencee dont un fichier a disparu ou est devenu illisible depuis
    la marque, a annuler (`mark_codex`). `waiting` : sessions laissees a relire, dossier des rollouts absent."""
    from agentwatch.collector import rollout_io as RIO
    from agentwatch.collector import rollouts as R
    state = R.load_state(_home_s(home))
    files = state.setdefault("files", {})
    found = R.discover_rollouts(cfg)
    R.adopt_moved(files, found)
    by_key = {R.state_key(p): p for p in found}
    roots = R._thread_roots(files)
    groups: dict[str, dict[str, Any]] = {}
    for k, st in files.items():
        if not isinstance(st, dict):
            continue
        if st.get("reimport"):
            sid = str(st["reimport"])
        else:
            path = by_key.get(k)
            sid = str(R._root_of(path, state) if path else _codex_root(k, st, roots))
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
    # ! Dossier des rollouts absent (disque non monte, HOME ou CODEX_HOME errone, store venu d'une autre machine) : rien
    #   n'a disparu. Aucune session n'est gardee pour de bon (elle ne serait plus annoncee une fois le dossier revenu) :
    #   rien n'est relu, chacune reste a relire ; une annulation commencee est finie (elle ne lit aucun rollout).
    present = os.path.isdir(longpath(R.sessions_dir(cfg)))
    units, kept, waiting = [], [], []
    for sid in sorted(wanted):
        g = groups[sid]
        job = (state.get("reimport") or {}).get(sid) or {}
        if not present and not (g["pending"] and job.get("undo")):
            waiting.append(sid)
            continue
        missing = [k for k in g["keys"] if present and k not in by_key and (not g["pending"] or RIO.existing(k) is None)]
        paths = [by_key[k] for k in g["keys"] if k in by_key] + extra.get(sid, [])
        if g["pending"]:
            # * fichier marque devenu illisible depuis la marque (Codex compresse un fil inactif, aucun decompresseur
            #   ici) : jamais relu, il ferait attendre la relecture pour toujours, ses anciens segments mis de cote
            bad = [by_key[k] for k in g["keys"] if (files.get(k) or {}).get("reimport") and k in by_key
                   and not _readable(by_key[k])]
            # * present mais plus liste (dossier qu'on traverse sans pouvoir le lister) : jamais relu non plus
            bad += [k for k in g["keys"] if present and (files.get(k) or {}).get("reimport") and k not in by_key
                    and RIO.existing(k) is not None]
            if missing or bad or job.get("undo"):
                kept.append({"sessions": [sid], "reason": ("fichier source illisible pendant la relecture : relecture "
                                                           "annulee" if bad and not missing else "fichier source disparu "
                                                           "pendant la relecture : relecture annulee"),
                             "files": [os.path.basename(x) for x in missing + bad][:5], "undo": True})
                continue
            units.append({"sessions": [sid], "keys": list(g["keys"]), "paths": paths, "pending": True})
            continue
        bad = [p for p in paths if not _readable(p)]
        if missing or bad:
            kept.append({"sessions": [sid], "reason": "fichier source absent" if missing else "fichier source illisible",
                         "files": [os.path.basename(x) for x in (missing or bad)][:5]})
            continue
        units.append({"sessions": [sid], "keys": list(g["keys"]), "paths": paths, "pending": False})
    return {"units": units, "kept": kept, "state": state, "cfg": cfg, "waiting": waiting,
            "notes": _folder_absent("rollouts", R.sessions_dir(cfg), waiting)}


# * Sources des evenements d'un segment d'import de transcript : `evidence.source.file` (nom du transcript), sinon
#   l'agent (debut de session, totaux d'usage, debut de sous-agent n'ont pas de ligne source).
# * Cout (constate le 2026-12-12 sur le Raspberry Pi, 564 Mo de segments Claude, 136 sessions a relire) : lu ligne a
#   ligne avec une expression reguliere, le plan prenait 15 s (39 s a froid) au lieu de 1,6 s. Chaque segment est donc
#   lu par blocs, et la source de chaque ligne cherchee depuis sa fin, ou elle se trouve (590 Mo du store reel : 1,3 s
#   au lieu de 4,5 s a chaud, memes sources pour chacun des 239 segments) ; une ligne d'une autre forme est relue en
#   JSON. Puis les sources de chaque segment sont gardees (`import/reimport-sources.json`, simple cache recalculable)
#   sous son nom, sa taille et sa date : un segment n'est jamais reecrit, un second plan (`--dry-run` puis `reimport`,
#   plan refait par `mark_claude`) ne relit que les segments nouveaux ou changes.
_SOURCE_MARK = b'"source":{'
_FILE_KEY = b'"file":"'
_MARK_LEN, _FILE_AT = len(_SOURCE_MARK), len(_SOURCE_MARK) + len(_FILE_KEY)
_AGENT_ID_RE = re.compile(rb'"agent_id":(?:null|"([^"\\\n]*)")')
_SCAN_BLOCK = 8 * 1024 * 1024
SOURCES_NAME = "reimport-sources.json"
SOURCES_VERSION = 1


def sources_path(home: Any) -> str:
    return os.path.join(_home_s(home), "import", SOURCES_NAME)


def _load_sources(home: Any) -> dict[str, Any]:
    try:
        with open(longpath(sources_path(home)), "rb") as fh:
            obj = json.loads(fh.read())
    except (OSError, ValueError):
        return {}
    segs = obj.get("segments") if isinstance(obj, dict) and obj.get("v") == SOURCES_VERSION else None
    return segs if isinstance(segs, dict) else {}


def _save_sources(home: Any, old: dict[str, Any], new: dict[str, Any]) -> None:
    if new == old:
        return
    try:
        if new:
            atomic_write_json(sources_path(home), {"v": SOURCES_VERSION, "segments": new}, fsync=False)
        else:
            os.unlink(longpath(sources_path(home)))
    except OSError:
        pass          # ? simple cache : les segments seront relus au prochain plan


def _json_source(line: bytes, files: set[str], agents: set[str]) -> None:
    """Ligne d'une autre forme, relue en JSON : son fichier source, sinon son agent."""
    try:
        ev = json.loads(line)
    except ValueError:
        return
    if not isinstance(ev, dict):
        return
    src = (ev.get("evidence") or {}).get("source") if isinstance(ev.get("evidence"), dict) else None
    if isinstance(src, dict) and isinstance(src.get("file"), str):
        files.add(src["file"])
    elif isinstance(ev.get("agent_id"), str):
        agents.add(ev["agent_id"])


def _scan_lines(data: bytes, files: set[str], agents: set[str]) -> None:
    """Sources d'un bloc de lignes entieres, meme resultat qu'une lecture ligne a ligne. La source est la derniere cle
    d'un evenement : cherchee depuis la fin de chaque ligne (quelques dizaines d'octets lus), sans expression
    reguliere ; une ligne sans source donne son agent ; une source d'une autre forme est relue en JSON."""
    find, rfind, size = data.find, data.rfind, len(data)
    names: set[bytes] = set()
    start = 0
    while start < size:
        end = find(b"\n", start)
        if end == -1:
            end = size
        if end > start:
            p = rfind(_SOURCE_MARK, start, end)
            if p == -1:
                a = _AGENT_ID_RE.search(data, start, end)
                if a is None:
                    _json_source(data[start:end], files, agents)
                elif a.group(1):
                    agents.add(a.group(1).decode("utf-8", "replace"))
            else:
                q = p + _FILE_AT
                e = find(b'"', q, end) if data.startswith(_FILE_KEY, p + _MARK_LEN) else -1
                if e != -1 and find(b"\\", q, e) == -1:
                    names.add(data[q:e])
                else:
                    _json_source(data[start:end], files, agents)
        start = end + 1
    files.update(n.decode("utf-8", "replace") for n in names)


def _scan_segment(path: str) -> tuple[set[str], set[str]]:
    """(fichiers sources, agents sans fichier source) des evenements d'un segment, lu par blocs de lignes entieres."""
    files: set[str] = set()
    agents: set[str] = set()
    rest = b""
    with open(longpath(path), "rb") as fh:
        while True:
            block = fh.read(_SCAN_BLOCK)
            data = rest + block if rest else block
            if not block:
                if data:
                    _scan_lines(data, files, agents)      # * derniere ligne sans fin de ligne
                return files, agents
            cut = data.rfind(b"\n") + 1
            if not cut:
                rest = data               # * ligne plus longue qu'un bloc
                continue
            rest = data[cut:]
            _scan_lines(data[:cut] if rest else data, files, agents)


def _segment_sources(store: EventStore, session_id: str, cache: dict[str, Any] | None = None,
                     keep: dict[str, Any] | None = None) -> tuple[set[str], set[str]]:
    """(fichiers sources, agents sans fichier source) des evenements des segments d'import de transcript d'une session.
    `cache` : sources deja lues par segment (`<session>/<segment>` : [taille, date ns, fichiers, agents]) ; `keep` :
    recoit l'entree de chaque segment lu ou retrouve (cache a enregistrer)."""
    from agentwatch.collector import transcripts as T
    skey = session_key(session_id)
    seg = os.path.join(store.segments_s, CLIENT_CLAUDE_CODE, skey)
    files: set[str] = set()
    agents: set[str] = set()
    for name in T._transcript_segments(store, session_id):
        path = os.path.join(seg, name)
        try:
            st = os.stat(longpath(path))
        except OSError:
            continue
        key = f"{skey}/{name}"
        entry = (cache or {}).get(key)
        if not (isinstance(entry, list) and len(entry) == 4 and entry[:2] == [st.st_size, st.st_mtime_ns]):
            try:
                found, seen = _scan_segment(path)
            except OSError:
                continue
            entry = [st.st_size, st.st_mtime_ns, sorted(found), sorted(seen)]
        files.update(entry[2])
        agents.update(entry[3])
        if keep is not None:
            keep[key] = entry
    return files, agents


def _unread_sources(store: EventStore, group: list[str], rows: dict[str, list[dict[str, Any]]],
                    cache: dict[str, Any] | None = None, keep: dict[str, Any] | None = None) -> list[str]:
    """Sources d'evenements deja importes d'un groupe qu'aucun transcript present ne relirait (fichier efface et oublie
    par une version qui n'en gardait pas trace) : la relecture les perdrait. Lit les segments (plan seulement)."""
    out: list[str] = []
    for m in group:
        names = {os.path.basename(r["path"]) for r in rows.get(m, [])}
        agents = {str(r["agent_id"]) for r in rows.get(m, []) if r.get("agent_id")}
        files, seen_agents = _segment_sources(store, m, cache, keep)
        out += sorted((files - names) | {f"agent-{a}.jsonl" for a in seen_agents - agents})
    return out


def plan_claude(home: Any, cfg: dict[str, Any], session: str | None = None) -> dict[str, Any]:
    """Groupes de sessions Claude Code a relire ensemble : {"units": [{sessions, paths, pending}], "kept": [{sessions,
    reason, files, undo}]}. Un groupe est garde tel quel si un de ses transcripts manque : connu de l'index et absent,
    oublie par l'index (`forgotten`, `stale_lost`), ou source d'un evenement de ses segments qu'aucun transcript
    present ne porte (store d'une version qui ne gardait pas trace des fichiers oublies). Relecture commencee dont un
    transcript a disparu depuis : `undo` (annulee par `mark_claude`). Dossier des projets absent : rien n'est relu ni
    garde, les sessions restent a relire (`waiting`, `notes`)."""
    from agentwatch.collector import transcripts as T
    index = T.load_index(_home_s(home))
    files, sessions = index["files"], index["sessions"]
    found = T.discover_transcripts(cfg)
    store = EventStore(_home_s(home), cfg)
    projects = os.path.abspath(str(T.claude_projects_dir(cfg)))
    present = os.path.isdir(longpath(projects))      # ! voir `plan_codex` : dossier absent, rien n'a disparu
    cache = _load_sources(home)
    keep: dict[str, Any] = {}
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
    # * Groupes de reprises : meme dossier de projet et meme premiere requete (comme `_lineage`), ou copie declaree, ou
    #   relecture commencee ensemble (groupe note dans le travail).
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
    known_heads = [(str(e.get("session_id")), k.rsplit("/", 1)[0],
                    e.get("first_rid") or (T._head_rid(found[k]["path"]) if k in found else None)) for k, e in mains.items()]
    for sid, s in sessions.items():
        head = (s or {}).get("forgotten_head") if isinstance(s, dict) else None
        if isinstance(head, list) and len(head) == 2:
            known_heads.append((str(sid), str(head[0]), head[1]))      # * transcript principal efface : reste du groupe
    for sid, folder, rid in known_heads:
        find(sid)
        if rid:
            head = (folder, str(rid))
            if head in heads:
                union(sid, heads[head])
            else:
                heads[head] = sid
    for e in files.values():
        for src in (((e.get("summary") or {}).get("copied") or {}).get("from") or []):
            union(str(e.get("session_id")), str(src))
    for sid in pending:
        for m in (sessions[sid].get("reimport") or {}).get("group") or ():
            union(sid, str(m))
    members: dict[str, set[str]] = {}
    for sid in set(parent) | stale | pending:
        members.setdefault(find(sid), set()).add(sid)
    wanted = {sid for sid in stale | pending if not session or sid.startswith(session)}
    done: set[str] = set()
    units, kept, waiting = [], [], []
    for sid in sorted(wanted):
        root = find(sid)
        if root in done:
            continue
        done.add(root)
        group = sorted(members[root])
        busy = any(m in pending for m in group)
        undoing = any(((sessions.get(m) or {}).get("reimport") or {}).get("undo") for m in group)
        if not present and not (busy and undoing):
            waiting += [m for m in group if m in stale | pending]
            continue
        lost = [m for m in group if (sessions.get(m) or {}).get("stale_lost") or (sessions.get(m) or {}).get("forgotten")]
        gone = [k for m in group for k in entries.get(m, []) if k not in found]
        absent = [m for m in group if m not in rows]
        paths = [r["path"] for m in group for r in rows.get(m, [])]
        if busy:
            vanished = T._missing_files(index, [m for m in group if m in pending], projects)     # * absence constatee
            # * transcript marque devenu illisible depuis la marque (droits, dossier devenu illisible : il n'est plus
            #   liste) : jamais relu, le groupe attendrait pour toujours, ses anciens segments mis de cote (comme
            #   `plan_codex`). Annuler ne perd rien : le groupe reste a relire au prochain `reimport`.
            bad = [k for m in group for k in entries.get(m, [])
                   if present and (files.get(k) or {}).get("reimport") and k not in vanished
                   and (k not in found or not _readable(found[k]["path"]))]     # * plus liste : jamais relu
            if vanished or bad or undoing:     # * annulation commencee : terminee meme si le fichier est revenu depuis
                kept.append({"sessions": group, "reason": ("transcript illisible pendant la relecture : relecture "
                                                           "annulee" if bad and not vanished else "transcript disparu "
                                                           "pendant la relecture : relecture annulee"),
                             "files": [os.path.basename(k) for k in vanished + bad][:5], "undo": True})
                continue
            units.append({"sessions": group, "paths": paths, "pending": True})
            continue
        bad = [p for p in paths if not _readable(p)]
        if lost or gone or absent or bad:
            reason = ("transcript disparu" if lost or gone or absent else "transcript illisible")
            kept.append({"sessions": group, "reason": reason,
                         "files": ([os.path.basename(k) for k in gone] or [m[:8] for m in sorted(set(lost) | set(absent))]
                                   or [os.path.basename(p) for p in bad])[:5]})
            continue
        unread = _unread_sources(store, group, rows, cache, keep)
        if unread:
            kept.append({"sessions": group, "reason": "transcript disparu (evenements deja importes d'un fichier absent)",
                         "files": unread[:5]})
            continue
        units.append({"sessions": group, "paths": paths, "pending": False})
    # * cache des sources : celles des segments lus par ce plan (plan d'une seule session : les autres gardees)
    _save_sources(home, cache, {**cache, **keep} if session else keep)
    # * Session dont tous les transcripts ont disparu apres une lecture anterieure : rien a relire, comptee.
    listed = {m for unit in units + kept for m in unit["sessions"]} | set(waiting)
    for sid, s in sessions.items():
        if (isinstance(s, dict) and s.get("stale_lost") and sid not in listed and sid not in entries and sid not in rows
                and (not session or sid.startswith(session))):
            kept.append({"sessions": [sid], "reason": "transcripts disparus", "files": []})
    return {"units": units, "kept": kept, "cfg": cfg, "session": session, "waiting": waiting,
            "notes": _folder_absent("transcripts", projects, waiting)}


# --------------------------------------------------------------------------- marque et relecture
def mark_codex(home: Any, plan: dict[str, Any]) -> int:
    """Remplace l'etat de chaque fichier des sessions a relire par la marque `reimport`, qui garde l'etat precedent
    (`prev`) ; la session recoit un travail de numero fixe (`id` : dossier des anciens segments). Tout est enregistre
    avant le moindre deplacement. Une session deja en cours de relecture n'est pas marquee a nouveau ; celle dont un
    fichier a disparu depuis sa marque est remise telle qu'avant (`undo`). Rend le nombre de fichiers marques."""
    from agentwatch.collector import rollouts as R
    state = plan["state"]
    files = state.setdefault("files", {})
    undo = [unit["sessions"][0] for unit in plan["kept"] if unit.get("undo")]
    if undo:
        store = EventStore(_home_s(home), plan.get("cfg") or {})
        out: dict[str, Any] = {"errors": []}
        for sid in undo:
            R.undo_reimport(store, state, sid, out)
        plan.setdefault("errors", []).extend(out["errors"])
    marked = 0
    job_id = time.time_ns()
    for unit in plan["units"]:
        sid = unit["sessions"][0]
        if unit["pending"]:
            continue
        for k in unit["keys"]:
            st = files.get(k)
            if not isinstance(st, dict) or st.get("reimport"):
                continue
            phantom = R.phantom_of(k, st)
            if phantom:
                state.setdefault("phantom_pages", {})[k] = phantom     # * retiree juste avant la relecture de la page
            files[k] = {"reimport": sid, "prev": st}
            marked += 1
        state.setdefault("reimport", {}).setdefault(sid, {"moved": False, "id": job_id})
    kept = {s for unit in plan["kept"] for s in unit["sessions"]}
    planned = {s for unit in plan["units"] for s in unit["sessions"]}
    state["reimport_kept"] = sorted((set(state.get("reimport_kept") or []) - planned) | kept)
    if not state["reimport_kept"]:
        state.pop("reimport_kept")
    R._end_reimports(state)
    R.save_state(_home_s(home), state)
    return marked


def after_run(home: Any, client: str, plan: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Sessions du plan qui ne sont PAS relues a la fin du passage, d'apres l'etat enregistre : (gardees, en cours).
    Gardees : relecture annulee en route (fichier disparu ou illisible a la mise de cote : anciens segments remis).
    En cours : mise de cote refusee, ou fichier disparu ou illisible apres elle ; finie ou annulee par le prochain
    `reimport` (ou le collecteur). Les autres sessions du plan sont relues."""
    planned = {s for unit in plan["units"] for s in unit["sessions"]}
    if not planned:
        return [], []
    if client == "codex":
        from agentwatch.collector import rollouts as R
        state = R.load_state(_home_s(home))
        kept = {str(s) for s in (state.get("reimport_kept") or [])}
        pending = codex_readers(state)["pending"]
    else:
        from agentwatch.collector import transcripts as T
        index = T.load_index(_home_s(home))
        kept = {sid for sid, sess in (index.get("sessions") or {}).items()
                if isinstance(sess, dict) and sess.get("reimport_kept")}
        pending = claude_readers(index)["pending"]
    return sorted(planned & kept), sorted((planned & pending) - kept)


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
    """Annule d'abord les relectures commencees dont un transcript a disparu depuis la marque (`undo`), puis marque les
    groupes a relire (chaque travail note son groupe) et compte les sessions gardees. Le reglage a change l'index :
    plan refait, `plan["units"]` mis a jour, groupes devenus a garder dans `plan["late_kept"]`. Rend le nombre de
    fichiers marques."""
    from agentwatch.collector import transcripts as T
    undo = [unit["sessions"] for unit in plan["kept"] if unit.get("undo")]
    errors, changed = T.settle_reimport(_home_s(home), plan.get("cfg") or {}, undo)
    plan.setdefault("errors", []).extend(errors)
    plan["late_kept"] = []
    if changed:
        # ! Le plan precede le reglage (et toute la phase Codex de `reimport`) : un groupe annule par le reglage
        #   (transcript efface depuis le plan) ou dont un fichier vient d'etre oublie serait marque de nouveau sans ce
        #   fichier, puis relu sans lui : ses evenements ne seraient plus que dans les segments mis de cote. Plan refait
        #   sur l'index d'apres ; seuls les groupes deja prevus sont marques, ceux devenus a garder sont comptes.
        planned = {s for unit in plan["units"] for s in unit["sessions"]}
        listed = {s for unit in plan["kept"] for s in unit["sessions"]}
        again = plan_claude(home, plan.get("cfg") or {}, plan.get("session"))
        plan["units"] = [u for u in again["units"] if set(u["sessions"]) & planned and not set(u["sessions"]) & listed]
        plan["late_kept"] = [k for k in again["kept"] if set(k["sessions"]) & planned]
        plan["kept"] = plan["kept"] + plan["late_kept"]
    wanted = {s for unit in plan["units"] for s in unit["sessions"]}
    kept = {s for unit in plan["kept"] for s in unit["sessions"] if not unit.get("undo")}
    return T.mark_for_reimport(_home_s(home), wanted, kept, [unit["sessions"] for unit in plan["units"]])


def run_claude(store: EventStore, cfg: dict[str, Any], plan: dict[str, Any], progress: Any = None) -> dict[str, Any]:
    from agentwatch.collector import transcripts as T
    wanted = {s for unit in plan["units"] for s in unit["sessions"]}
    if not wanted:
        return {"files_read": 0, "events_written": 0, "errors": []}
    try:
        return T.import_changed(store.home_s, cfg, days=None, progress=progress, store=store, only=wanted)
    finally:
        T.flush_index(store.home_s)
