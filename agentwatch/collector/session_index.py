"""Heures d'evenement par session : retention (`prune`) et sante de la collecte sans relire le store.

# * Heure d'evenement = `received_time_ns` : heure de reception pour un hook (ou un rejeu), heure de la ligne du
#   journal natif pour un import en temps reel (rollout Codex, transcript Claude). Un import date du moment de
#   l'import (ancien import des transcripts, import-usage) ne prouve aucune activite : il est compte a part
#   (`import_last_ns`) et ne sert qu'a dater une session qui n'a rien d'autre.
# * Spool : le nom de chaque fichier commence par cette heure (20 chiffres) et porte l'origine d'un evenement
#   importe en suffixe (store.spool_name) : rien a ouvrir.
# * Segments : `_index.json` dans le dossier de la session, une entree par segment (taille, nombre d'evenements,
#   premiere et derniere heure, derniere heure par origine), ecrite avec le segment (compaction, import, fusion).
#   Un segment absent de l'index (anterieur a l'index, ou mise a jour perdue entre deux ecrivains concurrents)
#   est lu une seule fois puis ajoute ; l'entree d'un segment disparu est retiree. Un segment n'est jamais
#   reecrit : nom et taille suffisent a valider une entree.
# * Tout le store (sante) : `<home>/index/sessions.json` garde le resume de chaque session avec la date de ses deux
#   dossiers ; une session dont les dossiers n'ont pas bouge n'est pas relue (sous Windows, chaque ouverture de
#   fichier coute, d'autant plus que l'antivirus examine les fichiers neufs). Simple cache, recalculable.
# * Une copie du store (cp -r) ou un reimport ne change aucune heure d'evenement : la sante n'y voit aucune
#   activite nouvelle, contrairement aux dates de modification des fichiers.
# * Un evenement qui ne date aucune activite (`schema.dates_activity` : reglages de fil appliques apres coup, total
#   d'un fil Codex) est compte et date son origine (sante de la collecte), mais ne deplace ni la premiere ni la
#   derniere heure de la session : tri de `sessions`, `--latest`, fenetres `--days` et retention lisent ces heures.
# ! Aucun contenu : des heures, des nombres et l'origine, rien d'autre.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Iterable

from agentwatch import CLIENT_CODEX
from agentwatch.collector.store import (ORIGIN_IMPORT, SEGMENTS_DIRNAME, SPOOL_DIRNAME, atomic_write_json,
                                        event_origin, longpath, spool_name_info)
from agentwatch.core.schema import dates_activity

INDEX_NAME = "_index.json"
# * 2 : reglages de fil appliques apres coup et totaux de fil Codex ne datent plus la session (heures recalculees).
INDEX_VERSION = 2
# * {version anterieure: version courante} : entrees (index et cache) encore valables hors Codex tant que la version
#   courante est celle-ci ; un nouveau changement de version les rejette toutes, sauf a mettre ce tableau a jour. 1 -> 2 :
#   seul le lecteur des rollouts Codex ecrit les evenements que `dates_activity` ecarte (marqueur `settings`, total de
#   fil `codex:rollout`), les heures d'une session Claude sont les memes. Sans cela, la premiere commande apres la mise a
#   jour relisait aussi tous les segments Claude (564 Mo sur 977 dans un store reel : 56 s au lieu de 28). Toute
#   ecriture est en version courante.
_STILL_VALID_OUTSIDE_CODEX = {1: 2}
# * Entrees d'index deja vues par CE processus (la console et son collecteur integre partagent un processus) : un index
#   tout juste ecrit n'est pas relu sur disque. Sous Windows, l'antivirus examine chaque fichier neuf a sa premiere
#   ouverture (13 a 37 ms mesures par index reecrit). Toujours controlees par la liste des segments du dossier.
_KNOWN: dict[str, dict[str, Any]] = {}
CACHE_DIRNAME, CACHE_NAME, CACHE_VERSION = "index", "sessions.json", 2     # * 2 : comme INDEX_VERSION 2
SETTLE_NS = 2_000_000_000
MAX_AGE_NS = 600 * 1_000_000_000


def empty() -> dict[str, Any]:
    return {"count": 0, "first_ns": None, "last_ns": None, "origins": {}, "import_last_ns": None}


def _max(a: int | None, b: int | None) -> int | None:
    return b if a is None else a if b is None else max(a, b)


def _min(a: int | None, b: int | None) -> int | None:
    return b if a is None else a if b is None else min(a, b)


def add(summary: dict[str, Any], ns: Any, origin: str, activity: bool = True) -> None:
    """Compte un evenement d'heure `ns` et d'origine `origin` (heure absente ou invalide : compte sans heure).
    `activity` False : l'heure date l'origine (sante de la collecte), pas la session."""
    summary["count"] += 1
    if not isinstance(ns, int) or isinstance(ns, bool) or ns <= 0:
        return
    if origin == ORIGIN_IMPORT:
        summary["import_last_ns"] = _max(summary["import_last_ns"], ns)
        return
    if activity:
        summary["first_ns"] = _min(summary["first_ns"], ns)
        summary["last_ns"] = _max(summary["last_ns"], ns)
    summary["origins"][origin] = _max(summary["origins"].get(origin), ns)


def add_event(summary: dict[str, Any], ev: dict[str, Any]) -> None:
    """Compte un evenement (voir `add`) ; un evenement qui ne date aucune activite ne deplace pas les heures."""
    add(summary, ev.get("received_time_ns"), event_origin(ev),
        dates_activity(ev.get("phase"), ev.get("session_meta"), ev.get("usage")))


def summarize(events: Iterable[Any]) -> dict[str, Any]:
    out = empty()
    for ev in events:
        if isinstance(ev, dict):
            add_event(out, ev)
    return out


def merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    origins = dict(a.get("origins") or {})
    for o, ns in (b.get("origins") or {}).items():
        origins[o] = _max(origins.get(o), ns)
    return {"count": int(a.get("count") or 0) + int(b.get("count") or 0),
            "first_ns": _min(a.get("first_ns"), b.get("first_ns")), "last_ns": _max(a.get("last_ns"), b.get("last_ns")),
            "origins": origins, "import_last_ns": _max(a.get("import_last_ns"), b.get("import_last_ns"))}


# --------------------------------------------------------------------------- index des segments
def _version_ok(version: Any, current: int, client: str) -> bool:
    """Entree ecrite en version `version` valable pour une session du client `client` (_STILL_VALID_OUTSIDE_CODEX) ?"""
    if version == current:
        return True
    return client != CLIENT_CODEX and type(version) is int and _STILL_VALID_OUTSIDE_CODEX.get(version) == current


def _load_index(seg_dir: str) -> dict[str, Any]:
    try:
        with open(longpath(os.path.join(seg_dir, INDEX_NAME)), "rb") as fh:
            obj = json.loads(fh.read())
    except (OSError, ValueError):
        return {}
    client = os.path.basename(os.path.dirname(os.path.normpath(seg_dir)))   # * <home>/segments/<client>/<session>
    segs = obj.get("segments") if isinstance(obj, dict) and _version_ok(obj.get("v"), INDEX_VERSION, client) else None
    return segs if isinstance(segs, dict) else {}


def _save_index(seg_dir: str, entries: dict[str, Any]) -> None:
    try:
        atomic_write_json(os.path.join(seg_dir, INDEX_NAME), {"v": INDEX_VERSION, "segments": entries})
    except OSError:
        pass    # ? simple cache : l'entree manquante sera recalculee au prochain passage


def _memo_key(seg_dir: str) -> str:
    return os.path.normcase(os.path.abspath(seg_dir))


def _known_entries(seg_dir: str, files: dict[str, int]) -> dict[str, Any]:
    """Entrees d'index valables pour les segments `files` : celles deja connues de ce processus si elles les couvrent
    tous (meme nom, meme taille), sinon celles du fichier d'index."""
    known = _KNOWN.get(_memo_key(seg_dir))
    if known is not None and all(isinstance(known.get(n), dict) and known[n].get("size") == size for n, size in files.items()):
        return dict(known)
    return _load_index(seg_dir)


def record_segment(seg_dir: str, name: str, size: int, summary: dict[str, Any]) -> None:
    """Ajoute l'entree d'un segment tout juste ecrit ; les entrees des segments disparus (fusionnes) sont retirees.
    Ne leve jamais : une entree perdue (deux ecrivains concurrents) est recalculee a la lecture."""
    files = _segment_files(seg_dir) or {}
    files.pop(name, None)
    entries = {n: e for n, e in _known_entries(seg_dir, files).items() if n in files}
    entries[name] = {"size": int(size), **summary}
    _KNOWN[_memo_key(seg_dir)] = entries
    _save_index(seg_dir, entries)


def _read_segment(path: str) -> dict[str, Any] | None:
    """Resume d'un segment lu ligne a ligne ; None s'il est illisible."""
    out = empty()
    try:
        with open(longpath(path), "rb") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    add_event(out, ev)
    except OSError:
        return None
    return out


def _segment_files(seg_dir: str) -> dict[str, int] | None:
    """{nom: taille} des segments ; {} si le dossier n'existe pas, None s'il est illisible."""
    try:
        with os.scandir(longpath(seg_dir)) as it:
            return {e.name: e.stat().st_size for e in it
                    if e.name.startswith("segment-") and e.name.endswith(".jsonl") and e.is_file()}
    except FileNotFoundError:
        return {}
    except OSError:
        return None


def segments_summary(seg_dir: str, write: bool = True) -> tuple[dict[str, Any], bool]:
    """(resume des segments d'une session, complet ?). Les segments absents de l'index sont lus une fois et ajoutes."""
    files = _segment_files(seg_dir)
    if files is None:
        return empty(), False
    entries = _known_entries(seg_dir, files) if files else {}
    changed = any(n not in files for n in entries)
    entries = {n: e for n, e in entries.items() if n in files}
    total, complete = empty(), True
    for name in sorted(files):
        entry = entries.get(name)
        if not (isinstance(entry, dict) and entry.get("size") == files[name]):
            summary = _read_segment(os.path.join(seg_dir, name))
            if summary is None:
                complete = False
                continue
            entry = entries[name] = {"size": files[name], **summary}
            changed = True
        total = merge(total, entry)
    _KNOWN[_memo_key(seg_dir)] = entries
    if changed and write:
        _save_index(seg_dir, entries)
    return total, complete


# --------------------------------------------------------------------------- spool
def _read_spool_file(path: str) -> dict[str, Any] | None:
    try:
        with open(longpath(path), "rb") as fh:
            ev = json.loads(fh.read())
    except (OSError, ValueError):
        return None
    return ev if isinstance(ev, dict) else None


def spool_summary(spool_dir: str) -> tuple[dict[str, Any], bool]:
    """(resume du spool d'une session d'apres les noms de fichier, complet ?). Un nom hors format est ouvert."""
    out, complete = empty(), True
    try:
        with os.scandir(longpath(spool_dir)) as it:
            names = [e.name for e in it if e.name.endswith(".json") and not e.name.startswith("_")]
    except FileNotFoundError:
        return out, True
    except OSError:
        return out, False
    for name in names:
        ns, origin = spool_name_info(name)
        if ns is not None:
            add(out, ns, origin)
            continue
        ev = _read_spool_file(os.path.join(spool_dir, name))
        if ev is None:
            out["count"] += 1   # * illisible : laisse en place pour diagnostic, sans heure
            continue
        add_event(out, ev)
    return out, complete


def session_summary(home: str, client: str, skey: str, write: bool = True) -> dict[str, Any]:
    """Resume d'une session (spool + segments) : count, first_ns, last_ns, origins {origine: derniere heure},
    import_last_ns, complete (False si un fichier n'a pas pu etre lu : heure la plus recente incertaine)."""
    spool, ok_spool = spool_summary(os.path.join(home, SPOOL_DIRNAME, client, skey))
    segs, ok_segs = segments_summary(os.path.join(home, SEGMENTS_DIRNAME, client, skey), write)
    return {**merge(spool, segs), "complete": ok_spool and ok_segs}


def newest_ns(summary: dict[str, Any]) -> int | None:
    """Heure d'evenement la plus recente d'une session : activite reelle, a defaut date d'import."""
    return summary.get("last_ns") or summary.get("import_last_ns")


OUTSIDE_MARGIN_NS = 3600 * 1_000_000_000


def outside_window(summaries: dict[tuple[str, str], dict[str, Any]], client: str, skey: str, since_ns: int | None) -> bool:
    """Session SUREMENT hors de la fenetre (dernier evenement avant `since_ns`, avec une heure de marge) d'apres son
    resume, sans l'ouvrir. Resume absent ou incomplet : False (la session est chargee et jugee sur sa vue)."""
    if since_ns is None:
        return False
    summary = summaries.get((client, skey))
    if not summary or not summary.get("complete", True):
        return False
    last = newest_ns(summary)
    return last is not None and last < since_ns - OUTSIDE_MARGIN_NS


# --------------------------------------------------------------------------- resume de tout le store (cache)
def _session_dirs(home: str) -> dict[tuple[str, str], list[int | None]]:
    """{(client, session): [date du dossier du spool, date du dossier des segments]} : deux listes de dossiers par
    client, sans ouvrir aucun fichier (la date d'un dossier change a chaque ajout, suppression ou remplacement)."""
    out: dict[tuple[str, str], list[int | None]] = {}
    for i, root in enumerate((SPOOL_DIRNAME, SEGMENTS_DIRNAME)):
        try:
            with os.scandir(longpath(os.path.join(home, root))) as it:
                clients = [(e.name, e.path) for e in it if e.is_dir()]
        except OSError:
            continue
        for client, path in clients:
            try:
                with os.scandir(path) as it:
                    for e in it:
                        if e.is_dir():
                            out.setdefault((client, e.name), [None, None])[i] = e.stat().st_mtime_ns
            except OSError:
                continue
    return out


def _fresh(hit: Any, mtimes: list[int | None], now: int) -> bool:
    """Resume en cache encore valable : memes dates de dossiers, calcule au moins SETTLE_NS apres la derniere (deux
    ecritures dans le meme tic d'horloge du systeme de fichiers), et depuis moins de MAX_AGE_NS (filet)."""
    if not isinstance(hit, dict) or hit.get("mt") != mtimes or not isinstance(hit.get("summary"), dict):
        return False
    at, newest = hit.get("at"), max((m for m in mtimes if m is not None), default=0)
    return isinstance(at, int) and at - newest >= SETTLE_NS and now - at < MAX_AGE_NS


def _load_cache(path: str) -> dict[str, Any]:
    try:
        with open(longpath(path), "rb") as fh:
            obj = json.loads(fh.read())
    except (OSError, ValueError):
        return {}
    sessions = obj.get("sessions") if isinstance(obj, dict) else None
    if not isinstance(sessions, dict):
        return {}
    version = obj.get("v")
    if version == CACHE_VERSION:
        return sessions
    return {k: v for k, v in sessions.items() if _version_ok(version, CACHE_VERSION, str(k).partition("/")[0])}


def store_summaries(home: str, write: bool = True) -> dict[tuple[str, str], dict[str, Any]]:
    """{(client, session): resume} pour tout le store. Le resume d'une session dont les dossiers n'ont pas change est
    servi par `<home>/index/sessions.json` (un fichier lu au lieu d'un index par session) ; les autres sont recalcules
    (session_summary). Simple acceleration : supprimer ce fichier ne perd rien."""
    path = os.path.join(home, CACHE_DIRNAME, CACHE_NAME)
    cached = _load_cache(path)
    now = time.time_ns()
    out: dict[tuple[str, str], dict[str, Any]] = {}
    kept: dict[str, Any] = {}
    changed = False
    for (client, skey), mtimes in sorted(_session_dirs(home).items()):
        key = f"{client}/{skey}"
        hit = cached.get(key)
        if _fresh(hit, mtimes, now):
            out[(client, skey)], kept[key] = hit["summary"], hit
            continue
        summary = session_summary(home, client, skey, write)
        out[(client, skey)] = summary
        if summary["complete"]:
            kept[key] = {"mt": mtimes, "at": now, "summary": summary}
        changed = True
    if write and (changed or len(kept) != len(cached)):
        try:
            os.makedirs(longpath(os.path.dirname(path)), exist_ok=True)
            atomic_write_json(path, {"v": CACHE_VERSION, "sessions": kept})
        except OSError:
            pass    # ? dossier en lecture seule : tout est recalcule a chaque appel
    return out
