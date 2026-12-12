"""Stockage global de la console : une base SQLite sous <home>/console/, jamais dans un dossier observe.

# * Une seule base (WAL), schema versionne avec migrations. Toutes les sessions du store du collecteur y sont
#   copiees (dedoublonnees par event_id) puis analysees. Aucun registre de racines : le projet d'une session est
#   son dossier de travail normalise (project_dir, sinon cwd), "Sans projet" sinon.
# * Les observations copiees restent celles du store (deja masquees) ; elles sont compressees (zlib). Une session
#   disparue du store (prune, purge manuelle) disparait aussi de la base.
# ! Aucune ecriture dans <racine>/.agentwatch ni dans .git/info/exclude : tout l'etat vit sous <home>/console/.
# ? L'ancien historique par racine (<racine>/.agentwatch/history.sqlite3 et la registry ~/.agentwatch-console) n'est
#   pas relu : ses observations sont des copies du store, relu en entier ici. Les changements de fichiers vus par
#   l'ancienne carte, les avis et conversations enregistres par racine ne sont pas repris ; ces dossiers peuvent etre
#   supprimes a la main.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

SCHEMA_VERSION = 4
NO_PROJECT = "sans-projet"
NO_PROJECT_NAME = "Sans projet"
FAILED_STATUSES = ("error", "timeout", "denied", "failure")
# * Phases des evenements d'appel (correlate) ; toute autre phase est un marqueur de session.
CALL_PHASES = ("start", "end", "failure", "observation")
# * Attente du verrou d'ecriture (s) : une requete de l'interface echoue au-dela de BUSY_WAIT_S ; les ecrivains de fond
#   (lecteur du store, boucles d'analyse) attendent BACKGROUND_WAIT_S, sans jamais bloquer une lecture (WAL).
# ! La premiere publication d'une session de 13 000 appels (430e9532) tient le verrou 8 a 20 s sur un Raspberry Pi
#   charge : au-dela de 15 s, le lecteur et l'autre boucle d'analyse echouaient en « database is locked » (lot relu,
#   analyse perdue puis retentee, erreur affichee dans la sante).
BUSY_WAIT_S = 15.0
BACKGROUND_WAIT_S = 120.0


def _redate_sessions(conn: sqlite3.Connection) -> None:
    """Schema 4 : premiere et derniere heure de chaque session recalculees depuis ses evenements, avec la regle du
    lecteur (`ingest.dates_session`) : les reglages de fil appliques apres coup et les totaux de fil Codex ne datent
    plus la session (tri, filtre de periode, session « en direct »).

    # * Cout borne : les evenements sont lus depuis chaque bout de la session (index par heure) jusqu'au premier qui
    #   date une activite ; quelques decodages par session, sauf pour une session faite d'imports dates du moment de
    #   l'import (lue en entier une fois, sans aucune heure).
    # * Debut deplace : la session est remise en file (le debut d'une analyse bornee vient de la base).
    """
    from .ingest import dates_session       # * import tardif : ingest depend de ce module

    def bound(sid: str, order: str) -> int | None:
        for at_ns, blob in conn.execute(f"SELECT at_ns,data FROM events WHERE session=? AND at_ns>0 "
                                        f"ORDER BY at_ns {order},id {order}", (sid,)):
            try:
                ev = json.loads(zlib.decompress(blob))
            except (zlib.error, ValueError):
                continue
            if isinstance(ev, dict) and dates_session(ev):
                return at_ns
        return None

    for sid, old_first, old_last in conn.execute("SELECT id,first_ns,last_ns FROM sessions").fetchall():
        first = bound(sid, "ASC")
        last = bound(sid, "DESC") if first is not None else None
        if (first, last) != (old_first, old_last):
            requeue = ",analysed_revision=-1" if first != old_first else ""
            conn.execute(f"UPDATE sessions SET first_ns=?,last_ns=?{requeue} WHERE id=?", (first, last, sid))


# * Migrations ordonnees : (version, script SQL ou fonction appelee dans la transaction de migration). Une base plus
#   recente que ce code est refusee, jamais reecrite.
MIGRATIONS: tuple[tuple[int, str | Callable[[sqlite3.Connection], None]], ...] = ((1, """
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS dirs(path TEXT PRIMARY KEY, mtime_ns INTEGER);
    CREATE TABLE IF NOT EXISTS sources(
        path TEXT PRIMARY KEY, dir TEXT NOT NULL, size INTEGER, mtime_ns INTEGER, offset INTEGER,
        complete INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS sources_dir ON sources(dir);
    CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY, session TEXT NOT NULL, client TEXT NOT NULL, event_id TEXT NOT NULL,
        at_ns INTEGER NOT NULL, phase TEXT, agent_id TEXT, call_id TEXT, data BLOB NOT NULL,
        UNIQUE(client, event_id));
    CREATE INDEX IF NOT EXISTS events_session ON events(session, at_ns, id);
    CREATE TABLE IF NOT EXISTS sessions(
        id TEXT PRIMARY KEY, client TEXT NOT NULL, skey TEXT NOT NULL, native_id TEXT,
        project TEXT NOT NULL DEFAULT 'sans-projet', project_path TEXT, project_name TEXT,
        project_basis INTEGER DEFAULT -1, project_ns INTEGER,
        label TEXT, first_ns INTEGER, last_ns INTEGER, event_count INTEGER DEFAULT 0,
        revision INTEGER DEFAULT 0, changed_ns INTEGER DEFAULT 0,
        analysed_revision INTEGER DEFAULT -1, analysed_ns INTEGER DEFAULT 0, analysis_ms INTEGER,
        error TEXT, attempts INTEGER DEFAULT 0, retry_ns INTEGER DEFAULT 0,
        start_ms INTEGER, end_ms INTEGER, models TEXT, calls INTEGER, agents INTEGER, errors INTEGER,
        requests INTEGER, uncached_input INTEGER, cached_input INTEGER, cache_write INTEGER,
        output_tokens INTEGER, total_tokens INTEGER, cost_usd REAL, tokens_source TEXT,
        savings_low INTEGER, savings_high INTEGER, sections TEXT, report BLOB);
    CREATE INDEX IF NOT EXISTS sessions_time ON sessions(last_ns DESC);
    CREATE INDEX IF NOT EXISTS sessions_project ON sessions(project, last_ns DESC);
    CREATE TABLE IF NOT EXISTS agents(
        session TEXT NOT NULL, agent_id TEXT NOT NULL, parent_id TEXT, label TEXT, agent_type TEXT, model TEXT,
        calls INTEGER, first_ms INTEGER, last_ms INTEGER, data TEXT, PRIMARY KEY(session, agent_id));
    CREATE TABLE IF NOT EXISTS calls(
        id TEXT PRIMARY KEY, session TEXT NOT NULL, project TEXT NOT NULL, client TEXT, seq INTEGER,
        at_ms INTEGER NOT NULL, end_ms INTEGER, duration_ms INTEGER, agent_id TEXT, model TEXT,
        tool TEXT, category TEXT, mcp TEXT, mcp_tool TEXT, status TEXT, output_bytes INTEGER,
        tokens INTEGER, duration_reliable INTEGER DEFAULT 1, timeline_reliable INTEGER DEFAULT 1, data TEXT);
    CREATE INDEX IF NOT EXISTS calls_time ON calls(at_ms DESC, id);
    CREATE INDEX IF NOT EXISTS calls_session ON calls(session, at_ms);
    CREATE INDEX IF NOT EXISTS calls_project ON calls(project, at_ms);
    CREATE INDEX IF NOT EXISTS calls_mcp ON calls(mcp, at_ms);
    CREATE TABLE IF NOT EXISTS requests(
        session TEXT NOT NULL, seq INTEGER NOT NULL, agent_id TEXT, model TEXT, at_ms INTEGER, latency_ms INTEGER,
        input_tokens INTEGER, cached_input INTEGER, cache_write INTEGER, output_tokens INTEGER, response_id TEXT,
        PRIMARY KEY(session, seq));
    CREATE INDEX IF NOT EXISTS requests_time ON requests(at_ms);
    CREATE TABLE IF NOT EXISTS mcp_stats(
        session TEXT NOT NULL, server TEXT NOT NULL, tool TEXT NOT NULL, data TEXT, PRIMARY KEY(session, server, tool));
    CREATE TABLE IF NOT EXISTS findings(
        session TEXT NOT NULL, id TEXT NOT NULL, rule_id TEXT, kind TEXT, confidence TEXT, title TEXT,
        savings_low INTEGER, savings_high INTEGER, data TEXT, PRIMARY KEY(session, id));
    CREATE INDEX IF NOT EXISTS findings_savings ON findings(savings_high DESC);
    CREATE TABLE IF NOT EXISTS shapes(session TEXT PRIMARY KEY, data TEXT);
    CREATE TABLE IF NOT EXISTS aggregates(
        name TEXT NOT NULL, scope TEXT NOT NULL, generation INTEGER, computed_ns INTEGER, duration_ms INTEGER,
        data BLOB, error TEXT, PRIMARY KEY(name, scope));
    CREATE TABLE IF NOT EXISTS changes(project TEXT NOT NULL, path TEXT, at_ns INTEGER, UNIQUE(project, path, at_ns));
    CREATE INDEX IF NOT EXISTS changes_time ON changes(project, at_ns DESC);
    CREATE TABLE IF NOT EXISTS change_cursor(project TEXT PRIMARY KEY, offset INTEGER, signature TEXT);
    CREATE TABLE IF NOT EXISTS conversations(id TEXT PRIMARY KEY, project TEXT NOT NULL, title TEXT, created_ns INTEGER);
    CREATE TABLE IF NOT EXISTS messages(
        id TEXT PRIMARY KEY, conversation TEXT, role TEXT, provider TEXT, model TEXT, content TEXT DEFAULT '',
        status TEXT, created_ns INTEGER, context TEXT, digest TEXT, error TEXT, usage TEXT);
    CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation, created_ns);
    CREATE TABLE IF NOT EXISTS contexts(
        id TEXT PRIMARY KEY, project TEXT NOT NULL, created_ns INTEGER, digest TEXT, data TEXT, options TEXT);
    CREATE TABLE IF NOT EXISTS outputs(
        call TEXT PRIMARY KEY, text TEXT, complete INTEGER, source TEXT, captured_ns INTEGER, limit_chars INTEGER);
"""), (2, """
    -- * Sections d'une session (tokens, timing, arbre d'agents, portee), compressees : la page d'une session ne
    --   decompresse jamais le rapport complet (plusieurs Mo pour 3 000 appels).
    CREATE TABLE IF NOT EXISTS session_sections(session TEXT NOT NULL, name TEXT NOT NULL, data BLOB,
        PRIMARY KEY(session, name));
    -- * Intervalles du Gantt (appels et requetes), en nanosecondes : une fenetre de temps est une requete indexee.
    CREATE TABLE IF NOT EXISTS lanes(session TEXT NOT NULL, id TEXT NOT NULL, start_ns INTEGER, end_ns INTEGER,
        agent_id TEXT, kind TEXT, data TEXT, PRIMARY KEY(session, id));
    CREATE INDEX IF NOT EXISTS lanes_time ON lanes(session, start_ns);
    -- * Ventilation des tokens par dimension (famille, serveur MCP, outil, modele, agent, sortie) pour les vues
    --   multi-sessions : sommes SQL, sans relire les sections.
    CREATE TABLE IF NOT EXISTS token_rows(session TEXT NOT NULL, dim TEXT NOT NULL, key TEXT NOT NULL,
        calls INTEGER, requests INTEGER, tokens_added INTEGER, tokens_reread INTEGER, uncached_input INTEGER,
        cached_input INTEGER, cache_write INTEGER, output INTEGER, cost_usd REAL, data TEXT,
        PRIMARY KEY(session, dim, key));
    CREATE INDEX IF NOT EXISTS token_rows_dim ON token_rows(dim, key);
    -- * Signalement complet (scenarios de remplacement : jusqu'a quelques Mo) ; findings.data en garde un resume.
    CREATE TABLE IF NOT EXISTS finding_details(session TEXT NOT NULL, id TEXT NOT NULL, data BLOB,
        PRIMARY KEY(session, id));
    CREATE INDEX IF NOT EXISTS sessions_client ON sessions(client, last_ns DESC);
"""), (3, """
    -- * Demandes de reanalyse (Recalculer, avis sur un signalement) : compteur par session. Une analyse publiee
    --   pendant qu'une demande arrive laisse la session en attente au lieu d'effacer la demande.
    CREATE TABLE IF NOT EXISTS reanalysis(session TEXT PRIMARY KEY, seq INTEGER NOT NULL DEFAULT 0);
"""), (4, _redate_sessions))


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


# * Au-dela de ce nombre d'elements, une liste ou un objet est ecrit element par element (json_parts).
SPLIT_ITEMS = 100
PACK_CHUNK = 1 << 16


def json_parts(value: Any, level: int = 0) -> Iterator[str]:
    """Le texte de encode(value), par morceaux : objets des deux premiers niveaux et grands conteneurs decoupes, le
    reste encode d'un bloc. Le JSON complet d'un rapport (66 Mo pour 12 000 appels) n'est jamais tenu en memoire."""
    if isinstance(value, dict) and (level < 2 or len(value) > SPLIT_ITEMS) and all(isinstance(k, str) for k in value):
        yield "{"
        for index, (key, item) in enumerate(value.items()):
            yield ("," if index else "") + encode(key) + ":"
            yield from json_parts(item, level + 1)
        yield "}"
    elif isinstance(value, (list, tuple)) and len(value) > SPLIT_ITEMS:
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ","
            yield from json_parts(item, level + 1)
        yield "]"
    else:
        yield encode(value)


def pack(value: Any) -> bytes:
    """JSON compresse (rapports, agregats) : un rapport de 3 000 appels tient en quelques centaines de Ko.
    # ! Compression au fil de l'ecriture : encoder d'un bloc le rapport d'une session de 12 000 appels faisait monter
    #   l'analyse de 557 a 870 Mo (texte de 66 Mo, ses octets UTF-8, puis la compression)."""
    packer = zlib.compressobj(6)
    out: list[bytes] = []
    pending: list[str] = []
    size = 0
    for part in json_parts(value):
        pending.append(part)
        size += len(part)
        if size >= PACK_CHUNK:
            out.append(packer.compress("".join(pending).encode("utf-8")))
            pending, size = [], 0
    out.append(packer.compress("".join(pending).encode("utf-8")))
    out.append(packer.flush())
    return b"".join(out)


def unpack(blob: bytes | None) -> Any:
    return json.loads(zlib.decompress(blob)) if blob else None


def unpacked_chunks(blob: bytes, size: int = PACK_CHUNK) -> Iterator[bytes]:
    """Texte JSON d'un blob pack(), par morceaux : memoire constante, sans jamais le decoder."""
    inflater = zlib.decompressobj()
    view = memoryview(blob)
    for start in range(0, len(blob), size):
        data: Any = view[start:start + size]
        while data:
            chunk = inflater.decompress(data, size)    # * sortie bornee : un rapport se compresse environ 10 fois
            if chunk:
                yield chunk
            data = inflater.unconsumed_tail
    tail = inflater.flush()
    if tail:
        yield tail


def compress_event(raw: bytes) -> bytes:
    """Observation lue (deja masquee par la collecte) -> zlib. Fenetre de 4 Ko et memoire reduite : meme taux sur
    des lignes de quelques Ko, initialisation deux fois plus rapide ; zlib.decompress lit ce format tel quel."""
    packer = zlib.compressobj(6, zlib.DEFLATED, 12, 5)
    return packer.compress(raw) + packer.flush()


# * Chaines plus courtes que cela partagees entre les observations d'une meme lecture (decode_event, `shared`).
SHARED_STR = 200


def decode_event(blob: bytes, shared: dict[str, str] | None = None) -> dict[str, Any]:
    """Observation copiee du store : JSON compresse tel qu'il a ete lu (deja masque par la collecte).

    # * Memoire d'une analyse : les champs (jeu fixe) sont partages (sys.intern) et, avec `shared` (un dictionnaire
    #   par lecture), les valeurs courtes identiques aussi (client, session, dossier, outil, modele...). Les 46 000
    #   observations d'une session de 12 000 appels passent de 371 a 237 Mo en memoire.
    """
    data = json.loads(zlib.decompress(blob))
    if not isinstance(data, dict):
        return data
    if shared is None:
        return {sys.intern(k): v for k, v in data.items()}
    return {sys.intern(k): shared.setdefault(v, v) if isinstance(v, str) and len(v) < SHARED_STR else v
            for k, v in data.items()}


# * Cle d'appel d'un evenement d'appel dans la base : son call_id, sinon l'evenement seul (aucun appariement possible).
_CALL_KEY = "COALESCE(NULLIF(call_id,''),'#'||id)"
# * Agent d'un evenement dans la base, ecrit comme l'analyse l'ecrit (`agent_id or "main"`).
_AGENT_KEY = "COALESCE(NULLIF(agent_id,''),'main')"
_END_PHASES = ("end", "failure")


def _inherited(ev: Any) -> bool:
    """Evenement illisible, ou rejoue depuis le fil parent (enfant fourche) : l'analyse complete l'ecarte aussi."""
    if not isinstance(ev, dict):
        return True
    evidence = ev.get("evidence")
    return isinstance(evidence, dict) and evidence.get("inherited_from_parent") is True


def _decoded(conn: sqlite3.Connection, ids: list[int]) -> Iterator[tuple[int, Any]]:
    """(id, observation) des evenements `ids`, dans l'ordre de la session, decodes un par un (memoire constante)."""
    for rid, blob in conn.execute("SELECT id,data FROM events WHERE id IN (SELECT value FROM json_each(?)) "
                                  "ORDER BY at_ns,id", (encode(ids),)):
        try:
            yield rid, json.loads(zlib.decompress(blob))
        except (zlib.error, ValueError):
            yield rid, None


def _outside_totals(conn: sqlite3.Connection, sid: str, groups: list[sqlite3.Row],
                    cfg: dict[str, Any] | None) -> dict[str, int]:
    """Totaux des appels laisses hors de la fenetre d'une analyse bornee, comptes comme l'analyse complete les compte :
    un appel par agent et call_id, evenements herites du fil parent exclus, statut de la premiere fin, ouvert sans fin.

    # * Cout borne : une fin decodee par appel ; tous les evenements des seuls appels sans fin (rares).
    # ! Fin ou non decidee par agent et call_id, jamais par call_id seul : un sous-agent Codex fourche rejoue le debut
    #   du spawn_agent de son parent sous son propre agent_id, sans fin ni marque d'heritage. L'analyse complete en
    #   fait un appel ouvert distinct ; la fin du parent marquait tout le call_id comme termine et la copie n'etait
    #   jamais lue (01a1606e borne a 1 500 : 1 169 appels et 0 ouvert au lieu de 1 170 et 1).
    # ! Un echec shell peut etre requalifie a l'analyse (code 1 d'une recherche sans correspondance : `intent`) : les
    #   fins en echec passent par la meme correlation que la fenetre (`build_session`), sinon les erreurs hors fenetre
    #   etaient surcomptees (430e9532 : 349 au lieu de 343).
    """
    phases = ",".join("?" * len(CALL_PHASES))
    owner: dict[int, tuple[str, str]] = {}
    ends: list[int] = []
    others: list[int] = []
    for rid, agent, k, phase in conn.execute(
            f"SELECT id,{_AGENT_KEY},{_CALL_KEY},phase FROM events WHERE session=? AND phase IN ({phases}) AND "
            f"{_CALL_KEY} IN (SELECT value FROM json_each(?))", (sid, *CALL_PHASES, encode([g["k"] for g in groups]))):
        owner[rid] = (agent, k)
        (ends if phase in _END_PHASES else others).append(rid)
    status: dict[tuple[str, str], str] = {}
    failed: list[dict[str, Any]] = []
    for rid, ev in _decoded(conn, ends):
        key = owner[rid]
        if key in status or _inherited(ev):
            continue
        status[key] = ev.get("status") or "unknown"
        if status[key] in FAILED_STATUSES:
            failed.append(ev)
    # * Appel sans fin retenue (aucune, ou seulement des fins heritees) : ouvert s'il a un evenement propre.
    opened: set[tuple[str, str]] = set()
    for rid, ev in _decoded(conn, [rid for rid in others if owner[rid] not in status]):
        if owner[rid] not in opened and not _inherited(ev):
            opened.add(owner[rid])
    errors = 0
    if failed:
        from agentwatch.core.correlate import build_session      # * import tardif : la base n'en depend pas sinon
        errors = sum(1 for c in build_session(failed, cfg or {}).calls if c.status in FAILED_STATUSES)
    return {"calls": len(status) + len(opened), "errors": errors, "open": len(opened),
            "events": sum(g["n"] for g in groups)}


def bump_generation(conn: sqlite3.Connection) -> None:
    """Les resultats publies ont change : les agregats multi-sessions sont a recalculer."""
    conn.execute("INSERT INTO meta VALUES('analysis_generation','1') "
                 "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")


SESSION_TABLES = ("events", "calls", "agents", "requests", "mcp_stats", "findings", "shapes", "session_sections",
                  "lanes", "token_rows", "finding_details", "reanalysis")


def drop_sessions(conn: sqlite3.Connection, sids: list[str]) -> None:
    """Retire de la base des sessions disparues du store (prune, purge manuelle) et tout ce qui en derive.

    # ? Les conversations du chat (messages.context) gardent le contexte joint a chaque message, y compris des
    #   extraits de sessions retirees ensuite : ce sont des echanges de l'utilisateur, jamais effaces ici. Les
    #   contextes prepares sans message expirent seuls (chat.prune_contexts).
    """
    if not sids:
        return
    keys = [(sid,) for sid in sids]
    conn.executemany("DELETE FROM outputs WHERE call IN (SELECT id FROM calls WHERE session=?)", keys)
    for table in SESSION_TABLES:
        conn.executemany(f"DELETE FROM {table} WHERE session=?", keys)
    conn.executemany("DELETE FROM sessions WHERE id=?", keys)
    bump_generation(conn)


def request_reanalysis(conn: sqlite3.Connection, sids: list[str], *, now: bool = False) -> None:
    """Sessions a reanalyser a la demande de l'utilisateur : en attente, et leur compteur de demandes avance (une
    analyse deja en cours ne l'effacera pas a sa publication). `now` : hors debounce (Recalculer)."""
    keys = [(sid,) for sid in sids]
    conn.executemany("INSERT INTO reanalysis(session,seq) VALUES(?,1) ON CONFLICT(session) DO UPDATE SET seq=seq+1",
                     keys)
    extra = ",analysed_ns=0,error=NULL,retry_ns=0" if now else ""
    conn.executemany(f"UPDATE sessions SET analysed_revision=-1{extra} WHERE id=?", keys)


def identity(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def canonical(value: str | Path) -> str:
    return os.path.normcase(str(Path(value).expanduser().resolve()))


def within(value: str | Path, root: str | Path) -> bool:
    try:
        return os.path.commonpath([canonical(value), canonical(root)]) == canonical(root)
    except (ValueError, OSError):
        return False


def session_key(client: str, skey: str) -> str:
    """Identifiant console d'une session : (client, dossier de session du store)."""
    return identity(client + "\0" + skey)


def normalize_project(raw: Any, case_insensitive: bool = os.name == "nt") -> tuple[str, str, str] | None:
    """Dossier de travail -> (cle, chemin affiche, nom). None si la valeur n'est pas un chemin de dossier.

    # * La collecte masque le dossier utilisateur par "~" ; un chemin absolu sous ce dossier est ramene a la meme
    #   ecriture pour que hooks et imports d'une meme racine tombent dans le meme projet.
    """
    if not isinstance(raw, str) or not raw.strip() or raw.startswith(("mcp:", "http:", "https:")):
        return None
    text = raw.strip().replace("\\", "/")
    home = str(Path.home()).replace("\\", "/").rstrip("/")
    lowered, home_cmp = (text.casefold(), home.casefold()) if case_insensitive else (text, home)
    if lowered == home_cmp or lowered.startswith(home_cmp + "/"):
        text = "~" + text[len(home):]
    while "//" in text[1:]:
        text = text[0] + text[1:].replace("//", "/")
    if len(text) > 1 and text.endswith("/") and not text.endswith(":/"):
        text = text.rstrip("/")
    if not (text.startswith(("~", "/")) or (len(text) > 1 and text[1] == ":")):
        return None
    name = text.rsplit("/", 1)[-1] or text
    return identity("project\0" + (text.casefold() if case_insensitive else text)), text, name


def local_path(display: str | None) -> Path | None:
    """Chemin affiche ("~/...") -> dossier local existant, sinon None (lecture seule, aucune creation)."""
    if not display:
        return None
    try:
        path = Path.home() / display[2:] if display.startswith("~/") else Path.home() if display == "~" else Path(display)
        path = path.resolve()
        return path if path.is_dir() else None
    except (OSError, ValueError, RuntimeError):
        return None


@contextmanager
def console_lock(state: Path):
    """Un seul proprietaire des curseurs de lecture ; liberation automatique meme apres un crash."""
    state.mkdir(parents=True, exist_ok=True)
    with (state / "console.lock").open("a+b") as lock:
        if lock.seek(0, os.SEEK_END) == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Une console utilise deja ce dossier d'etat.") from None
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def console_lock_held(state: Path) -> bool:
    """Une console tient-elle ce dossier d'etat (jusqu'a la fin de son arret) ? Essai de prise aussitot rendu ; ne cree
    rien quand aucune console n'y a jamais tourne."""
    if not (Path(state) / "console.lock").is_file():
        return False
    try:
        with console_lock(Path(state)):
            return False
    except ValueError:
        return True
    except OSError:
        return False


class ConsoleDB:
    """Base globale de la console. Une connexion par operation : sure entre threads, WAL pour les lectures."""

    def __init__(self, state_dir: str | os.PathLike[str]):
        # * Convention : state_dir = <home>/console ; `home` (le dossier AgentWatch) porte config, cles et retours.
        self.state_dir = Path(state_dir)
        self.home = self.state_dir.parent
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "console.sqlite3"
        if self.path.is_symlink():
            raise ValueError("La base de la console ne doit pas etre un lien symbolique.")
        self.migrate()

    @contextmanager
    def connect(self, background: bool = False) -> Iterator[sqlite3.Connection]:
        """Connexion d'une operation. `background` : ecrivain de fond, qui attend plus longtemps le verrou d'ecriture
        (BACKGROUND_WAIT_S) qu'une requete de l'interface (BUSY_WAIT_S)."""
        # ! Transaction d'ecriture ouverte en IMMEDIATE : le verrou est pris d'emblee, en attendant son tour. En mode
        #   differe, une lecture faite dans la transaction avant la premiere ecriture (executemany vide, SELECT)
        #   echoue aussitot en "database is locked" quand le lecteur et l'analyse ecrivent en meme temps.
        wait = BACKGROUND_WAIT_S if background else BUSY_WAIT_S
        conn = sqlite3.connect(self.path, timeout=wait, isolation_level="IMMEDIATE")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={int(wait * 1000)}")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def migrate(self) -> int:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            current = int(row[0]) if row else 0
            if current > SCHEMA_VERSION:
                raise ValueError(f"Base de console en version {current}, plus recente que ce code ({SCHEMA_VERSION}). "
                                 "Mettez AgentWatch a jour ; la base n'est pas modifiee.")
            for version, script in MIGRATIONS:
                if version > current:
                    # * Schema et numero de version dans la meme transaction : une migration interrompue est rejouee.
                    if callable(script):
                        conn.execute("BEGIN IMMEDIATE")
                        script(conn)
                        conn.execute("INSERT OR REPLACE INTO meta VALUES('schema_version',?)", (str(version),))
                        conn.commit()
                    else:
                        conn.executescript(f"BEGIN;{script}INSERT OR REPLACE INTO meta VALUES('schema_version',"
                                           f"'{version}');COMMIT;")
                    current = version
        return current

    # ------------------------------------------------------------------ meta
    def meta(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def generation(self) -> int:
        """Compteur incremente a chaque analyse publiee : les agregats en dependent."""
        return int(self.meta("analysis_generation", "0") or 0)

    def reanalysis_seq(self, sid: str) -> int:
        """Nombre de reanalyses demandees pour une session (request_reanalysis)."""
        with self.connect() as conn:
            row = conn.execute("SELECT seq FROM reanalysis WHERE session=?", (sid,)).fetchone()
        return row[0] if row else 0

    # ------------------------------------------------------------------ sessions
    def session_events(self, sid: str, limit: int | None = None, outside: dict[str, int] | None = None,
                       cfg: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], int, str]:
        """(evenements, revision, client), dans l'ordre. Au-dela de `limit` evenements, l'analyse d'une session geante
        reste bornee : tous les marqueurs (debut de session, releves de tokens, inventaires, tours, compactions) et
        les appels les plus recents, chacun ENTIER (au moins la moitie de `limit` evenements d'appel).

        `outside` : dictionnaire de l'appelant, rempli des totaux des appels laisses hors de la fenetre (`calls`,
        `errors`, `open`, `events`), comptes comme l'analyse complete les compterait (`cfg` : configuration de
        l'analyse, pour requalifier les echecs shell) ; vide si rien n'est coupe.

        # ! Garder seulement les evenements les plus recents perdait le debut de session et les premiers releves de
        #   tokens : debut, duree et totaux de la session etaient faux.
        # ! La coupe se fait par appel (tous les evenements d'un meme call_id : debut, fin, observations), jamais par
        #   evenement. Couper entre le debut et la fin d'un appel fabriquait des appels ouverts fantomes (fins et
        #   releves orphelins) : 430e9532 (54 301 evenements) donnait 11 835 appels, 308 erreurs et 15 ouverts au lieu
        #   de 13 266, 343 et 3.
        """
        with self.connect() as conn:
            meta = conn.execute("SELECT revision,client,event_count FROM sessions WHERE id=?", (sid,)).fetchone()
            if not meta:
                raise KeyError("Session inconnue.")
            if not limit or (meta["event_count"] or 0) <= limit:
                rows = conn.execute("SELECT data FROM events WHERE session=? ORDER BY at_ns,id", (sid,)).fetchall()
            else:
                phases = ",".join("?" * len(CALL_PHASES))
                markers = conn.execute(f"SELECT at_ns,id,data FROM events WHERE session=? AND "
                                       f"COALESCE(phase,'') NOT IN ({phases})", (sid, *CALL_PHASES)).fetchall()
                room = max(limit - len(markers), limit // 2)
                # * Un appel = ses evenements de meme call_id (un evenement sans call_id est seul) ; le plus recent
                #   d'apres son premier evenement. Les appels entrent entiers, du plus recent au plus ancien.
                groups = conn.execute(f"SELECT {_CALL_KEY} k,MIN(at_ns) first,COUNT(*) n FROM events "
                                      f"WHERE session=? AND phase IN ({phases}) GROUP BY k ORDER BY first DESC,k DESC",
                                      (sid, *CALL_PHASES)).fetchall()
                used = cut = 0
                for cut, g in enumerate(groups):
                    if used + g["n"] > room:
                        break
                    used += g["n"]
                else:
                    cut = len(groups)
                kept = encode([g["k"] for g in groups[:cut]])
                calls = conn.execute(f"SELECT at_ns,id,data FROM events WHERE session=? AND phase IN ({phases}) AND "
                                     f"{_CALL_KEY} IN (SELECT value FROM json_each(?))",
                                     (sid, *CALL_PHASES, kept)).fetchall()
                rows = [(r[2],) for r in sorted([*markers, *calls], key=lambda r: (r[0], r[1]))]
                if outside is not None and cut < len(groups):
                    outside.update(_outside_totals(conn, sid, groups[cut:], cfg))
        shared: dict[str, str] = {}
        return [decode_event(r[0], shared) for r in rows], meta[0], meta[1]

    def report(self, sid: str, project: str | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT report,error,revision,analysed_revision,project FROM sessions WHERE id=?",
                               (sid,)).fetchone()
        if not row or (project is not None and row["project"] != project):
            raise KeyError("Session inconnue.")
        return {"report": unpack(row["report"]) or {}, "error": row["error"], "revision": row["revision"],
                "analysed_revision": row["analysed_revision"], "pending": row["revision"] != row["analysed_revision"]}

    def report_blob(self, sid: str, project: str | None = None) -> bytes | None:
        """Rapport stocke tel quel (JSON compresse), sans le decompresser : telechargement en flux."""
        with self.connect() as conn:
            row = conn.execute("SELECT report,project FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row or (project is not None and row["project"] != project):
            raise KeyError("Session inconnue.")
        return row["report"]

    def projects(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT project id,MAX(project_path) path,MAX(project_name) name,COUNT(*) sessions,"
                "COALESCE(SUM(event_count),0) events,COALESCE(SUM(calls),0) calls,COALESCE(SUM(errors),0) failures,"
                "MAX(last_ns) last_ns,SUM(revision!=analysed_revision) pending_analysis,"
                "COALESCE(SUM(analysed_revision),0) analysis_revision FROM sessions GROUP BY project "
                "ORDER BY MAX(last_ns) DESC").fetchall()
        return [project_row(dict(r)) for r in rows]

    def project(self, key: str) -> Project:
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(project_path),MAX(project_name) FROM sessions WHERE project=?",
                               (key,)).fetchone()
        if key != NO_PROJECT and (not row or row[0] is None):
            raise KeyError("Projet inconnu.")
        return Project(self, key, row[0] if row else None, (row[1] if row else None) or NO_PROJECT_NAME)


def project_row(row: dict[str, Any]) -> dict[str, Any]:
    """Ligne de projet derive, aux noms de champs attendus par l'interface."""
    if row["id"] == NO_PROJECT:
        row.update(path=None, name=NO_PROJECT_NAME)
    row["root"] = row["path"]
    row["pending_analysis"] = row.get("pending_analysis") or 0
    return row


class Project:
    """Perimetre d'un projet derive (dossier de travail de ses sessions), adosse a la base globale.

    # * `home` est un dossier propre a la console (<home>/console/projects/<cle>) : etat de la carte, instantanes.
    #   `root` est le dossier local du projet s'il existe, en lecture seule ; None pour "Sans projet".
    """

    def __init__(self, store: ConsoleDB, key: str, path: str | None, name: str):
        self.store, self.id, self.path, self.name = store, key, path, name
        self.root = local_path(path) if key != NO_PROJECT else None
        self.home = store.state_dir / "projects" / key

    def db(self):
        return self.store.connect()

    def info(self) -> dict[str, Any]:
        with self.db() as db:
            s = db.execute("SELECT COUNT(*) n,COALESCE(SUM(event_count),0) events,MAX(last_ns) last_ns,"
                           "COALESCE(SUM(analysed_revision),0) analysis_revision,"
                           "SUM(revision!=analysed_revision) pending FROM sessions WHERE project=?", (self.id,)).fetchone()
            c = db.execute("SELECT COUNT(*) n,SUM(status IN ('error','timeout','denied','failure')) failures,"
                           "COUNT(DISTINCT mcp) mcp FROM calls WHERE project=?", (self.id,)).fetchone()
        return {"id": self.id, "name": self.name, "root": self.path, "local_root": str(self.root) if self.root else None,
                "storage": str(self.store.path), "sessions": s["n"], "events": s["events"], "last_ns": s["last_ns"],
                "calls": c["n"], "failures": c["failures"] or 0, "mcp_servers": c["mcp"],
                "pending_analysis": s["pending"] or 0, "analysis_revision": s["analysis_revision"]}

    def report(self, sid: str) -> dict[str, Any]:
        return self.store.report(sid, self.id)

    def call(self, cid: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """(appel, observations sources) d'un appel de ce projet ; KeyError s'il appartient a un autre projet."""
        with self.db() as db:
            row = db.execute("SELECT data FROM calls WHERE id=? AND project=?", (cid, self.id)).fetchone()
            if not row:
                raise KeyError("Appel inconnu dans ce projet.")
            call = json.loads(row[0])
            ids = call.get("event_ids") or []
            rows = db.execute("SELECT data FROM events WHERE session=? AND event_id IN (" + ",".join("?" for _ in ids)
                              + ")", [call["session"], *ids]).fetchall() if ids else []
        return call, [decode_event(r[0]) for r in rows]

    def conversations(self) -> list[dict[str, Any]]:
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT id,title,created_ns FROM conversations WHERE project=? "
                                                "ORDER BY created_ns DESC LIMIT 100", (self.id,))]

    def conversation(self, cid: str) -> list[dict[str, Any]]:
        with self.db() as db:
            if not db.execute("SELECT 1 FROM conversations WHERE id=? AND project=?", (cid, self.id)).fetchone():
                raise KeyError("Conversation inconnue dans ce projet.")
            return [dict(r) for r in db.execute("SELECT id,role,provider,model,content,status,created_ns,digest,error,usage "
                                               "FROM messages WHERE conversation=? ORDER BY created_ns,id", (cid,))]

    def new_conversation(self, title: str) -> str:
        cid = uuid.uuid4().hex
        with self.db() as db:
            db.execute("INSERT INTO conversations VALUES(?,?,?,?)", (cid, self.id, title[:120], time.time_ns()))
        return cid
