"""Collecteur unifie (contrat K1) : rollouts Codex, transcripts Claude Code et compaction du spool, en continu.

# * Un seul collecteur par dossier AgentWatch : le verrou du suivi des rollouts (`follow.FollowLock`, libere par le
#   systeme a la mort du processus). `import-rollouts --follow`, l'import automatique avant un rapport et
#   `import-rollouts --stop-follow` le partagent : le suivi et le collecteur s'excluent, et `--stop-follow` arrete
#   l'un comme l'autre (demande ecrite, lue entre deux passages, a la seconde).
# * Passage (`run_once`) : seuls les fichiers nouveaux ou modifies sont ouverts (signature taille + date), le direct
#   d'abord. Un fichier est lu par tranches de `chunk_bytes` (memoire bornee : un rollout de 647 Mo decompresses
#   gardait 556 Mo d'evenements en memoire) ; un passage borne en temps (`pass_budget_s`) ne commence plus de fichier
#   apres son echeance. Le rattrapage de l'historique (`backfill`, ou les premiers passages de `run_forever`) avance
#   ainsi sans retarder le direct de plus d'une tranche.
# * Boucle (`run_forever`) : un passage toutes les `interval_s` secondes tant que quelque chose arrive, espace jusqu'a
#   `idle_interval_s` (10 s) sans activite. Entre deux passages, une veille legere (taille et date des fichiers lus et
#   ecrits depuis moins de 6 h et des dossiers ou un fichier nouveau apparaitrait, une fois par seconde) relance un
#   passage des qu'un fichier bouge : le direct reste a moins de 3 s meme apres une periode calme. Un fichier inactif
#   depuis plus de 6 h qui reprend attend le passage suivant (au plus `idle_interval_s`).
# * Jamais d'exception hors de `run_forever` : chaque source est gardee, les erreurs vont au journal borne
#   `<home>/logs/collector.log` (une meme erreur au plus toutes les 10 min) et au battement
#   `<home>/import/collector.json` (`last_error`, `errors`). Le battement porte aussi les cles de `follow.json` :
#   `doctor` et `--stop-follow` decrivent le collecteur comme le suivi.
# * Spool : une session de hooks inactive depuis `spool_idle_s` (5 min), ou de plus de `spool_max_files` fichiers, est
#   compactee en segment (la console relit le spool : il doit rester petit). Un fichier n'est supprime qu'apres
#   l'ecriture atomique de son segment ; un fichier illisible ou ouvert ailleurs reste en place (rien n'est perdu, un
#   doublon est reconnu par son event_id).
# ! Lecture seule des dossiers des clients (`transcripts.claude_projects_dir`, `health.codex_sessions_dir`, ou les
#   arguments du constructeur) ; tout l'etat est sous le dossier AgentWatch.
"""

from __future__ import annotations

import os
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from agentwatch.collector import follow as F
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector import transcripts as T
from agentwatch.collector.health import codex_sessions_dir
from agentwatch.collector.store import EventStore, atomic_write_json, longpath, spool_name_info
from agentwatch.config import load_config

SOURCES = ("codex", "claude", "spool")
DEFAULTS: dict[str, Any] = {
    "sources": SOURCES,
    "idle_interval_s": 10.0,          # * attente maximale entre deux passages complets sans activite
    "pass_budget_s": 0.75,            # * par source et par passage du collecteur continu
    "chunk_bytes": 16 * 1024 * 1024,  # * octets lus par fichier et par passage (~0,8 s de traitement)
    "spool_idle_s": 300.0,
    "spool_max_files": 2000,
    "spool_check_s": 60.0,
    "background_priority": True,
}
HOT_S = 6 * 3600.0             # * fichier lu et ecrit depuis moins de 6 h : surveille par la veille (une
                               #   session reprise apres une pause repart sans attendre ; ~40 fichiers, < 1 ms)
STALE_S = 60.0                 # * battement plus ancien (et au moins 4 attentes) : collecteur dit bloque
STANDBY_S = 10.0               # * verrou tenu par un autre collecteur : nouvel essai
BACKLOG_PAUSE_S = 0.1          # * rattrapage : courte pause entre deux passages (les autres fils de la console)
BACKFILL_BUDGET_S = 5.0        # * `backfill` : passages de quelques secondes (battement et progression reguliers)
ERROR_REPEAT_S = 600.0
MAX_ERRORS = 20
_SPOOL_LIMIT_ERRORS = 5


def settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """Reglages `collector.*` du fichier de configuration, valeurs par defaut ci-dessus (valeur invalide : defaut)."""
    sec = cfg.get("collector") if isinstance(cfg.get("collector"), dict) else {}
    out: dict[str, Any] = {}
    for name, default in DEFAULTS.items():
        v = sec.get(name, default)
        if isinstance(default, bool):
            out[name] = bool(v)
        elif isinstance(default, tuple):
            out[name] = tuple(s for s in (v if isinstance(v, (list, tuple)) else default) if s in SOURCES)
        else:
            try:
                out[name] = type(default)(v) if float(v) > 0 else default
            except (TypeError, ValueError):
                out[name] = default
    return out


def settings_warnings(cfg: dict[str, Any]) -> list[str]:
    """Reglages `collector.*` ecrits dans config.json mais ignores (valeur invalide : defaut utilise), en francais."""
    sec = cfg.get("collector")
    if sec is None:
        return []
    if not isinstance(sec, dict):
        return ["collector invalide (objet attendu) : valeurs par defaut utilisees."]
    used, out = settings(cfg), []
    for name, value in sec.items():
        if name not in DEFAULTS:
            continue
        default, shown = DEFAULTS[name], str(value)[:60]
        if isinstance(default, tuple):
            if not isinstance(value, (list, tuple)):
                out.append(f"collector.{name} invalide ({shown}) : valeur par defaut {list(default)} utilisee.")
            elif len(used[name]) != len(value):
                unknown = [str(v) for v in value if v not in SOURCES]
                out.append(f"collector.{name} : source(s) inconnue(s) ignoree(s) ({', '.join(unknown)[:60]}) ; "
                           f"lues : {list(used[name])}.")
        elif isinstance(default, bool):
            if not isinstance(value, bool):
                out.append(f"collector.{name} invalide ({shown}) : lu comme {used[name]}.")
        elif used[name] == default and value != default:
            out.append(f"collector.{name} invalide ({shown}) : valeur par defaut {default} utilisee.")
    return out


def _with_dirs(cfg: dict[str, Any], claude_projects_dir: str | os.PathLike[str] | None,
               codex_dir: str | os.PathLike[str] | None) -> dict[str, Any]:
    """Copie de la configuration ou les dossiers sources donnes au constructeur remplacent ceux du fichier."""
    out = dict(cfg)
    for section, key, value in (("transcripts", "claude_projects_dir", claude_projects_dir),
                                ("health", "codex_sessions_dir", codex_dir)):
        if value is not None:
            out[section] = {**(cfg.get(section) if isinstance(cfg.get(section), dict) else {}), key: os.fspath(value)}
    return out


@contextmanager
def background_thread(enabled: bool = True) -> Iterator[bool]:
    """Fil courant en mode arriere-plan sous Windows (processeur ET disque, THREAD_MODE_BACKGROUND_BEGIN) le temps du
    bloc, seulement quand le collecteur a son propre processus (fil principal). Ailleurs, sans effet.
    ! Fil secondaire d'une console : il garde le GIL en priorite d'arriere-plan, et la console (fil d'interface, priorite
    normale) attend un fil que Windows ne planifie presque plus (inversion de priorite : interface figee)."""
    k32: Any = None
    began = False
    if enabled and os.name == "nt" and threading.current_thread() is threading.main_thread():
        try:
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentThread.restype = ctypes.c_void_p
            k32.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
            began = bool(k32.SetThreadPriority(k32.GetCurrentThread(), 0x00010000))
        except Exception:  # noqa: BLE001 - une priorite non modifiable n'empeche pas la collecte
            began = False
    try:
        yield began
    finally:
        if began:
            try:
                k32.SetThreadPriority(k32.GetCurrentThread(), 0x00020000)   # THREAD_MODE_BACKGROUND_END
            except Exception:  # noqa: BLE001
                pass


def _sig(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(longpath(path))
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


RECENT_DIR_NS = 1_000_000_000
UNSETTLED = (-1, -1)


def _dir_sig(path: str, wall_ns: int) -> tuple[int, int] | None:
    """Signature d'un dossier surveille. La date d'un dossier suit le tic de l'horloge (~16 ms sous Windows) : deux
    creations dans le meme tic lui laissent la meme date. Un dossier modifie a l'instant est donc marque `UNSETTLED`,
    ce qui relance un passage au tour suivant ; il est stable ensuite."""
    sig = _sig(path)
    # ! sans cela, un fichier cree juste apres la prise de signature attendrait le passage de veille (jusqu'a 10 s)
    if sig is not None and wall_ns - sig[1] < RECENT_DIR_NS:
        return UNSETTLED
    return sig


def _subdirs(path: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(longpath(path)) as it:
            return [e for e in it if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def _newest_chain(root: str, depth: int) -> list[str]:
    """Dossier racine des rollouts et sa branche la plus recente (`AAAA`, `AAAA/MM`, `AAAA/MM/JJ`) : un jour nouveau
    change la date du dossier du mois, un fil nouveau celle du dossier du jour."""
    chain = [root]
    for _ in range(depth):
        subs = [e.name for e in _subdirs(chain[-1]) if e.name.isdigit()]
        if not subs:
            break
        chain.append(os.path.join(chain[-1], max(subs)))
    return chain


class Watch:
    """Veille entre deux passages : signature (taille, date) des fichiers lus et ecrits recemment et des dossiers ou apparait
    un fichier nouveau. `changed()` coute quelques dizaines d'appels `stat` ; une difference relance un passage.

    # * Fichier ecrit recemment : date de modification recente, OU taille qui a change depuis sa lecture precedente. !
    #   Sous Windows, la date d'un fichier garde ouvert par son auteur (rollout Codex) reste figee pendant qu'il grandit :
    #   juge sur sa date seule, il sortait de la veille et chaque ajout attendait le passage de veille (jusqu'a 10 s)."""

    MAX_SIZES = 20_000

    def __init__(self) -> None:
        self.hot: dict[str, float] = {}
        self.sigs: dict[str, tuple[int, int] | None] = {}
        self.sizes: dict[str, int] = {}          # * taille a la derniere reconstruction (fichiers lus, meme hors veille)
        self.grown: dict[str, float] = {}        # * dernier agrandissement constate (horloge `now`)

    def rebuild(self, read_paths: list[str], dirs: list[str], now: float, grown: list[str] | tuple[str, ...] = ()) -> None:
        """`read_paths` : fichiers lus a ce passage ; `grown` : fichiers deja connus comme ecrits recemment (index des
        imports au demarrage, heure de leur derniere ligne)."""
        for p in read_paths:
            self.hot[p] = now
        for p in grown:
            self.hot[p] = self.grown[p] = now
        if len(self.sizes) > self.MAX_SIZES:
            self.sizes = {p: n for p, n in self.sizes.items() if p in self.hot}
        wall_ns = time.time_ns()
        self.sigs = {}
        for p, t in list(self.hot.items()):
            sig = _sig(p)
            if sig is not None:
                if self.sizes.get(p, sig[0]) != sig[0]:
                    self.grown[p] = now
                self.sizes[p] = sig[0]
            written = sig is not None and (wall_ns - sig[1] <= HOT_S * 1e9 or now - self.grown.get(p, now - HOT_S - 1) <= HOT_S)
            # * lu, ou ecrit, il y a plus de `HOT_S` (historique lu par le rattrapage) : hors veille
            if now - t > HOT_S or not written:
                del self.hot[p]
                self.grown.pop(p, None)
            else:
                self.sigs[p] = sig
        for p in dirs:
            self.sigs[p] = _dir_sig(p, wall_ns)

    def changed(self) -> bool:
        return any(_sig(p) != sig for p, sig in self.sigs.items())


def _source_stats(files_checked: int = 0, files_read: int = 0, events_written: int = 0, errors: list[str] | None = None,
                  duration_ms: float = 0.0, pending: int = 0, **extra: Any) -> dict[str, Any]:
    return {"files_checked": files_checked, "files_read": files_read, "events_written": events_written,
            "errors": list(errors or []), "duration_ms": duration_ms, "pending": pending, **extra}


class Collector:
    """Collecteur continu d'un dossier AgentWatch. `run_once` (un passage), `backfill` (tout l'historique),
    `run_forever` (boucle). Les dossiers sources viennent de la configuration, ou des arguments (tests, essais)."""

    def __init__(self, home: str | os.PathLike[str], cfg: dict[str, Any] | None = None, *,
                 claude_projects_dir: str | os.PathLike[str] | None = None,
                 codex_sessions_dir: str | os.PathLike[str] | None = None, sources: tuple[str, ...] | None = None,
                 codex_sink: Callable[[dict[str, Any], list[dict[str, Any]]], None] | None = None,
                 on_tick: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.home = os.path.abspath(os.fspath(home))
        self.cfg = _with_dirs(load_config(self.home) if cfg is None else cfg, claude_projects_dir, codex_sessions_dir)
        self.settings = settings(self.cfg)
        self.sources = tuple(s for s in (sources or self.settings["sources"]) if s in SOURCES)
        self.store = EventStore(self.home, self.cfg)
        self.codex_sink = codex_sink
        self.on_tick = on_tick
        self.watch = Watch()
        self.status: dict[str, Any] = {}
        self._lock: F.FollowLock | None = None
        self._logged: dict[str, float] = {}
        self._spool_next = 0.0
        self._history_logged = False

    # ------------------------------------------------------------------ chemins
    @property
    def claude_dir(self) -> str:
        return os.path.abspath(str(T.claude_projects_dir(self.cfg)))

    @property
    def codex_dir(self) -> str:
        return os.path.abspath(str(codex_sessions_dir(self.cfg)))

    def _recent_files(self) -> list[str]:
        """Fichiers deja suivis actifs depuis moins de `HOT_S` (index des imports) : surveilles des le demarrage."""
        cut_ns = time.time_ns() - int(HOT_S * 1e9)
        out: list[str] = []
        try:
            if "claude" in self.sources:
                for k, e in T.load_index(self.home)["files"].items():
                    if max((e.get("sig") or [0, 0])[1], int(e.get("last_ns") or 0)) >= cut_ns:
                        out.append(os.path.join(self.claude_dir, k))
            if "codex" in self.sources:
                for k, e in (R.load_state(self.home).get("files") or {}).items():
                    if int((e or {}).get("last_ns") or 0) >= cut_ns:
                        out.append(RIO.existing(k) or k)
        except (OSError, TypeError, ValueError, AttributeError):
            pass                   # * index illisible : la veille se remplit au fil des passages
        return out

    def _watch_dirs(self) -> list[str]:
        dirs: list[str] = []
        if "claude" in self.sources:
            dirs += [self.claude_dir, *(e.path for e in _subdirs(self.claude_dir))]
        if "codex" in self.sources:
            dirs += _newest_chain(self.codex_dir, 3)
        return dirs

    # ------------------------------------------------------------------ verrou
    @contextmanager
    def _exclusive(self, kind: str = "oneshot") -> Iterator[bool]:
        """Verrou du collecteur pour un passage isole (deja tenu par `run_forever` : rien a faire). `kind` : `oneshot`
        (un passage, ne lit pas les demandes d'arret) ou `collector` (rattrapage, arretable)."""
        if self._lock is not None:
            yield True
            return
        lock = F.FollowLock(self.home, kind)
        if not lock.acquire():
            yield False
            return
        self._lock = lock
        try:
            yield True
        finally:
            self._lock = None
            lock.release()

    def _busy(self) -> dict[str, Any]:
        return {"busy": True, "files_read": 0, "events_written": 0, "pending": 0, "duration_ms": 0.0,
                "errors": ["un autre collecteur AgentWatch tient le verrou : rien n'a ete lu"]}

    # ------------------------------------------------------------------ sources
    def _progress_sink(self, progress: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any], list[Any]], None]:
        """Lots Codex ecrits -> `progress` (rattrapage), puis le `codex_sink` du collecteur."""
        seen = {"files": 0, "events": 0}

        def sink(summ: dict[str, Any], events: list[Any]) -> None:
            seen["files"] += 1
            seen["events"] += len(events)
            if self.codex_sink is not None:
                self.codex_sink(summ, events)
            progress({"source": "codex", "files_read": seen["files"], "events_written": seen["events"]})
        return sink

    def _codex(self, budget_s: float | None, chunk: int, progress: Callable[[dict[str, Any]], None] | None) -> dict[str, Any]:
        sink = self.codex_sink if progress is None else self._progress_sink(progress)
        deadline = time.monotonic() + budget_s if budget_s else None
        # * Etat de l'import garde en memoire d'un passage a l'autre (relu seulement s'il a change sur disque).
        raw = R.import_changed_rollouts(self.store, self.cfg, days=None, sink=sink, deadline=deadline, max_bytes=chunk,
                                        reuse_state=True)
        return _source_stats(raw["files_checked"], raw["files_read"], raw["events"], raw["errors"], raw["duration_ms"],
                             raw["deferred"] + raw["more"], lines=raw["lines"], bytes=raw["bytes"],
                             skipped_zstd=raw["skipped_zstd"], read_paths=raw["read_paths"])

    def _claude(self, budget_s: float | None, chunk: int, progress: Callable[[dict[str, Any]], None] | None) -> dict[str, Any]:
        deadline = time.monotonic() + budget_s if budget_s else None
        relay = (lambda p: progress({"source": "claude", **p})) if progress is not None else None
        raw = T.import_changed(self.home, self.cfg, days=None, progress=relay, store=self.store, deadline=deadline,
                               max_bytes=chunk)
        return _source_stats(raw["files_checked"], raw["files_read"], raw["events_written"], raw["errors"],
                             raw["duration_ms"], raw["deferred"] + raw["more"], lines=raw["lines"], bytes=raw["bytes"],
                             open_files=raw["open_files"], files_opened=raw["files_opened"], read_paths=raw["read_paths"])

    def _spool(self) -> dict[str, Any]:
        """Compacte en segment le spool des sessions inactives (ou trop remplies). `files_read` : fichiers du spool
        compactes ; aucun evenement nouveau (`events_written` 0)."""
        t0 = time.perf_counter()
        idle_ns = int(self.settings["spool_idle_s"] * 1e9)
        limit = int(self.settings["spool_max_files"])
        now_ns = time.time_ns()
        out = _source_stats(sessions_compacted=0)
        for client in _subdirs(self.store.spool_s):
            for sdir in _subdirs(client.path):
                count, newest = _spool_files(sdir.path)
                out["files_checked"] += count
                if not count or (count < limit and now_ns - newest < idle_ns):
                    continue
                try:
                    moved = self.store.compact_session(client.name, sdir.name)
                except OSError as exc:
                    if len(out["errors"]) < _SPOOL_LIMIT_ERRORS:
                        out["errors"].append(f"{client.name}/{sdir.name} : {type(exc).__name__}: {exc}")
                    continue
                out["files_read"] += moved
                out["sessions_compacted"] += bool(moved)
        out["duration_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return out

    def _guarded(self, source: str, fn: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            return fn(*args)
        except Exception as exc:  # noqa: BLE001 - une source en panne n'arrete pas les autres
            self._log_trace(source, exc)
            return _source_stats(errors=[f"{type(exc).__name__}: {exc}"],
                                 duration_ms=round((time.perf_counter() - t0) * 1000, 1), failed=True)

    def _pass(self, budget_s: float | None, spool: bool, progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        chunk = int(self.settings["chunk_bytes"])
        res: dict[str, Any] = {}
        if "codex" in self.sources:
            res["codex"] = self._guarded("codex", self._codex, budget_s, chunk, progress)
        if "claude" in self.sources:
            res["claude"] = self._guarded("claude", self._claude, budget_s, chunk, progress)
        if "spool" in self.sources and spool:
            res["spool"] = self._guarded("spool", self._spool)
        rows = [v for v in res.values()]
        res.update(files_read=sum(r["files_read"] for r in rows), events_written=sum(r["events_written"] for r in rows),
                   pending=sum(r["pending"] for r in rows), errors=[f"{s} : {e}" for s, r in res.items() for e in r["errors"]],
                   duration_ms=round((time.perf_counter() - t0) * 1000, 1))
        return res

    # ------------------------------------------------------------------ API (contrat K1)
    def run_once(self, budget_s: float | None = None) -> dict[str, Any]:
        """Un passage : rollouts et transcripts nouveaux ou modifies depuis leur derniere lecture (un fichier jamais lu
        l'est, quel que soit son age), chaque fichier borne a `chunk_bytes`, puis la compaction du spool. `budget_s` :
        aucun fichier commence au-dela (par source). Rend {codex, claude, spool: {files_checked, files_read,
        events_written, errors, duration_ms, pending, ...}, files_read, events_written, pending, errors, duration_ms} ;
        `pending` > 0 : reste a lire (tranches, fichiers reportes). `busy` si un autre collecteur tient le verrou."""
        with self._exclusive() as mine:
            if not mine:
                return self._busy()
            try:
                with background_thread(self.settings["background_priority"]):
                    res = self._pass(budget_s, spool=True)
                if not res["pending"] and budget_s is None:
                    mark_history_read(self.home, self.sources, "collect --once")
                return res
            finally:
                T.flush_index()

    def backfill(self, progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Premier passage : tout l'historique (rollouts `.jsonl` / `.jsonl.zst` et transcripts, quel que soit leur
        age), par passages bornes en memoire jusqu'a ce que rien ne reste. `progress(etat)` : apres chaque fichier
        Codex lu, chaque session Claude, et chaque passage ({"source": "pass", passes, files_read, events_written,
        pending}). Une demande d'arret (`--stop-follow`) ou Ctrl+C l'interrompt entre deux passages ; la suite reprend
        au passage suivant, sans doublon. Rend les totaux par source, `passes`, `complete`, `reason`."""
        with self._exclusive("collector") as mine:
            if not mine:
                return self._busy()
            totals = {s: _source_stats() for s in self.sources}
            out: dict[str, Any] = {"passes": 0, "complete": False, "reason": None}
            t0 = time.perf_counter()
            F.clear_stop(self.home)
            self._begin("rattrapage", 0.0)
            try:
                with background_thread(self.settings["background_priority"]):
                    while out["reason"] is None:
                        res = self._pass(BACKFILL_BUDGET_S, spool=out["passes"] == 0, progress=progress)
                        out["passes"] += 1
                        _accumulate(totals, res)
                        self._after_pass(res, 0.0)
                        if progress is not None:
                            progress({"source": "pass", "passes": out["passes"], "files_read": res["files_read"],
                                      "events_written": res["events_written"], "pending": res["pending"]})
                        if not res["pending"]:
                            out.update(complete=True, reason="rattrapage termine")
                        elif not (res["files_read"] or res["events_written"]
                                  or any((res.get(s) or {}).get("files_opened") for s in SOURCES)):
                            out["reason"] = "rien n'avance : fichiers a lire laisses au collecteur continu"
                        else:
                            out["reason"] = self._stop_asked()
            except KeyboardInterrupt:
                out["reason"] = "interruption clavier"
            finally:
                RIO.close_parked()
                T.flush_index()          # * index des transcripts a ecriture espacee : enregistre avant le verrou
                self._end(out["reason"] or "interrompu")
            out.update(totals, duration_ms=round((time.perf_counter() - t0) * 1000, 1))
            return out

    def run_forever(self, stop_event: threading.Event | None = None, interval_s: float = 2.0, *, standby: bool = True,
                    lock: F.FollowLock | None = None) -> dict[str, Any]:
        """Boucle du collecteur jusqu'a `stop_event`, une demande d'arret ecrite (`--stop-follow`) ou Ctrl+C. Ne leve
        jamais. Verrou tenu par un autre collecteur : attente (`standby`, nouvel essai toutes les 10 s), sinon retour
        immediat ({"started": False}). `lock` : verrou deja pris par l'appelant (`import-rollouts --follow`).
        Rend {"started", "ticks", "reason"}."""
        stop_event = threading.Event() if stop_event is None else stop_event
        held: F.FollowLock | None = None
        try:
            held = lock if lock is not None else self._acquire(stop_event, standby)
            if held is None:
                return {"started": False, "ticks": 0, "reason": "un autre collecteur tient le verrou"}
            self._lock = held
            try:
                return self._loop(stop_event, max(0.5, float(interval_s)))
            finally:
                self._lock = None
                if lock is None:
                    held.release()
        except Exception as exc:  # noqa: BLE001 - dernier recours : la console continue sans collecteur
            self._log_trace("collecteur", exc)
            return {"started": held is not None, "ticks": 0, "reason": f"{type(exc).__name__}: {exc}"}

    # ------------------------------------------------------------------ boucle
    def _acquire(self, stop_event: threading.Event, standby: bool) -> F.FollowLock | None:
        while True:
            lock = F.FollowLock(self.home, "collector")
            if lock.acquire():
                return lock
            if not standby or stop_event.wait(STANDBY_S):
                return None

    def _loop(self, stop_event: threading.Event, base: float) -> dict[str, Any]:
        F.clear_stop(self.home)        # * une demande restee d'un arret precedent ne doit pas arreter ce collecteur
        self._begin("continu", base)
        self.watch.rebuild([], [], time.monotonic(), grown=self._recent_files())
        idle_max = max(base, float(self.settings["idle_interval_s"]))
        interval, ticks, reason = base, 0, "arret demande par le programme hote"
        try:
            with background_thread(self.settings["background_priority"]):
                while not stop_event.is_set():
                    started = time.monotonic()
                    try:
                        interval = self._tick(base, interval, idle_max)
                    except Exception as exc:  # noqa: BLE001 - jamais d'arret sur un incident : journal, puis attente
                        self._log_trace("collecteur", exc)
                        interval = idle_max
                    ticks += 1
                    why = self._wait(stop_event, interval, started + base)
                    if why is not None:
                        reason = why
                        break
        except KeyboardInterrupt:
            reason = "interruption clavier"
        finally:
            RIO.close_parked()
            T.flush_index()              # * index des transcripts a ecriture espacee : enregistre avant le verrou
            self._end(reason)
        return {"started": True, "ticks": ticks, "reason": reason}

    def _tick(self, base: float, interval: float, idle_max: float) -> float:
        """Un passage du collecteur continu ; rend l'attente avant le suivant : courte pendant un rattrapage, `base` apres
        une activite, doublee (jusqu'a `idle_max`) sans activite."""
        spool = time.monotonic() >= self._spool_next
        if spool:
            self._spool_next = time.monotonic() + float(self.settings["spool_check_s"])
        res = self._pass(float(self.settings["pass_budget_s"]), spool=spool)
        if res["pending"]:
            delay = BACKLOG_PAUSE_S
        else:
            delay = base if res["events_written"] or res["files_read"] else min(idle_max, max(base, interval) * 2)
        self._after_pass(res, delay)
        if self.on_tick is not None:
            try:
                self.on_tick(res)
            except Exception as exc:  # noqa: BLE001 - un affichage en panne n'arrete pas la collecte
                self._log_trace("affichage", exc)
        return delay

    def _wait(self, stop_event: threading.Event, delay: float, earliest: float) -> str | None:
        """Attente avant le passage suivant ; rend la raison d'un arret, ou None (passage a faire : delai ecoule, ou un
        fichier surveille a bouge, pas avant `earliest`)."""
        end = time.monotonic() + delay
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            if stop_event.wait(min(1.0, left)):
                return "arret demande par le programme hote"
            why = self._stop_asked()
            if why is not None:
                return why
            if time.monotonic() >= earliest and self.watch.changed():
                return None

    def _stop_asked(self) -> str | None:
        asked = F.stop_requested(self.home)
        if asked is None:
            return None
        F.clear_stop(self.home)
        return f"arret demande : {asked.get('reason') or 'sans motif'}"

    # ------------------------------------------------------------------ battement et journal
    def _begin(self, mode: str, base: float) -> None:
        from agentwatch import __version__
        now = time.time()
        # * Historique deja lu en entier une fois : un redemarrage ne refait pas croire a un rattrapage interrompu.
        done = history_read(self.home)
        self._history_logged = False
        self.status = {"kind": "collector", "mode": mode, "pid": os.getpid(), "started_at": F.now_iso(now),
                       "started": F.now_iso(now), "started_epoch": now, "last_tick_at": None, "last_tick": None,
                       "last_tick_epoch": None, "ticks": 0, "cycles": 0, "interval_s": base, "base_interval_s": base,
                       "sources": list(self.sources), "dirs": {"claude_projects": self.claude_dir, "codex_sessions": self.codex_dir},
                       "repo": str(Path(__file__).resolve().parent.parent.parent), "version": __version__,
                       "stats": {}, "totals": {s: {"files_read": 0, "events_written": 0} for s in self.sources},
                       "backlog": None, "backfill": {"done": bool(done), "done_at": (done or {}).get("time")},
                       "last_import": None,
                       "last_error": None, "errors": [], "stopped": None}
        self._write_status()
        self._log(f"collecteur demarre ({mode} ; pid {os.getpid()}, sources {', '.join(self.sources)}, "
                  f"AgentWatch {__version__}, depot {self.status['repo']})")

    def _after_pass(self, res: dict[str, Any], interval: float) -> None:
        now = time.time()
        st = self.status
        st.update(last_tick_at=F.now_iso(now), last_tick=F.now_iso(now), last_tick_epoch=now, interval_s=interval,
                  ticks=st.get("ticks", 0) + 1, cycles=st.get("cycles", 0) + 1, backlog=res["pending"] > 0)
        st["stats"] = {s: {k: (len(v) if k == "errors" else v) for k, v in res[s].items() if k != "read_paths"}
                       for s in SOURCES if s in res}
        for s in SOURCES:
            if s in res and s in st["totals"]:
                for k in ("files_read", "events_written"):
                    st["totals"][s][k] += res[s][k]
        if res["events_written"]:
            st["last_import"] = {"time": st["last_tick"], "files": res["files_read"], "events": res["events_written"]}
        if not res["pending"] and not self._history_logged:
            self._history_logged = True
            skipped = int((res.get("codex") or {}).get("skipped_zstd") or 0)
            if not st["backfill"]["done"]:
                st["backfill"] = {"done": True, "done_at": st["last_tick"]}
            mark_history_read(self.home, self.sources, "collecteur")
            self._log(f"rattrapage termine : {sum(t['events_written'] for t in st['totals'].values())} evenement(s) "
                      f"importe(s) depuis le demarrage"
                      + (f" ; {skipped} rollout(s) .zst non lu(s) faute de decompresseur (voir agentwatch doctor)"
                         if skipped else ""))
        for s in SOURCES:
            for e in (res.get(s) or {}).get("errors") or []:
                self._note_error(s, e)
        self.watch.rebuild([p for s in ("codex", "claude") for p in (res.get(s) or {}).get("read_paths") or []],
                           self._watch_dirs(), time.monotonic())
        self._write_status()

    def _end(self, reason: str) -> None:
        self.status["stopped"] = {"time": F.now_iso(), "reason": reason}
        self._write_status()
        self._log(f"collecteur arrete : {reason}")

    def _write_status(self) -> None:
        try:
            os.makedirs(longpath(os.path.dirname(F.collector_status_path(self.home))), exist_ok=True)
            atomic_write_json(F.collector_status_path(self.home), self.status, fsync=False)
        except OSError as exc:
            self._note_error("collecteur", f"battement non ecrit : {type(exc).__name__}: {exc}")

    def _log(self, line: str) -> None:
        F.append_log(self.home, line, F.COLLECTOR_LOG_FILENAME)

    def _note_error(self, source: str, error: str) -> None:
        """Erreur d'un passage : battement (`last_error`, `errors`) et journal, une meme erreur au plus toutes les
        10 min (un fichier illisible n'inonde pas le journal a chaque passage)."""
        now = time.monotonic()
        item = {"time": F.now_iso(), "source": source, "error": str(error)[:300]}
        self.status["last_error"] = item
        key = f"{source}|{item['error']}"
        last = self._logged.get(key)
        if last is not None and now - last < ERROR_REPEAT_S:
            return
        if len(self._logged) > 500:
            self._logged.clear()
        self._logged[key] = now
        self.status["errors"] = ([item] + list(self.status.get("errors") or []))[:MAX_ERRORS]
        self._log(f"! {source} : {item['error']}")

    def _log_trace(self, source: str, exc: BaseException) -> None:
        """Exception inattendue : erreur notee (battement), pile d'appels au journal la premiere fois (10 min)."""
        message = f"{type(exc).__name__}: {exc}"
        fresh = self._logged.get(f"{source}|{message[:300]}") is None
        self._note_error(source, message)
        if fresh:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__, limit=6)).strip()
            self._log(f"  pile d'appels ({source}) :\n{tb}")


def _spool_files(sdir: str) -> tuple[int, int]:
    """(fichiers d'evenement, heure la plus recente : nom ou date d'ecriture) d'un dossier de session du spool."""
    count, newest = 0, 0
    try:
        with os.scandir(longpath(sdir)) as it:
            for e in it:
                if not e.name.endswith(".json") or e.name.startswith("_"):
                    continue
                count += 1
                ns = spool_name_info(e.name)[0] or 0
                try:
                    ns = max(ns, e.stat().st_mtime_ns)
                except OSError:
                    pass
                newest = max(newest, ns)
    except OSError:
        return 0, 0
    return count, newest


def _accumulate(totals: dict[str, dict[str, Any]], res: dict[str, Any]) -> None:
    for s, acc in totals.items():
        row = res.get(s)
        if not row:
            continue
        for k in ("files_checked", "files_read", "events_written", "duration_ms"):
            acc[k] += row[k]
        acc["errors"] += row["errors"]
        acc["pending"] = row["pending"]
        if row.get("skipped_zstd"):          # * memes fichiers revus a chaque passage : le maximum, pas la somme
            acc["skipped_zstd"] = max(int(acc.get("skipped_zstd") or 0), int(row["skipped_zstd"]))


# --------------------------------------------------------------------------- historique lu (premier rattrapage)
HISTORY_FILENAME = "history.json"


def history_path(home: str | os.PathLike[str]) -> str:
    return os.path.join(os.fspath(home), "import", HISTORY_FILENAME)


def history_read(home: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Trace du premier passage complet sur tout l'historique ({time, by, sources}), sinon None. A defaut de trace, un
    battement d'une version precedente qui dit son rattrapage termine compte aussi."""
    data = F.read_json(history_path(home))
    if data.get("time"):
        return data
    backfill = F.read_json(F.collector_status_path(os.fspath(home))).get("backfill")
    if isinstance(backfill, dict) and backfill.get("done") is True:
        return {"time": backfill.get("done_at"), "by": "collecteur"}
    return None


def mark_history_read(home: str | os.PathLike[str], sources: tuple[str, ...] | list[str], by: str) -> None:
    """Tout l'historique a ete lu une fois (passage sans fenetre de jours ni reste a lire) : ecrit une seule fois.
    Les lectures avant un rapport, bornees a quelques jours, ne l'ecrivent jamais."""
    if F.read_json(history_path(home)).get("time"):
        return
    try:
        os.makedirs(longpath(os.path.dirname(history_path(home))), exist_ok=True)
        atomic_write_json(history_path(home), {"time": F.now_iso(), "by": by, "sources": list(sources)}, fsync=False)
    except OSError:
        pass              # ? au pire, l'avertissement « historique pas entierement lu » reste jusqu'au passage suivant


# --------------------------------------------------------------------------- etat (contrat K1)
def _state(running: bool, current: dict[str, Any], unified: bool, fresh: bool, kind: str | None = None,
           holder_pid: Any = None) -> str:
    if not running:
        return "stopped" if current else "never"
    if kind == "oneshot":
        return "busy"       # * import ponctuel (avant un rapport, collect --once) : se termine seul
    same = holder_pid is None or current.get("pid") == holder_pid
    if fresh and same:
        return "running" if unified else "follow"
    if kind in ("collector", "follow"):
        # * Detenteur connu : battement d'un autre processus (il demarre, premier passage en cours) ou trop ancien.
        return "stalled" if same else "starting"
    if unified and current and not current.get("stopped"):
        return "stalled"
    return "busy"           # * verrou tenu sans trace de detenteur (version precedente) : import ponctuel suppose


def collector_status(home: str | os.PathLike[str], now: float | None = None) -> dict[str, Any]:
    """Etat du collecteur d'apres son verrou, la trace de son detenteur et son battement. `state` : running (verrou
    tenu, battement recent), follow (`import-rollouts --follow`, Codex seul), starting (collecteur qui demarre ou fait
    son premier passage), stalled (battement ancien), busy (import ponctuel), unknown (verrou illisible), stopped,
    never. `alive` : running ou follow. Plus le dernier passage, la derniere erreur, les statistiques du dernier
    passage et `detail_fr`."""
    home_s = os.fspath(home)
    hb = F.read_json(F.collector_status_path(home_s))
    legacy = F.read_json(F.status_path(home_s))
    lock = F.lock_state(home_s)
    running = lock != "free"
    who = F.holder(home_s) if lock == "held" else {}
    now = time.time() if now is None else now
    unified = bool(hb) and F.status_stamp(hb) >= F.status_stamp(legacy)
    current = hb if unified else legacy
    age = max(0.0, now - float(current["last_tick_epoch"])) if current.get("last_tick_epoch") else None
    beat = F.status_stamp(current)
    fresh = (running and beat > 0 and not current.get("stopped")
             and now - beat <= max(STALE_S, 4 * float(current.get("interval_s") or 0) + 30))
    state = "unknown" if lock == "unknown" else _state(running, current, unified, fresh, who.get("kind"), who.get("pid"))
    mine = hb if unified else {}
    pid = who.get("pid") or current.get("pid")
    out = {"alive": state in ("running", "follow"), "running": running, "state": state,
           "holder": who.get("kind"),
           "pid": pid if state in ("running", "follow", "stalled", "starting") else None,
           "started_at": current.get("started_at") or current.get("started"),
           "last_tick_at": current.get("last_tick_at") or current.get("last_tick"),
           "last_tick_age_s": None if age is None else round(age, 1), "interval_s": current.get("interval_s"),
           "mode": mine.get("mode") or ("follow" if current else None), "last_error": mine.get("last_error"),
           "errors": current.get("errors") or [], "stats": mine.get("stats"), "totals": mine.get("totals"),
           "backlog": mine.get("backlog"), "backfill": mine.get("backfill"),
           "stopped": current.get("stopped") if state in ("stopped", "busy") else None,
           "sources": mine.get("sources") or (["codex"] if current else []),
           "log": F.log_path(home_s, F.COLLECTOR_LOG_FILENAME if unified or not legacy else F.LOG_FILENAME),
           "status_file": F.collector_status_path(home_s) if unified or not legacy else F.status_path(home_s),
           "lock_file": os.path.join(home_s, "import", F.LOCK_FILENAME)}
    if state == "starting" and who.get("kind") == "follow":
        out["sources"] = ["codex"]
    out["detail_fr"] = _detail_fr(out)
    return out


def _detail_fr(st: dict[str, Any]) -> str:
    from agentwatch.config import command
    age = st["last_tick_age_s"]
    since = f", dernier passage il y a {age:.0f} s" if age is not None else ""
    if st["state"] == "running":
        work = " ; rattrapage de l'historique en cours" if st.get("backlog") else ""
        return f"collecteur en marche (pid {st['pid']}{since}){work}"
    if st["state"] == "follow":
        return (f"suivi des rollouts Codex seul (import-rollouts --follow, pid {st['pid']}{since}) : les transcripts "
                f"Claude Code ne sont pas lus ; l'arreter (`{command('stop')}`) puis lancer `{command('start')}`")
    if st["state"] == "starting":
        what = "suivi des rollouts (import-rollouts --follow)" if st.get("holder") == "follow" else "collecteur"
        return f"{what} en demarrage (pid {st['pid']}) : premier passage en cours"
    if st["state"] == "stalled":
        return f"collecteur bloque : verrou tenu (pid {st['pid']}) mais aucun passage recent{since} ; voir {st['log']}"
    if st["state"] == "busy":
        return "un import AgentWatch ponctuel tient le verrou (rapport en cours, collect --once) : il se termine seul"
    if st["state"] == "unknown":
        return (f"etat inconnu : verrou du collecteur illisible ({st['lock_file']}, droits ?) ; verifier les droits "
                "sur ce fichier")
    if st["state"] == "stopped":
        stop = st.get("stopped") or {}
        why = f"arrete le {stop.get('time')} : {stop.get('reason')}" if stop else "arret non consigne (processus tue ?)"
        return f"collecteur arrete ({why}) ; relance : `{command('start')}`"
    return f"collecteur jamais lance avec ce dossier ; lancer `{command('start')}`"


# --------------------------------------------------------------------------- `import-rollouts --follow`
def run_follow(home: str | os.PathLike[str], cfg: dict[str, Any], interval_s: float = 2.0,
               out: Callable[[str], None] = print, err: Callable[[str], None] = print,
               lock: F.FollowLock | None = None, stop_event: threading.Event | None = None) -> int:
    """`import-rollouts --follow` sur le collecteur unifie : une ligne datee par passage qui apporte du nouveau (resume
    Codex de `LiveDigest`, evenements Claude), les erreurs sur `err`. Rend 0 a l'arret (Ctrl+C, `--stop-follow`), 3 si
    un autre collecteur tient le verrou. `lock` : verrou deja pris par l'appelant."""
    digest = R.LiveDigest(os.fspath(home))
    warned = [False]

    def on_tick(res: dict[str, Any]) -> None:
        stamp = time.strftime("%H:%M:%S ")
        if digest.active():
            out(stamp + digest.line())
            digest.reset()
        claude = res.get("claude") or {}
        if claude.get("events_written"):
            out(f"{stamp}Claude Code : +{claude['events_written']} evenement(s), {claude['files_read']} transcript(s) lu(s)")
        skipped = int((res.get("codex") or {}).get("skipped_zstd") or 0)
        if skipped and not warned[0]:
            warned[0] = True      # * memes fichiers revus a chaque passage : dit une fois
            err(f"  ! {skipped} rollout(s) Codex .zst non lu(s) : {RIO.zstd_support()[1]}")
        for e in res["errors"]:
            err(f"  ! {e}")

    collector = Collector(home, cfg, codex_sink=digest.feed, on_tick=on_tick)
    got = collector.run_forever(stop_event, interval_s, standby=False, lock=lock)
    if not got["started"]:
        st = collector_status(home)
        err(f"un autre collecteur AgentWatch tourne deja (pid {st.get('pid')}) : rien n'est lance. Etat : "
            f"{st['status_file']} ; journal : {st['log']}")
        return 3
    out(f"collecteur arrete : {got['reason']}")
    return 0
