"""Serveur loopback de la console : lecture du store, analyses, agregats, API JSON, flux d'evenements, carte et chat.

# * Etat unique sous <home>/console/ (base SQLite, carte, instantanes) : la console n'ecrit jamais dans un dossier
#   de projet observe. Les projets sont deduits des sessions (dossier de travail), sans registre de racines.
# * Boucles de fond : lecture incrementale du store, analyse par session (debounce, priorite a la session
#   affichee ; une seconde boucle pour les petites sessions), agregats multi-sessions et cartes ouvertes,
#   evenements (sessions modifiees, sante). Le collecteur (contrat K1) tourne a cote s'il existe.
# * Carte AgentTrail : gardee, a la demande, pour le dossier local d'un projet. Elle observe le dossier sans rien y
#   ecrire (etat et journal sous <home>/console/projects/<cle>/map) ; sinon elle est refusee avec un message clair.
"""
from __future__ import annotations

import errno
import json
import os
import platform
import re
import secrets
import socket
import socketserver
import threading
import time
import urllib.error
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from agentwatch import __version__
from agentwatch.config import home_dir, load_config
from agentwatch.reports.markdown import render_markdown
from . import api
from .aggregates import ALL, Aggregates
from .chat import ChatManager, prepare_context, providers, prune_contexts
from .ingest import Reader
from .maps import MapProcess, VENDOR, map_availability, map_model
from .storage import SCHEMA_VERSION, ConsoleDB, Project, console_lock, console_lock_held, encode, request_reanalysis, \
    unpacked_chunks
from .stream import CLOSED, HEARTBEAT_S, EventBus, SessionWatch, TooManyClients, frame, heartbeat, health_event, \
    health_signature
from .worker import LANES, SAVINGS, SECTIONS, SHAPES, WORKER_VERSION, AnalysisWorker, optional

STATIC = Path(__file__).parent / "static"
MAP_IDLE_S = 300
# * Une console qui s'arrete libere son dossier apres ses analyses en cours (12 s au plus) : un `start` l'attend.
RESTART_WAIT_S = 20.0
# * Collecteur integre arrete sur incident : relance apres ce delai, tant que la console tourne.
COLLECTOR_RETRY_S = 30.0
# * Contextes de chat prepares sans message : purges a ce rythme (chat.prune_contexts).
PRUNE_INTERVAL_S = 60.0
# * Rapport Markdown : rendu en memoire, refuse au-dela de cette taille de rapport JSON (le JSON reste telechargeable).
MARKDOWN_MAX_BYTES = 32 * 1024 * 1024
# * Sante recalculee au plus a ce rythme (collection_status lit le store : jusqu'a 300 ms).
HEALTH_INTERVAL_S = 5.0
# * Interface : modules ES et feuille de style a plat dans static/ (sans etape de build ni reseau).
STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
STATIC_NAME = re.compile(r"^/([a-z0-9][a-z0-9_-]*\.(?:js|css))$")
V1_ROUTES = ("overview", "tokens", "mcp", "repetitions", "sessions", "map", "context", "chat")
# * API d'analyse dont la presence est affichee dans la sante (contrats A1).
ANALYSIS_APIS = (*SECTIONS.values(), SHAPES, SAVINGS, LANES, ("agentwatch.reports.mcp_report", "merge_mcp_stats"),
                 ("agentwatch.reports.proposals", "mine_patterns"), api.DRAFT)


def static_file(path: str) -> Path | None:
    """Fichier de l'interface demande par une URL d'un seul segment (aucun chemin relatif ni sous-dossier)."""
    match = STATIC_NAME.match(path)
    if not match:
        return None
    candidate = STATIC / match[1]
    return candidate if candidate.is_file() else None


def versions() -> dict[str, Any]:
    """Versions affichees dans la sante : AgentWatch, analyse de la console, base, Python et API d'analyse presentes."""
    return {"agentwatch": __version__, "console_worker": WORKER_VERSION, "console_schema": SCHEMA_VERSION,
            "python": platform.python_version(),
            "apis": {f"{module}.{func}": optional(module, func) is not None for module, func in ANALYSIS_APIS}}


class Console:
    def __init__(self, home: str | os.PathLike[str], cfg: dict[str, Any] | None = None, *, with_collector: bool = False):
        self.home = Path(home).expanduser().resolve()
        self.cfg = cfg if cfg is not None else load_config(self.home)
        self.state_dir = self.home / "console"
        self.db = ConsoleDB(self.state_dir)
        self.reader = Reader(self.db, self.home)
        self.worker = AnalysisWorker(self.db, self.home, self.cfg)
        self.aggregates = Aggregates(self.db)
        self.chat = ChatManager(self.state_dir)
        self.chat.recover(self.db)
        self.maps: dict[str, MapProcess] = {}
        self.with_collector = with_collector
        # * active : le fil du collecteur est dans run_forever (en marche ou en attente du verrou) ; l'etat affiche
        #   (running, state) vient du battement du collecteur (compute_health).
        self.collector: dict[str, Any] = {"enabled": with_collector, "active": False, "error": None,
                                          "stopped_reason": None, "restarts": 0}
        self.pruned_at = 0.0
        self.lock = threading.RLock()
        self.closed = threading.Event()
        # * Reveils entre boucles de fond : observations lues -> analyse ; observations lues ou analyse publiee ->
        #   flux d'evenements. Sans eux, chaque boucle attendrait son prochain tour (jusqu'a 1,5 s de retard cumule).
        #   Un reveil par boucle d'analyse : chacune efface le sien.
        self.read_wake = threading.Event()
        self.small_wake = threading.Event()
        self.publish_wake = threading.Event()
        self.threads: list[threading.Thread] = []
        self.error: str | None = None
        self.bus = EventBus()
        self.watch = SessionWatch(self.db)
        self.heartbeat_s = HEARTBEAT_S
        self.health_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
        self.health_sig: str | None = None

    @property
    def live_window_s(self) -> float:
        return float(self.worker.settings["live_window_s"])

    # ------------------------------------------------------------------ cycle de vie
    def start(self) -> None:
        loops = [("agentwatch-console-reader", self._read), ("agentwatch-console-analysis", self._analyse),
                 ("agentwatch-console-analysis-small", self._analyse_small),
                 ("agentwatch-console-maintenance", self._maintain), ("agentwatch-console-events", self._events)]
        if self.with_collector:
            loops.append(("agentwatch-collector", self._collect))
        for name, target in loops:
            thread = threading.Thread(target=target, daemon=True, name=name)
            self.threads.append(thread)
            thread.start()

    def stop(self) -> None:
        self.closed.set()
        self.read_wake.set()
        self.small_wake.set()
        self.publish_wake.set()
        self.bus.close()
        self.chat.stop()
        # * Un delai commun : une analyse longue en cours ne multiplie pas l'attente de Ctrl+C (fils daemon).
        deadline = time.monotonic() + 12
        for thread in self.threads:
            thread.join(timeout=max(0.1, deadline - time.monotonic()))
        with self.lock:
            for observer in self.maps.values():
                observer.stop()

    def _read(self) -> None:
        while not self.closed.is_set():
            backlog = False
            try:
                if self.reader.step().get("inserted"):
                    self.read_wake.set()
                    self.small_wake.set()
                    self.publish_wake.set()
                backlog = self.reader.snapshot()["state"] == "backfill"
            except Exception as exc:  # noqa: BLE001 - la lecture reprend au passage suivant
                with self.reader.lock:
                    self.reader.status.update(state="error", errors=[f"{type(exc).__name__}: {exc}"])
            self.closed.wait(0.05 if backlog else 1.0)

    def wake_analysis(self) -> None:
        """Sessions remises en file hors lecture (recalcul demande, retour sur un signalement) : les boucles
        d'analyse au repos (IDLE_WAIT_S) repartent tout de suite."""
        self.read_wake.set()
        self.small_wake.set()

    def _analyse(self) -> None:
        self.worker.run(self.closed, after_step=self.publish_wake.set, wake=self.read_wake)

    def _analyse_small(self) -> None:
        """Seconde boucle, petites sessions seulement : pendant l'analyse d'une grosse session vivante (plusieurs
        secondes), une petite reste publiee en moins de 3 s."""
        self.worker.run(self.closed, after_step=self.publish_wake.set, wake=self.small_wake,
                        max_size=self.worker.small_size)

    def _maintain(self) -> None:
        while not self.closed.is_set():
            try:
                self.aggregates.step()
                self._maps_tick()
                if time.monotonic() - self.pruned_at >= PRUNE_INTERVAL_S:
                    self.pruned_at = time.monotonic()
                    prune_contexts(self.db)
                self.error = None
            except Exception as exc:  # noqa: BLE001
                self.error = f"{type(exc).__name__}: {exc}"
            self.closed.wait(1.0)

    def _events(self) -> None:
        """Flux d'evenements : sessions modifiees des qu'une lecture ou une analyse aboutit (au moins chaque seconde),
        sante quand son etat change."""
        while not self.closed.is_set():
            try:
                self.publish_events()
            except Exception as exc:  # noqa: BLE001 - le flux reprend au passage suivant
                self.error = f"{type(exc).__name__}: {exc}"
            self.publish_wake.wait(1.0)
            self.publish_wake.clear()

    def publish_events(self) -> None:
        self.watch.publish(self.bus)
        # * Sante poussee seulement vers un flux ouvert (une page la charge elle-meme a l'ouverture) : sans navigateur,
        #   la console au repos ne la recalcule plus (40 ms toutes les 5 s, dont l'etat de collecte des clients).
        if not self.bus.clients():
            self.health_sig = None
            return
        health = self.health()
        signature = health_signature(health)
        if signature != self.health_sig:
            if self.health_sig is not None:
                self.bus.publish("health", health_event(health))
            self.health_sig = signature

    def _maps_tick(self) -> None:
        """Changements de fichiers des cartes ouvertes ; une carte sans consultation depuis 5 min est arretee."""
        with self.lock:
            observers = list(self.maps.items())
        for pid, observer in observers:
            if time.monotonic() - observer.last_used > MAP_IDLE_S:
                observer.stop()
                with self.lock:
                    self.maps.pop(pid, None)
                continue
            if observer.info()["running"]:
                observer.capture_changes()

    def _collect(self) -> None:
        """Collecteur integre (contrat K1). run_forever ne leve jamais : il rend la raison de son arret. Un incident
        (initialisation, erreur) est affiche dans la sante et la collecte est relancee apres COLLECTOR_RETRY_S ; une
        demande d'arret explicite (`--stop-follow`) est respectee jusqu'au prochain lancement de la console."""
        daemon = optional("agentwatch.collector.daemon", "Collector")
        if daemon is None:
            self.collector.update(error="agentwatch.collector.daemon absent de cette version : collecte non lancee.")
            return
        while not self.closed.is_set():
            self.collector["active"] = True
            try:
                result = daemon(self.home, self.cfg).run_forever(self.closed, interval_s=2.0)
            except Exception as exc:  # noqa: BLE001 - la console continue sans collecteur
                result = {"reason": f"{type(exc).__name__}: {exc}"}
            finally:
                self.collector["active"] = False
            if self.closed.is_set():
                return
            reason = str((result or {}).get("reason") or "raison inconnue") if isinstance(result, dict) \
                else "raison inconnue"
            self.collector["stopped_reason"] = reason
            if reason.startswith("arret demande"):
                self.collector["error"] = (f"Collecte integree arretee ({reason}). Relancez la console pour la "
                                           "reprendre.")
                return
            self.collector["restarts"] += 1
            self.collector["error"] = (f"Collecte integree arretee ({reason}) : nouvel essai dans "
                                       f"{int(COLLECTOR_RETRY_S)} s.")
            self.closed.wait(COLLECTOR_RETRY_S)

    def embedded_collector(self, collector: Any) -> dict[str, Any]:
        """Etat du collecteur integre d'apres son battement : en marche (ce processus tient le verrou), en attente
        (un autre collecteur le tient), demarrage, arrete ou desactive."""
        info = dict(self.collector)
        beat = collector if isinstance(collector, dict) else {}
        mine = bool(beat.get("alive")) and beat.get("pid") == os.getpid()
        info["running"] = bool(info["active"]) and mine
        if not info["enabled"]:
            info["state"] = "disabled"
        elif info["running"]:
            info["state"] = "running"
            info["error"] = None
        elif info["active"]:
            info["state"] = "standby" if beat.get("alive") else "starting"
        else:
            info["state"] = "stopped"
        return info

    # ------------------------------------------------------------------ projets
    def project(self, pid: str) -> Project:
        return self.db.project(pid)

    def session_project(self, sid: str) -> Project:
        with self.db.connect() as conn:
            row = conn.execute("SELECT project FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            raise KeyError("Session inconnue.")
        return self.project(row[0])

    def map_for(self, project: Project) -> MapProcess:
        # ! Demarrage (jusqu'a 13 s : sonde Node, attente du port) hors du verrou de la console : la liste des projets
        #   et la boucle de maintenance ne l'attendent pas. MapProcess a son propre verrou.
        with self.lock:
            observer = self.maps.get(project.id)
            if observer is None:
                observer = self.maps[project.id] = MapProcess(project)
            observer.last_used = time.monotonic()
        if (not observer.proc or observer.proc.poll() is not None) and time.monotonic() >= observer.next_start:
            observer.start()
        observer.last_used = time.monotonic()
        return observer

    def projects(self) -> list[dict[str, Any]]:
        with self.lock:
            maps = {pid: m.info() for pid, m in self.maps.items()}
        idle = {"running": False, "error": None, "port": None, "watch_mode": "arretee"}
        return [{**p, "map": maps.get(p["id"], idle)} for p in self.db.projects()]

    # ------------------------------------------------------------------ sante
    def health(self, max_age_s: float = HEALTH_INTERVAL_S) -> dict[str, Any]:
        """Sante en cache (recalculee au plus toutes les HEALTH_INTERVAL_S secondes, ou a la demande)."""
        stamp, cached = self.health_cache
        if cached is not None and time.monotonic() - stamp < max_age_s:
            return cached
        health = self.compute_health()
        self.health_cache = (time.monotonic(), health)
        return health

    def compute_health(self) -> dict[str, Any]:
        status = optional("agentwatch.collector.daemon", "collector_status")
        try:
            if status:
                collector = status(self.home)
            else:
                from agentwatch.collector.follow import describe
                state = describe(str(self.home))
                collector = {k: state.get(k) for k in ("running", "pid", "interval_s", "last_tick")}
                collector["source"] = "import-rollouts --follow (agentwatch.collector.daemon absent)"
        except Exception as exc:  # noqa: BLE001
            collector = {"error": f"{type(exc).__name__}: {exc}"}
        if isinstance(collector, dict) and "running" not in collector:
            collector["running"] = bool(collector.get("alive"))    # * contrat K1 : vivant selon le battement
        collection = optional("agentwatch.collector.health", "collection_status")
        try:
            clients = collection(self.home, self.cfg) if collection else None
        except Exception as exc:  # noqa: BLE001
            clients = [{"error": f"{type(exc).__name__}: {exc}"}]
        # * Reglages ignores : config.json illisible, valeurs `collector.*` invalides (ceux de `console.*` sont dans
        #   analysis.settings_warnings). Sous pythonw, la console n'a pas de terminal ou les afficher.
        warn = optional("agentwatch.collector.daemon", "settings_warnings")
        config_warnings = list(self.cfg.get("_config_warnings") or [])
        try:
            config_warnings += warn(self.cfg) if warn else []
        except Exception:  # noqa: BLE001 - un avertissement ne bloque pas la sante
            pass
        return {"reader": self.reader.snapshot(), "analysis": self.worker.snapshot(), "collector": collector,
                "config_warnings": config_warnings,
                "embedded_collector": self.embedded_collector(collector), "collection": clients,
                "source_home": str(self.home),
                "storage": str(self.db.path), "store": self.store_size(), "console_db": self.db_size(),
                "aggregates": self.aggregate_status(), "stream": {"clients": self.bus.clients(),
                                                                  "heartbeat_s": self.heartbeat_s},
                "versions": versions(), "live_window_s": self.live_window_s, "error": self.error,
                "computed_ns": time.time_ns()}

    def store_size(self) -> dict[str, Any]:
        """Taille du store d'apres les curseurs du lecteur (aucun parcours de dossier) et volume retenu."""
        with self.db.connect() as conn:
            files, size = conn.execute("SELECT COUNT(*),COALESCE(SUM(size),0) FROM sources").fetchone()
            sessions, events = conn.execute("SELECT COUNT(*),COALESCE(SUM(event_count),0) FROM sessions").fetchone()
        return {"files": files, "bytes": size, "sessions": sessions, "events": events,
                "basis": "fichiers du spool et des segments lus par la console"}

    def db_size(self) -> dict[str, Any]:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.stat(f"{self.db.path}{suffix}").st_size
            except OSError:
                pass
        return {"path": str(self.db.path), "bytes": total}

    def aggregate_status(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT name,scope,generation,computed_ns,duration_ms,error "
                                                  "FROM aggregates WHERE scope=? ORDER BY name", (ALL,))]


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # ! Sous Windows, SO_REUSEADDR laisse un second serveur prendre un port deja ecoute : liaison exclusive a la
    #   place, pour qu'un port occupe soit signale au lieu d'etre partage en silence.
    allow_reuse_address = os.name != "nt"

    def __init__(self, console: Console | None, port: int):
        self.console = console
        self.cookie = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self):
        exclusive_bind(self.socket)
        socketserver.TCPServer.server_bind(self)
        # * Pas de socket.getfqdn (resolution inverse parfois lente sous Windows) : l'adresse est fixe.
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def exclusive_bind(sock: socket.socket) -> None:
    if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # Queries/messages/context never enter the process log.

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _authorized(self, mutation=False):
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in allowed:
            raise PermissionError("Hote refuse.")
        origin = self.headers.get("Origin")
        if origin and origin not in {"http://" + h for h in allowed}:
            raise PermissionError("Origine refusee.")
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except Exception:
            raise PermissionError("Session locale requise.") from None
        if not cookies.get("agentwatch") or not secrets.compare_digest(cookies["agentwatch"].value, self.server.cookie):
            raise PermissionError("Ouvrez la console pour commencer une session locale.")
        if mutation and not secrets.compare_digest(self.headers.get("X-AgentWatch-CSRF", ""), self.server.csrf):
            raise PermissionError("Jeton de session manquant. Rechargez la console.")

    def _send(self, data: bytes | str | dict | list, status=200, kind="application/json; charset=utf-8", **headers):
        if isinstance(data, (dict, list)):
            data = encode(data)
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            raise ValueError("Corps JSON manquant ou trop grand.")
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Un corps application/json est requis.")
        obj = json.loads(self.rfile.read(length))
        if not isinstance(obj, dict):
            raise ValueError("Un objet JSON est requis.")
        return obj

    def _dispatch(self, mutation=False):
        url = urlsplit(self.path)
        parts = [unquote(p) for p in url.path.split("/") if p]
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        app = self.server.console
        if not mutation and url.path in ("/", "/index.html"):
            if self.headers.get("Host") not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}:
                raise PermissionError("Hote refuse.")
            return self._send((STATIC / "index.html").read_bytes(), kind="text/html; charset=utf-8",
                              Set_Cookie=f"agentwatch={self.server.cookie}; Path=/; HttpOnly; SameSite=Strict",
                              Content_Security_Policy="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                      "frame-src 'self'; img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'")
        if not mutation and url.path == "/whoami":
            if self.headers.get("Host") not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}:
                raise PermissionError("Hote refuse.")
            return self._send({"app": "agentwatch-console", "pid": os.getpid(), "port": self.server.server_port,
                               "state_dir": str(app.state_dir)})
        self._authorized(mutation)
        if not mutation and url.path == "/api/csrf":
            return self._send({"csrf": self.server.csrf})       # * jeton seul : `agentwatch stop` sans calcul couteux
        if mutation and url.path == "/api/shutdown":
            self._body()
            self._send({"stopping": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        asset = None if mutation else static_file(url.path)
        if asset:
            return self._send(asset.read_bytes(), kind=STATIC_TYPES[asset.suffix])
        if not mutation and url.path == "/api/bootstrap":
            return self._send({"csrf": self.server.csrf, "projects": app.projects(), "providers": providers(),
                               "reader": app.reader.snapshot(), "analysis": app.worker.snapshot(),
                               "version": __version__, "live_window_s": app.live_window_s,
                               "source_home": str(app.home)})
        if not mutation and url.path == "/api/projects":
            return self._send(app.projects())
        if not mutation and url.path == "/api/health":
            return self._send(app.health(0 if query.get("refresh") == "1" else HEALTH_INTERVAL_S))
        if not mutation and url.path == "/api/stream":
            return self._stream(app)
        if len(parts) >= 2 and parts[0] == "api" and parts[1] in V1_ROUTES:
            return self._v1_get(app, parts, query) if not mutation else self._v1_post(app, parts)
        if len(parts) >= 4 and parts[:2] == ["api", "projects"]:
            project = app.project(parts[2])
            return self._project_get(project, parts[3], parts, query) if not mutation \
                else self._project_post(app, project, parts[3])
        if not mutation and len(parts) >= 3 and parts[0] == "p":
            return self._map(app, app.project(parts[1]), parts[2])
        raise KeyError("Page ou API inconnue.")

    # ------------------------------------------------------------------ API v1 (vues multi-sessions et sessions)
    def _v1_get(self, app: Console, parts: list[str], query: dict[str, str]):
        head, rest = parts[1], parts[2:]
        if head in ("overview", "tokens", "mcp") and not rest:
            return self._send(api.aggregate(app.aggregates, head, query))
        if head == "repetitions" and not rest:
            return self._send(api.repetitions(app.aggregates, app.home, query))
        if head == "sessions" and not rest:
            return self._send(api.sessions_page(app.db, query, app.live_window_s))
        if head == "sessions" and len(rest) >= 1:
            sid = rest[0]
            if app.worker.focus(sid):      # * session consultee : analysee avant les autres (boucles reveillees)
                app.wake_analysis()
            if len(rest) == 1:
                return self._send(api.session_detail(app.db, sid, app.live_window_s))
            if rest[1:] == ["calls"]:
                return self._send(api.session_calls(app.db, sid, query))
            if len(rest) == 3 and rest[1] == "calls":
                return self._send(api.call_detail(app.db, sid, rest[2]))
            if rest[1:] == ["lanes"]:
                return self._send(api.session_lanes(app.db, sid, query))
            if len(rest) == 3 and rest[1] == "findings":
                return self._send(api.finding_detail(app.db, sid, rest[2]))
        if head == "map" and not rest:
            return self._send(map_availability(app.project(query.get("project") or "")))
        raise KeyError("Page ou API inconnue.")

    def _v1_post(self, app: Console, parts: list[str]):
        head, rest = parts[1], parts[2:]
        data = self._body()
        if head == "repetitions" and len(rest) == 2 and rest[1] == "draft":
            return self._send(api.draft_pattern(app.db, app.home, rest[0], data))
        if head == "context" and not rest:
            return self._send(self._context(app, data))
        if head == "chat" and not rest:
            return self._send(app.chat.start(self._context_project(app, data), data), status=202)
        if head == "sessions" and rest[1:] == ["analyse"]:
            app.session_project(rest[0])
            # * Recalcul demande : hors debounce (analysed_ns=0), sinon une grosse session analysee il y a moins de
            #   30 s attendrait la fin de son intervalle. Une analyse deja en cours ne l'efface pas (compteur).
            with app.db.connect() as conn:
                request_reanalysis(conn, [rest[0]], now=True)
            app.worker.focus(rest[0])
            app.wake_analysis()
            return self._send({"queued": True})
        raise KeyError("Page ou API inconnue.")

    @staticmethod
    def _context(app: Console, data: dict[str, Any]) -> dict[str, Any]:
        """Contexte de chat d'une session (son projet, filtre sur elle) ou d'un projet entier."""
        if data.get("session"):
            return prepare_context(app.session_project(str(data["session"])), data)
        if data.get("project"):
            return prepare_context(app.project(str(data["project"])), data)
        raise ValueError("Choisissez une session ou un projet comme contexte.")

    @staticmethod
    def _context_project(app: Console, data: dict[str, Any]) -> Project:
        with app.db.connect() as conn:
            row = conn.execute("SELECT project FROM contexts WHERE id=?", (str(data.get("context_id")),)).fetchone()
        if not row:
            raise ValueError("Preparez et verifiez le contexte avant l'envoi.")
        return app.project(row[0])

    def _stream(self, app: Console):
        """Server-Sent Events : `session`, `sessions`, `health`, `resync`, et un battement toutes les 15 s."""
        sub = app.bus.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 3000\n\n" + frame("hello", {"heartbeat_s": app.heartbeat_s,
                                                                   "health": health_event(app.health())}))
            self.wfile.flush()
            while not app.closed.is_set():
                item = sub.get(app.heartbeat_s)
                if item is CLOSED:
                    break
                if sub.lost:
                    sub.lost = False
                    self.wfile.write(frame("resync", {"reason": "evenements perdus : rechargez les donnees"}))
                self.wfile.write(heartbeat() if item is None else frame(*item))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            app.bus.unsubscribe(sub)

    def _project_get(self, project: Project, action: str, parts: list[str], query: dict[str, str]):
        """Lectures limitees a un projet : rapport complet d'une session (telechargement), conversations du chat."""
        if action == "report" and len(parts) == 5:
            return self._report(project, parts[4], query.get("format") == "md")
        if action == "conversations" and len(parts) == 4:
            return self._send(project.conversations())
        if action == "conversation" and len(parts) == 5:
            return self._send(project.conversation(parts[4]))
        if action == "message-context" and len(parts) == 5:
            with project.db() as db:
                row = db.execute("SELECT m.context,m.digest,m.created_ns,m.provider FROM messages m "
                                 "JOIN conversations c ON c.id=m.conversation WHERE m.id=? AND c.project=?",
                                 (parts[4], project.id)).fetchone()
            if not row or not row["context"]:
                raise KeyError("Contexte de message inconnu dans ce projet.")
            return self._send({"bundle": json.loads(row["context"]), "digest": row["digest"],
                               "created_ns": row["created_ns"], "provider": row["provider"]})
        raise KeyError("Page ou API inconnue.")

    def _report(self, project: Project, sid: str, markdown: bool):
        """Rapport complet d'une session a telecharger. JSON : le texte stocke, decompresse au fil de l'envoi
        (memoire constante ; le rapport d'une session de 14 000 appels fait 113 Mo de JSON). Markdown : rendu en
        memoire, refuse au-dela de MARKDOWN_MAX_BYTES."""
        blob = project.store.report_blob(sid, project.id) or b""
        name = f"agentwatch-{sid}"
        # * Premier passage : taille exacte (Content-Length) et blob verifie avant tout en-tete.
        size = sum(len(chunk) for chunk in unpacked_chunks(blob)) if blob else 2
        if markdown:
            if size > MARKDOWN_MAX_BYTES:
                raise ValueError(f"Rapport trop volumineux pour le Markdown ({size // 1_000_000} Mo de JSON) : "
                                 "telechargez le JSON.")
            report = project.report(sid)["report"]
            return self._send(render_markdown(report), kind="text/markdown; charset=utf-8",
                              Content_Disposition=f'attachment; filename="{name}.md"')
        self.send_response(200)
        for key, value in (("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(size)),
                           ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                           ("Referrer-Policy", "same-origin"),
                           ("Content-Disposition", f'attachment; filename="{name}.json"')):
            self.send_header(key, value)
        self.end_headers()
        if not blob:
            self.wfile.write(b"{}")
            return
        for chunk in unpacked_chunks(blob):
            self.wfile.write(chunk)

    def _project_post(self, app: Console, project: Project, action: str):
        data = self._body()
        if action == "source":
            from .sources import capture
            return self._send(capture(project, str(data.get("call")), app.home, data.get("limit_chars", 20000)))
        if action == "cancel":
            app.chat.cancel(project.id, str(data.get("message")))
            return self._send({"cancelled": True})
        if action == "feedback":
            from agentwatch.reports.feedback import MARKS, set_feedback
            if data.get("mark") not in MARKS:
                raise ValueError("Avis invalide.")
            finding = str(data.get("id"))
            # * Fichier de retours du dossier AgentWatch, partage avec la CLI ; seules les sessions concernees
            #   sont reanalysees.
            set_feedback(app.home, finding, data["mark"], str(data.get("note") or "")[:1000])
            with project.db() as db:
                sids = [r[0] for r in db.execute("SELECT DISTINCT session FROM findings WHERE id=?", (finding,))]
                request_reanalysis(db, sids)
            app.wake_analysis()
            return self._send({"saved": True})
        raise KeyError("Page ou API inconnue.")

    def _map(self, app: Console, project: Project, page: str):
        observer = app.map_for(project)
        prefix = f"/p/{project.id}"
        if page == "map":
            html = (VENDOR / "public" / "index.html").read_text("utf-8")
            # All original local API requests stay scoped to this one project.
            for route in ("events", "world", "tree-of", "fleet", "suggest", "spawn", "setup-board"):
                html = html.replace(f"'/{route}", f"'{prefix}/{route}")
            html = html.replace("<head>", "<head><style>.topbar,.tree-add,.tree-add-form{display:none!important}"
                                ".app{height:100vh}.workspace{height:100vh}.runs,.setup-btn{display:none!important}"
                                ".sidebar{border-right:1px solid #e7e8eb}body{background:#fafbfc}</style>")
            html = html.replace("const es=new EventSource('" + prefix + "/events');let connectionTimer=null",
                                "const es={};let connectionTimer=null;setInterval(async()=>{try{const r=await fetch('" + prefix
                                + "/model');if(!r.ok)throw Error();const d=await r.json();es.onmessage?.({data:JSON.stringify(d)})}"
                                "catch{es.onerror?.()}},1500)")
            html = html.replace("nothing mapped yet", "PLAN.md absent : arbre et appels disponibles")
            # Unknown durations remain unknown in the original session renderer.
            html = html.replace("t.ms>1200?Math.round(t.ms/1000)+'s':t.ms+'ms'",
                                "t.ms==null?'duree inconnue':t.ms>1200?Math.round(t.ms/1000)+'s':t.ms+'ms'")
            return self._send(html, kind="text/html; charset=utf-8",
                              Content_Security_Policy="default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                                      "img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'")
        if page == "model":
            return self._send(map_model(observer))
        if page == "world":
            model = map_model(observer)
            model.pop("tree", None)
            return self._send([model])
        if page == "tree-of":
            model = observer.model()
            return self._send({"tree": model.get("tree"), "treeTruncated": model.get("treeTruncated")})
        if page in ("fleet", "suggest"):
            return self._send([])
        raise KeyError("Page ou API inconnue.")

    def do_GET(self):
        self._handle(False)

    def do_POST(self):
        self._handle(True)

    def _handle(self, mutation):
        try:
            self._dispatch(mutation)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except PermissionError as exc:
            self._send({"error": str(exc)}, 403)
        except (api.Unavailable, TooManyClients) as exc:
            self._send({"error": str(exc)}, 503)
        except KeyError as exc:
            self._send({"error": str(exc).strip("'")}, 404)
        except (ValueError, TypeError, OSError) as exc:
            self._send({"error": str(exc)}, 400)
        except Exception as exc:
            self._send({"error": f"{type(exc).__name__}: {exc}"}, 500)


PORT_BUSY = {errno.EADDRINUSE, errno.EACCES, 10048, 10013}     # * 10048 / 10013 : WSAEADDRINUSE / WSAEACCES


def port_free(port: int) -> bool:
    """La console pourrait-elle se lier a ce port, sans qu'un autre programme y reponde ? Sonde faite avec les options
    de sa propre liaison (`Server`) : hors Windows, SO_REUSEADDR, sans quoi les connexions en TIME_WAIT d'une console
    tout juste arretee font croire le port occupe pendant une minute (constate sous Linux le 2026-12-11). Sous macOS,
    SO_REUSEADDR laisse lier 127.0.0.1 a cote d'un programme a l'ecoute sur toutes les adresses : un port qui accepte
    une connexion locale est donc occupe."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if Server.allow_reuse_address:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        exclusive_bind(probe)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    if Server.allow_reuse_address:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2) as conn:
                # * Port de la plage ephemere sans ecoute : Linux peut connecter la sonde a elle-meme (meme adresse
                #   des deux cotes) ; ce n'est pas un programme a l'ecoute.
                return conn.getsockname() == conn.getpeername()
        except OSError:
            pass
    return True


def next_free_port(port: int, tries: int = 50) -> int | None:
    return next((p for p in range(port + 1, min(65536, port + 1 + tries)) if port_free(p)), None)


def running_console(port: int, timeout: float = 0.5) -> dict[str, Any] | None:
    """Console AgentWatch qui repond deja sur ce port (identite /whoami), sinon None."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/whoami", timeout=timeout) as response:
            data = json.load(response)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("app") == "agentwatch-console" else None


INSTANCE_FILENAME = "console.json"


def read_instance(root: Path) -> dict[str, Any] | None:
    """Console lancee pour ce dossier (pid, port, adresse), ecrite a son demarrage et retiree a son arret."""
    try:
        data = json.loads((Path(root) / "console" / INSTANCE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("port"), int) else None


def console_held(root: Path) -> bool:
    """Une console tient-elle ce dossier (du demarrage a la fin de son arret) ? Ne cree rien."""
    return console_lock_held(Path(root) / "console")


def find_console(root: Path, port: int | None = None, *, timeout: float = 2.0, wait_s: float = 0.0) -> dict[str, Any] | None:
    """Console de ce dossier qui repond (identite /whoami, avec son port) : port enregistre, puis `port`. Une console
    occupee (analyse en cours) peut tarder a repondre : tant que son verrou est tenu, nouvel essai pendant `wait_s`."""
    state = (Path(root) / "console").resolve()
    deadline = time.monotonic() + wait_s
    while True:
        for p in dict.fromkeys(q for q in ((read_instance(root) or {}).get("port"), port) if q):
            other = running_console(p, timeout)
            if other and Path(str(other.get("state_dir"))).resolve() == state:
                return {**other, "port": p}
        if time.monotonic() >= deadline or not console_held(root):
            return None
        time.sleep(0.5)


def request_shutdown(port: int, timeout: float = 5.0) -> bool:
    """Arret propre d'une console de cette machine, par le meme chemin que la page (/api/shutdown, session locale).
    Le jeton vient de /api/csrf (immediat), pas de /api/bootstrap (projets et instantanes : lent sur une console
    occupee) ; une console d'une version precedente sans cette route le donne encore par /api/bootstrap."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    try:
        with opener.open(base + "/", timeout=timeout) as response:
            cookie = SimpleCookie()
            cookie.load(response.headers.get("Set-Cookie", ""))
            response.read()
        value = cookie["agentwatch"].value
        headers = {"Cookie": f"agentwatch={value}"}
        try:
            with opener.open(urllib.request.Request(base + "/api/csrf", headers=headers), timeout=timeout) as response:
                csrf = json.load(response).get("csrf") or ""
        except urllib.error.HTTPError:
            with opener.open(urllib.request.Request(base + "/api/bootstrap", headers=headers), timeout=timeout) as response:
                csrf = json.load(response).get("csrf") or ""
        request = urllib.request.Request(base + "/api/shutdown", data=b"{}", method="POST",
                                         headers={**headers, "Content-Type": "application/json",
                                                  "X-AgentWatch-CSRF": csrf})
        with opener.open(request, timeout=timeout) as response:
            return bool(json.load(response).get("stopping"))
    except (OSError, ValueError, KeyError):
        return False


def port_message(port: int, flags: str = "") -> str:
    """Message d'un port occupe : qui l'occupe (si c'est une console AgentWatch) et le port libre suivant, dans une
    commande complete (meme dossier `--home`, memes `flags`, ex. --no-collector)."""
    from agentwatch.config import command
    other = running_console(port)
    who = (f"une console AgentWatch l'utilise deja (dossier d'etat {other.get('state_dir')})" if other
           else "un autre programme l'utilise")
    free = next_free_port(port)
    extra = f" {flags}" if flags else ""
    hint = (f"Relancez avec : {command(f'start --port {free}{extra}')} (port libre suivant)." if free
            else f"Aucun port libre trouve juste apres : choisissez-en un ({command(f'start --port N{extra}')}).")
    return f"Le port {port} n'est pas disponible sur 127.0.0.1 : {who}. {hint}"


def _open(url: str) -> None:
    import webbrowser
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001 - pas de navigateur : l'adresse est affichee
        pass


def run_console(home: Any = None, port: int = 5330, open_browser: bool = True, with_collector: bool = True,
                cfg: dict[str, Any] | None = None, notice: str | None = None, no_collector: bool = False) -> int:
    """Point d'entree de la console (contrat UI1) : serveur 127.0.0.1, collecteur optionnel, navigateur.

    Retourne 0 apres un arret propre (Ctrl+C ou /api/shutdown), ou si la console de ce dossier tourne deja (le
    navigateur s'ouvre alors sur elle) ; 2 si le port est occupe ou si une autre console tient ce dossier.

    # * Compatibilite : l'ancienne CLI appelle run_console(args) ; --state-dir et --project-dir n'ont plus d'effet
    #   (l'etat vit sous <home>/console, les projets sont deduits des sessions).
    """
    if hasattr(home, "port"):
        args = home
        home, port, open_browser, with_collector = getattr(args, "home", None), args.port, False, False
    root = home_dir(home)
    deadline, told = time.monotonic() + RESTART_WAIT_S, False
    while True:
        try:
            with console_lock(root / "console"):
                return _serve(root, port, open_browser, with_collector, cfg, notice,
                              "--no-collector" if no_collector else "")
        except ValueError as exc:
            if "deja ce dossier" not in str(exc):
                raise
        # * Une console tient deja ce dossier : on l'ouvre (sur son propre port) au lieu d'echouer.
        other = find_console(root, port)
        if other:
            url = f"http://127.0.0.1:{other['port']}/"
            print(f"La console AgentWatch tourne deja : {url}", flush=True)
            if open_browser:
                _open(url)
            return 0
        # * Verrou tenu sans reponse : une console qui s'arrete (fin des analyses en cours) ; on attend qu'elle libere.
        if time.monotonic() >= deadline:
            break
        if not told:
            print(f"Une console AgentWatch precedente s'arrete : attente ({RESTART_WAIT_S:.0f} s au plus)...", flush=True)
            told = True
        time.sleep(0.5)
    from agentwatch.config import command
    print(f"Une autre console AgentWatch tient {root / 'console'} sans repondre (arret en cours, ou bloquee). "
          f"Reessayez dans un instant ; sinon arretez-la (`{command('stop')}`, ou Ctrl+C dans sa fenetre).", flush=True)
    return 2


def _serve(root: Path, port: int, open_browser: bool, with_collector: bool, cfg: dict[str, Any] | None,
           notice: str | None = None, flags: str = "") -> int:
    try:
        server = Server(None, port)
    except OSError as exc:
        if exc.errno in PORT_BUSY or getattr(exc, "winerror", None) in PORT_BUSY:
            print(port_message(port, flags), flush=True)
            return 2
        raise
    app = None
    try:
        app = server.console = Console(root, cfg, with_collector=with_collector)
        app.start()
        url = f"http://127.0.0.1:{server.server_port}/"
        _write_instance(root, server.server_port, url)
        from agentwatch.config import command
        print(f"Console AgentWatch : {url} (Ctrl+C ou `{command('stop')}` pour arreter)", flush=True)
        if notice:
            print(notice, flush=True)     # * apres la liaison du port : jamais avant un demarrage qui echoue
        if open_browser:
            _open(url)
        server.serve_forever(poll_interval=.5)
    except KeyboardInterrupt:
        print("Arret de la console...", flush=True)
    finally:
        # * Plus de nouvelle connexion pendant la fin des analyses : un `start` voit tout de suite le port libre au
        #   lieu d'attendre une reponse qui ne viendra pas. server_close attend ensuite les requetes en cours.
        try:
            server.socket.close()
        except OSError:
            pass
        if app is not None:
            app.stop()
        server.server_close()
        _remove_instance(root)
    return 0


def _write_instance(root: Path, port: int, url: str) -> None:
    from agentwatch.collector.store import atomic_write_json
    try:
        atomic_write_json(root / "console" / INSTANCE_FILENAME,
                          {"pid": os.getpid(), "port": port, "url": url, "version": __version__,
                           "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, fsync=False)
    except OSError:
        pass    # ? simple aide : `agentwatch stop` essaie alors le port demande


def _remove_instance(root: Path) -> None:
    path = root / "console" / INSTANCE_FILENAME
    try:
        if (read_instance(root) or {}).get("pid") == os.getpid():
            path.unlink()
    except OSError:
        pass
