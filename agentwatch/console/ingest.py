"""Lecture incrementale du store du collecteur vers la base de la console, en lecture seule.

# * Un curseur par fichier source (spool : un evenement par fichier atomique ; segments : JSONL, lu depuis le
#   dernier octet consomme). Rien n'a change -> un scandir par dossier client et la date des dossiers de session.
# * Le collecteur n'ecrit que des fichiers nouveaux (spool, segments d'import ou de compaction) : la date du dossier
#   de session change a chaque ajout. Une relecture complete (toutes les 60 s, reprise d'une passe a l'autre si elle
#   depasse son budget) rattrape les systemes de fichiers aux dates grossieres et les sessions disparues.
# * La compaction du spool en segment (et la fusion des segments) ne cree aucun doublon : chaque observation est
#   dedoublonnee par (client, event_id) avant toute compression ; un fichier supprime perd seulement son curseur.
# * Les dossiers modifies le plus recemment passent d'abord : une session vivante est lue pendant le rattrapage.
# * Une session dont plus aucun dossier n'existe (prune, purge manuelle) est retiree de la base de la console.
# * Session relue par `agentwatch reimport` (marqueur `_reimport.json` nouveau ou change dans son dossier de segments) :
#   ses anciens evenements gagneraient le dedoublonnage ; elle est retiree de la base puis relue en entier.
# ! Aucune ecriture dans le store ni dans un dossier de projet ; aucune compaction declenchee ici.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple

from agentwatch.collector.store import ORIGIN_IMPORT, event_origin
from agentwatch.core.schema import PHASE_SESSION_START, dates_activity, validate_event

from .storage import ConsoleDB, NO_PROJECT, compress_event, drop_sessions, normalize_project, session_key

KINDS = (("spool", ".json"), ("segments", ".jsonl"))
MAX_RECORD_BYTES = 8 * 1024 * 1024
# * Date de dossier trop recente : deux fichiers crees dans le meme tic d'horloge du systeme de fichiers
#   laisseraient la meme date. Le dossier reste a relire tant qu'il n'est pas stable.
SETTLE_NS = 2_000_000_000
# * Une ligne finale sans saut de ligne est une ecriture en cours ; acceptee si le fichier est fige depuis 30 s.
STALE_TAIL_NS = 30_000_000_000
# * Fichiers par transaction : curseurs, observations et compteurs de session avancent ensemble.
BATCH_FILES = 256
REIMPORT_MARKER = "_reimport.json"     # * voir collector/reimport.py


class SessionDir(NamedTuple):
    mtime: int
    rel: str
    path: str
    extension: str
    client: str
    skey: str


class Budget:
    """Budget d'une passe (observations lues, echeance) et ses compteurs."""

    def __init__(self, max_events: int, max_seconds: float):
        self.max_events = max_events
        self.deadline = time.monotonic() + max_seconds
        self.counts = {"read": 0, "inserted": 0, "duplicates": 0, "invalid": 0, "files": 0}

    def spent(self) -> bool:
        return self.counts["read"] >= self.max_events or time.monotonic() >= self.deadline


def project_basis(ev: dict[str, Any]) -> tuple[int, Any]:
    """(rang, chemin) : SessionStart du fil principal > evenement du fil principal > sous-agent ; project_dir > cwd."""
    main = not ev.get("agent_id")
    start = ev.get("phase") == PHASE_SESSION_START
    for offset, field in ((1, "project_dir"), (0, "cwd")):
        value = ev.get(field)
        if isinstance(value, str) and value:
            return (4 if start and main else 2 if main else 0) + offset, value
    return -1, None


def dates_session(ev: dict[str, Any]) -> bool:
    """L'evenement date-t-il la session (premiere et derniere heure : tri, filtre de periode, session « en direct ») ?
    Meme regle que session_index.add_event, donc que `sessions` : ni un import date du moment de l'import
    (`import-usage`), ni un marqueur sans activite (`schema.dates_activity` : reglages de fil appliques apres coup,
    total d'un fil Codex). L'evenement reste compte et analyse.

    # ! Constate le 2026-12-12 : 01a19b14 finissait le 2026-11-26 a 08:57 dans la console (une ligne de reglages ajoutee
    #   au rollout trois semaines apres), en tete de liste et « en direct » 10 min, contre 2026-11-02 07:16 dans
    #   `sessions`.
    """
    return event_origin(ev) != ORIGIN_IMPORT and dates_activity(ev.get("phase"), ev.get("session_meta"), ev.get("usage"))


class SessionDelta:
    """Ce qu'un lot de lecture ajoute a une session (fusionne ensuite en une seule mise a jour SQL)."""

    __slots__ = ("client", "skey", "native", "count", "first", "last", "basis", "basis_ns", "path")

    def __init__(self, client: str, skey: str):
        self.client, self.skey = client, skey
        self.native: str | None = None
        self.count = 0
        self.first = self.last = None
        self.basis, self.basis_ns, self.path = -1, None, None

    def add(self, ev: dict[str, Any], ns: int) -> None:
        self.count += 1
        if self.native is None and isinstance(ev.get("session_id"), str):
            self.native = ev["session_id"]
        # * Comme session_index : un import date au moment de l'import (`import-usage`) ou des reglages de fil appliques
        #   apres coup ne prouvent aucune activite ; ils ne datent pas la session (sinon classee en tete et dite
        #   « en direct »).
        if ns > 0 and dates_session(ev):
            self.first = ns if self.first is None else min(self.first, ns)
            self.last = ns if self.last is None else max(self.last, ns)
        rank, path = project_basis(ev)
        if rank > self.basis or (rank == self.basis and rank >= 0 and ns < (self.basis_ns or ns + 1)):
            self.basis, self.basis_ns, self.path = rank, ns, path


class Reader:
    def __init__(self, db: ConsoleDB, source_home: str | os.PathLike[str], *, full_rescan_s: float = 60.0,
                 case_insensitive: bool = os.name == "nt"):
        self.db = db
        self.home = Path(source_home)
        self.full_rescan_s = full_rescan_s
        self.case_insensitive = case_insensitive
        self.lock = threading.RLock()
        self.last_full = -1e18
        # * Relecture complete en cours : dossiers deja verifies (reprise a la passe suivante si le budget s'epuise).
        self.full_seen: set[str] | None = None
        self.full_started = 0.0
        self.status: dict[str, Any] = {"state": "starting", "read": 0, "inserted": 0, "duplicates": 0,
                                       "invalid": 0, "files": 0, "pending_dirs": 0, "removed_sessions": 0,
                                       "errors": []}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.status))

    # ------------------------------------------------------------------ decouverte
    def _session_dirs(self) -> tuple[list[SessionDir], bool]:
        """Dossiers de session, le plus recent d'abord, et si le listage est complet (aucune erreur d'acces)."""
        found: list[SessionDir] = []
        complete = True
        for kind, extension in KINDS:
            try:
                with os.scandir(self.home / kind) as entries:
                    clients = [e for e in entries if e.is_dir(follow_symlinks=False)]
            except FileNotFoundError:
                continue
            except OSError:
                complete = False
                continue
            for client in clients:
                try:
                    with os.scandir(client.path) as entries:
                        for entry in entries:
                            if entry.is_dir(follow_symlinks=False):
                                found.append(SessionDir(entry.stat(follow_symlinks=False).st_mtime_ns,
                                                        f"{kind}/{client.name}/{entry.name}", entry.path, extension,
                                                        client.name, entry.name))
                except OSError:
                    complete = False
        found.sort(reverse=True)
        return found, complete

    # ------------------------------------------------------------------ passe
    def step(self, max_events: int = 20000, max_seconds: float = 1.5) -> dict[str, int]:
        """Une passe bornee. Retourne les compteurs de la passe ; l'etat cumule est dans `snapshot()`."""
        started = time.monotonic()
        budget = Budget(max_events, max_seconds)
        if self.full_seen is None and started - self.last_full >= self.full_rescan_s:
            self.full_seen, self.full_started = set(), started
        full = self.full_seen is not None
        errors: list[str] = []
        dirs, listed = self._session_dirs()
        removed = 0
        with self.db.connect(background=True) as conn:
            known = dict(conn.execute("SELECT path,mtime_ns FROM dirs").fetchall())
            todo = [d for d in dirs if known.get(d.rel) != d.mtime or (full and d.rel not in self.full_seen)]
            done = 0
            for d in todo:
                if budget.spent():
                    break
                try:
                    complete = self._read_dir(conn, d, budget, errors)
                except FileNotFoundError:
                    conn.rollback()     # * dossier retire depuis le listage (prune) : oublie a la relecture complete
                    complete = False
                except (OSError, sqlite3.Error) as exc:
                    conn.rollback()
                    errors.append(f"{d.rel} : {type(exc).__name__}: {exc}")
                    complete = False
                if not complete and budget.spent():
                    break       # * dossier entame : il reste en tete du prochain passage
                done += 1
                if complete:
                    self._settled(conn, d, full)
            exhausted = done < len(todo)
            if full and not exhausted:
                removed = self._forget_missing(conn, dirs, listed)
                self.full_seen, self.last_full = None, self.full_started
        with self.lock:
            for key, value in budget.counts.items():
                self.status[key] = self.status.get(key, 0) + value
            self.status["removed_sessions"] += removed
            self.status.update(state="backfill" if exhausted else "watching",
                               pending_dirs=len(todo) - done if exhausted else 0, last_scan_ns=time.time_ns(),
                               scan_ms=round((time.monotonic() - started) * 1000), errors=errors[:10])
        return budget.counts

    def _settled(self, conn: sqlite3.Connection, d: SessionDir, full: bool) -> None:
        """Dossier lu en entier : verifie pour la relecture complete, et sa date retenue si elle est stable."""
        if full:
            self.full_seen.add(d.rel)
        if time.time_ns() - d.mtime >= SETTLE_NS:
            conn.execute("INSERT OR REPLACE INTO dirs VALUES(?,?)", (d.rel, d.mtime))
            conn.commit()

    def _forget_missing(self, conn: sqlite3.Connection, dirs: list[SessionDir], listed: bool) -> int:
        """Fin de relecture complete : curseurs des dossiers disparus retires (compaction, prune) ; une session dont
        plus aucun dossier n'existe est retiree. Listage incomplet (dossier illisible) : aucune session retiree."""
        present = {d.rel for d in dirs}
        for table, column in (("dirs", "path"), ("sources", "dir")):
            gone = [(r[0],) for r in conn.execute(f"SELECT DISTINCT {column} FROM {table}") if r[0] not in present]
            conn.executemany(f"DELETE FROM {table} WHERE {column}=?", gone)
        removed: list[str] = []
        if listed:
            alive = {(d.client, d.skey) for d in dirs}
            removed = [r[0] for r in conn.execute("SELECT id,client,skey FROM sessions") if (r[1], r[2]) not in alive]
            drop_sessions(conn, removed)
        conn.commit()
        return len(removed)

    def _read_dir(self, conn: sqlite3.Connection, d: SessionDir, budget: Budget, errors: list[str]) -> bool:
        """Lit les fichiers nouveaux ou modifies d'un dossier. True si tout le dossier est lu."""
        with os.scandir(d.path) as entries:
            files = sorted((e.name, e.stat(follow_symlinks=False)) for e in entries
                           if e.name.endswith(d.extension) and not e.name.startswith("_")
                           and e.is_file(follow_symlinks=False))
        cursors = {r["path"]: r for r in conn.execute("SELECT path,size,mtime_ns,offset,complete FROM sources "
                                                      "WHERE dir=?", (d.rel,))}
        if d.extension == ".jsonl" and self._reimported(conn, d, cursors.pop(f"{d.rel}/{REIMPORT_MARKER}", None)):
            cursors = {}
        names = {f"{d.rel}/{name}" for name, _ in files}
        gone = [(p,) for p in cursors if p not in names]
        if gone:
            conn.executemany("DELETE FROM sources WHERE path=?", gone)
        sid = session_key(d.client, d.skey)
        delta, pending, complete = SessionDelta(d.client, d.skey), 0, True
        for name, stat in files:
            key = f"{d.rel}/{name}"
            cursor = cursors.get(key)
            if cursor and cursor["complete"] and cursor["size"] == stat.st_size and cursor["mtime_ns"] == stat.st_mtime_ns:
                continue
            if budget.spent():
                complete = False
                break
            try:
                offset, done = self._read_file(conn, os.path.join(d.path, name), d.extension, cursor, stat, sid,
                                               delta, budget)
            except FileNotFoundError:
                continue    # * compacte ou supprime depuis le listage : ses observations arrivent par le segment
            except OSError as exc:
                # ! Un fichier illisible (droits, verrou d'un antivirus) n'annule pas le lot du dossier : il est
                #   signale, garde sans nouveau curseur (relu au prochain passage) et les autres fichiers avancent.
                errors.append(f"{key} : {type(exc).__name__}: {exc}")
                complete = False
                continue
            conn.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?)",
                         (key, d.rel, stat.st_size, stat.st_mtime_ns, offset, int(done)))
            complete = complete and done
            pending += 1
            if pending >= BATCH_FILES:
                self._commit(conn, sid, delta, budget.counts)
                delta, pending = SessionDelta(d.client, d.skey), 0
        self._commit(conn, sid, delta, budget.counts)
        return complete

    def _reimported(self, conn: sqlite3.Connection, d: SessionDir, cursor: Any) -> bool:
        """Session relue par `agentwatch reimport` depuis la derniere lecture (marqueur nouveau ou change) : retiree de la
        base, curseurs de ses dossiers (segments et spool) oublies ; ses fichiers sont relus depuis le debut. Dans la
        transaction du dossier : un lot annule garde l'ancien etat et recommence au passage suivant."""
        try:
            st = os.stat(os.path.join(d.path, REIMPORT_MARKER))
        except OSError:
            return False
        if cursor is not None and cursor["size"] == st.st_size and cursor["mtime_ns"] == st.st_mtime_ns:
            return False
        drop_sessions(conn, [session_key(d.client, d.skey)])
        spool = f"spool/{d.client}/{d.skey}"
        conn.executemany("DELETE FROM sources WHERE dir=?", [(d.rel,), (spool,)])
        conn.execute("DELETE FROM dirs WHERE path=?", (spool,))
        conn.execute("INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?)",
                     (f"{d.rel}/{REIMPORT_MARKER}", d.rel, st.st_size, st.st_mtime_ns, 0, 1))
        return True

    def _commit(self, conn: sqlite3.Connection, sid: str, delta: SessionDelta, counts: dict[str, int]) -> None:
        if delta.count:
            self._merge_session(conn, sid, delta)
        conn.commit()
        # * Compte apres la validation : un lot annule (base verrouillee, dossier retire) n'a rien insere.
        counts["inserted"] += delta.count

    def _read_file(self, conn: sqlite3.Connection, path: str, extension: str, cursor: Any, stat: os.stat_result,
                   sid: str, delta: SessionDelta, budget: Budget) -> tuple[int, bool]:
        """(nouveau curseur, fichier lu en entier)."""
        budget.counts["files"] += 1
        if extension == ".json":
            return self._read_spool(conn, path, stat, sid, delta, budget.counts)
        return self._read_segment(conn, path, cursor, stat, sid, delta, budget)

    def _read_spool(self, conn: sqlite3.Connection, path: str, stat: os.stat_result, sid: str, delta: SessionDelta,
                    counts: dict[str, int]) -> tuple[int, bool]:
        # * Fichier ecrit atomiquement : complet ou absent. Illisible -> compte invalide, relu seulement s'il change.
        if stat.st_size > MAX_RECORD_BYTES:
            counts["invalid"] += 1
            return stat.st_size, True
        with open(path, "rb") as fh:
            # ! Taille lue bornee par la taille connue : read(8 Mio) allouerait 8 Mio a chaque petit fichier (2 ms).
            raw = fh.read(stat.st_size + 1)
        self._insert(conn, raw, sid, delta, counts)
        return len(raw), True

    def _read_segment(self, conn: sqlite3.Connection, path: str, cursor: Any, stat: os.stat_result, sid: str,
                      delta: SessionDelta, budget: Budget) -> tuple[int, bool]:
        offset = cursor["offset"] if cursor else 0
        with open(path, "rb") as fh:
            if offset and (offset > stat.st_size or not _ends_line(fh, offset)):
                offset = 0      # ? fichier remplace ou tronque : relu en entier, les doublons sont ignores
            fh.seek(offset)
            while not budget.spent():
                raw = fh.readline(MAX_RECORD_BYTES + 1)
                if not raw:
                    return offset, True
                if not raw.endswith(b"\n"):
                    if len(raw) > MAX_RECORD_BYTES:
                        budget.counts["invalid"] += 1
                        _skip_line(fh)
                        offset = fh.tell()
                        continue
                    if time.time_ns() - stat.st_mtime_ns < STALE_TAIL_NS:
                        return offset, False   # * ecriture en cours : la fin sera relue au prochain passage
                if raw.strip():
                    self._insert(conn, raw, sid, delta, budget.counts)
                offset = fh.tell()
        return offset, offset >= stat.st_size

    def _insert(self, conn: sqlite3.Connection, raw: bytes, sid: str, delta: SessionDelta, counts: dict[str, int]) -> None:
        counts["read"] += 1
        try:
            ev = json.loads(raw)
            if validate_event(ev) or not isinstance(ev["phase"], str):
                raise ValueError("observation invalide")
            eid = str(ev["event_id"])
            # * Doublon (compaction, fusion de segments, relecture) : reconnu avant la compression, le poste le plus cher.
            if conn.execute("SELECT 1 FROM events WHERE client=? AND event_id=?", (delta.client, eid)).fetchone():
                counts["duplicates"] += 1
                return
            ns = ev.get("received_time_ns")
            ns = ns if isinstance(ns, int) and not isinstance(ns, bool) and ns > 0 else 0
            cur = conn.execute("INSERT OR IGNORE INTO events(session,client,event_id,at_ns,phase,agent_id,call_id,data) "
                               "VALUES(?,?,?,?,?,?,?,?)",
                               (sid, delta.client, eid, ns, ev.get("phase"), _text(ev.get("agent_id")),
                                _text(ev.get("call_id")), compress_event(raw.strip())))
        except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError,
                sqlite3.InterfaceError, sqlite3.ProgrammingError):
            # ! Une valeur que SQLite ne sait pas lier rend l'observation invalide, pas le dossier : sinon tout le lot
            #   serait annule a chaque passage, pour toujours.
            counts["invalid"] += 1
            return
        if cur.rowcount:
            delta.add(ev, ns)
        else:
            counts["duplicates"] += 1

    def _merge_session(self, conn: sqlite3.Connection, sid: str, delta: SessionDelta) -> None:
        """Une mise a jour par lot lu : compteurs, bornes, nouvelle revision, projet si mieux etabli."""
        row = conn.execute("SELECT project_basis,project_ns FROM sessions WHERE id=?", (sid,)).fetchone()
        now = time.time_ns()
        if not row:
            conn.execute("INSERT INTO sessions(id,client,skey,native_id,first_ns,last_ns,event_count,revision,changed_ns) "
                         "VALUES(?,?,?,?,?,?,?,?,?)", (sid, delta.client, delta.skey, delta.native, delta.first,
                                                        delta.last, delta.count, delta.count, now))
            row = {"project_basis": -1, "project_ns": None}
        else:
            # * Une nouvelle revision efface l'erreur d'analyse : elle est retentee sans attendre le delai.
            conn.execute("UPDATE sessions SET event_count=event_count+?,revision=revision+?,changed_ns=?,"
                         "first_ns=CASE WHEN first_ns IS NULL OR ?<first_ns THEN ? ELSE first_ns END,"
                         "last_ns=CASE WHEN last_ns IS NULL OR ?>last_ns THEN ? ELSE last_ns END,"
                         "native_id=COALESCE(native_id,?),error=NULL,attempts=0,retry_ns=0 WHERE id=?",
                         (delta.count, delta.count, now, delta.first, delta.first, delta.last, delta.last,
                          delta.native, sid))
        better = delta.basis > row["project_basis"] or (
            delta.basis == row["project_basis"] and delta.basis >= 0 and (delta.basis_ns or 0) < (row["project_ns"] or 0))
        if better:
            self._set_project(conn, sid, delta)

    def _set_project(self, conn: sqlite3.Connection, sid: str, delta: SessionDelta) -> None:
        normalized = normalize_project(delta.path, self.case_insensitive)
        key, path, name = normalized if normalized else (NO_PROJECT, None, None)
        conn.execute("UPDATE sessions SET project=?,project_path=?,project_name=?,project_basis=?,project_ns=? WHERE id=?",
                     (key, path, name, delta.basis, delta.basis_ns, sid))
        conn.execute("UPDATE calls SET project=? WHERE session=?", (key, sid))


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _ends_line(fh, offset: int) -> bool:
    """Le curseur suit bien une fin de ligne : sinon le fichier a ete remplace par un autre contenu."""
    fh.seek(offset - 1)
    return fh.read(1) == b"\n"


def _skip_line(fh) -> None:
    while True:
        chunk = fh.readline(MAX_RECORD_BYTES)
        if not chunk or chunk.endswith(b"\n"):
            return
