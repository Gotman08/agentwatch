"""Resultats derives de chaque session, gardes sous `<home>/index/derived` : formes (proposals, trends), lignes MCP
(mcp) et ligne de tendances (trends).

# * `proposals`, `mcp` et `trends` reconstruisaient chaque session a chaque appel (decodage JSON, correlation, intentions
#   shell : 65 a 80 % de leur duree, 177 s pour `proposals` sur 354 sessions reelles). Ce qu'ils en gardent est petit :
#   un fichier par session (`<home>/index/derived/<client>/<session>.json`) le conserve, et la session n'est rechargee
#   que si une partie demandee manque ou n'est plus valable.
# * Valable = meme environnement et meme signature de session. Environnement : version d'AgentWatch, empreinte du code
#   source de tout le paquet (une correction d'un detecteur, des formes ou des lignes MCP recalcule tout, sans numero de
#   version a tenir a jour), configuration (sauf collector, console, health, retention_days et les cles d'execution
#   `_config_path`, `_config_warnings`), dossier de donnees resolu (`_data_home`), dossier utilisateur (chemins ramenes
#   a `~`), et ce que l'analyse relit hors du store (`_outside`) : dossier des rollouts Codex resolu
#   (`health.codex_sessions_dir`), lecteur des rollouts compresses, version de Python ; celui des transcripts Claude
#   tient a la section `transcripts` et a `~`. Les lignes de `session-rows.json` ne retiennent que les reglages
#   qu'elles lisent (`rows_key`).
#   Signature : nom, taille et date de chaque segment et de chaque fichier du spool, les fichiers memes que lit
#   `read_session_events`. Un evenement ajoute, une compaction, une fusion ou un `prune` la changent.
# * Ecriture seulement si la signature est la meme avant et apres la lecture (aucun ecrivain entre les deux), atomique
#   (fichier temporaire puis remplacement), sans fsync (simple cache). Entree illisible, abimee (somme de controle zlib)
#   ou d'un autre environnement = absente. Dossier en lecture seule : rien n'est ecrit, la commande marche comme avant.
#   Les fichiers des sessions disparues du store sont supprimes a la fin de chaque parcours complet.
# * Rien n'est garde d'une lecture empechee (OSError sur un segment ou un fichier du spool : verrou d'un antivirus sous
#   Windows, ou `os.access` ne voit rien, erreur d'entree-sortie) ni d'une partie qui porte un echec interne (formes en
#   erreur, gain non chiffre par erreur interne : MemoryError...) : peut-etre passagers, ils sont recalcules a l'appel
#   suivant. Une ligne JSON illisible l'est a chaque lecture : la vue reste gardee.
# * Une partie n'est gardee que si elle se relit a l'identique : objets JSON simples (dict a cles texte, list, str, int,
#   float, bool, None ; ni tuple, ni ensemble, ni sous-classe), verifies avant l'ecriture. La valeur relue est alors
#   celle que le calcul vient de rendre ; sinon la partie est recalculee a chaque appel.
# * Chaque entree garde aussi la base du tri des sessions (vide ?, derniere heure, dossier du projet) : une session
#   ecartee par la fenetre ou par `--project` ne se recharge plus, avec le meme motif compte qu'apres chargement.
# * Filtre `--project` avant tout chargement : dossier du projet lu dans la base ci-dessus, sinon dans la ligne de
#   `index/session-rows.json` (`agentwatch sessions`) ecrite dans le meme environnement (`rows_key`) si sa signature
#   (`row_sig` : resume et fichiers de la session) est celle du moment (meme regle que list_sessions),
#   seulement quand le motif compte ne peut pas changer (voir `_row_excludes`). Sinon la session est chargee et jugee
#   sur sa vue, comme avant.
# ! Fige ce que la lecture d'une session va chercher hors du store (statut de sortie relu dans le rollout Codex ou le
#   transcript Claude, `core.intent.reinterpret_exit_status`) : comme la base de la console, le resultat reste celui du
#   premier calcul tant que la session, le code et ces emplacements ne changent pas (un rollout ajoute ou retire dans le
#   meme dossier ne recalcule rien). Supprimer `<home>/index/derived` force le recalcul.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import os
import sys
import time
import zlib
from typing import Any, Callable, Iterator

from agentwatch import __version__
from agentwatch.collector.store import SEGMENTS_DIRNAME, SPOOL_DIRNAME, atomic_write_bytes, longpath, read_failed

FORMAT = 1
DIRNAME = ("index", "derived")
# * Sections que l'analyse d'une session ne lit pas (collecte, console, retention), ou dont elle ne lit qu'un emplacement
#   (sante : `codex_sessions_dir`, dans l'environnement une fois resolu par `_outside`) : les autres reglages de la sante
#   (silence_minutes, codex_days...) ne recalculent rien.
CFG_IGNORED = frozenset({"collector", "console", "health", "retention_days"})
_TMP_MAX_AGE_NS = 600 * 1_000_000_000
_SOURCE_MEMO: dict[str, str | None] = {}

Build = Callable[[Any, tuple[str, ...], str, str], dict[str, Any]]
Accept = Callable[[str, Any], bool]


# ---------------------------------------------------------------------------------------------- environnement
def _source_digest_of(root: str) -> str | None:
    h = hashlib.sha256()
    count = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            for name in sorted(filenames):
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, "rb") as fh:
                    data = fh.read()
                h.update(os.path.relpath(path, root).replace(os.sep, "/").encode("utf-8", "replace") + b"\0")
                h.update(hashlib.sha256(data).digest())
                count += 1
    except OSError:
        return None
    return h.hexdigest() if count else None


def source_digest() -> str | None:
    """Empreinte du code source du paquet agentwatch (chemin relatif et contenu de chaque .py), calculee une fois par
    processus ; None si les sources sont illisibles (paquet sans .py) : le cache est alors desactive."""
    import agentwatch
    root = os.path.dirname(os.path.abspath(agentwatch.__file__))
    if root not in _SOURCE_MEMO:
        _SOURCE_MEMO[root] = _source_digest_of(root)
    return _SOURCE_MEMO[root]


def _outside(cfg: dict[str, Any]) -> str:
    """Ce que l'analyse d'une session relit hors du store et que la configuration retenue ne dit pas : dossier des
    rollouts Codex resolu (`health.codex_sessions_dir`, sinon `~/.codex/sessions` ; statut de sortie relu dans la source
    d'un appel, `core.intent.reinterpret_exit_status`, `reports.stats`), lecteur des rollouts compresses (module et
    version, ou aucun : `.jsonl.zst` illisibles) et version de Python.

    # * Dossier des transcripts Claude : deja dans l'environnement (section `transcripts` et `~`). Le resoudre ici
    #   importerait collector.transcripts (100 ms sur un Raspberry Pi, pour chaque commande servie par le cache)."""
    from agentwatch.collector.health import codex_sessions_dir
    from agentwatch.collector.rollout_io import zstd_support
    return json.dumps([str(codex_sessions_dir(cfg)), zstd_support()[1], "%d.%d" % sys.version_info[:2]],
                      ensure_ascii=True)


def _data_home(cfg: dict[str, Any]) -> str | None:
    """Dossier de donnees de la configuration (`_config_path`), chemin resolu : la relecture d'une source y cherche la
    cle de masquage (`rollouts.source_key`). Ecrit `--home st` ou `--home /chemin/st`, c'est le meme dossier."""
    folder = os.path.dirname(str(cfg.get("_config_path") or ""))
    return os.path.realpath(folder) if folder else None


def _digest(cfg: dict[str, Any], conf: dict[str, Any]) -> str | None:
    """Empreinte de `conf` (reglages retenus) et de ce qui, hors configuration, change les resultats : version, code
    source, dossier utilisateur, systeme, emplacements relus (`_outside`), dossier de donnees."""
    src = source_digest()
    if src is None:
        return None
    try:
        text = json.dumps(conf, sort_keys=True, ensure_ascii=True, separators=(",", ":"), default=repr)
        outside = _outside(cfg)
        home = json.dumps(_data_home(cfg), ensure_ascii=True)
    except (TypeError, ValueError, OSError, RuntimeError):
        return None
    raw = "\n".join((str(FORMAT), __version__, src, text, os.path.expanduser("~"), sys.platform, outside, home))
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def _env(cfg: dict[str, Any]) -> str | None:
    # * Cles d'execution (`_config_path`, `_config_warnings`) hors de l'empreinte : le chemin tape pour `--home`
    #   (relatif ou absolu) recalculait tout ; seul compte le dossier de donnees resolu (`_data_home`).
    return _digest(cfg, {k: v for k, v in cfg.items() if k not in CFG_IGNORED and not str(k).startswith("_")})


def env_key(cfg: dict[str, Any]) -> str | None:
    """Empreinte de tout ce qui, hors de la session, entre dans les resultats gardes ; None : cache desactive."""
    return _env(cfg)


# * Reglages lus par le chargement d'une session et par sa ligne (`load_session`, `core.correlate`, `core.intent`,
#   relecture des sources) : chemins dans la configuration. Le dossier des rollouts Codex est dans `_outside`, le
#   dossier de donnees dans `_data_home` ; `auto_compact_threshold` ne fait que fusionner des fichiers (signature de la
#   session). Liste tenue par un test qui enregistre les cles lues (tests/test_session_rows.py).
ROW_SETTINGS: tuple[tuple[str, ...], ...] = (("case_insensitive_paths",), ("max_error_chars",),
                                             ("transcripts", "claude_projects_dir"))


def _setting(cfg: Any, path: tuple[str, ...]) -> Any:
    for name in path:
        if not isinstance(cfg, dict):
            return None
        cfg = cfg.get(name)
    return cfg


def rows_key(cfg: dict[str, Any]) -> str | None:
    """Empreinte des lignes de `index/session-rows.json` (core.session.list_sessions) : celle des resultats gardes,
    restreinte aux reglages qu'une ligne lit (`ROW_SETTINGS`). Une correction du code ou de l'un de ces reglages les
    recalcule ; les autres (detecteurs, rapports, `report --rank`, imports automatiques, collecte...) non. None
    (sources illisibles) : lignes liees a la seule version, comme avant."""
    return _digest(cfg, {".".join(path): _setting(cfg, path) for path in ROW_SETTINGS})


# ---------------------------------------------------------------------------------------------- signature d'une session
def _listing(path: str, match: Callable[[str], bool]) -> list[list[Any]] | None:
    """[[nom, taille, date ns]] des fichiers retenus d'un dossier ; [] s'il n'existe pas, None si le dossier ou l'un
    de ces fichiers est illisible (lecture incomplete : rien n'est garde, comme les lignes de list_sessions).
    `os.access` n'est qu'un pre-controle POSIX (sous Windows, il ne voit ni verrou ni droit refuse) : une lecture
    empechee pendant le chargement est vue par `load_signed` (store.ReadFailure)."""
    out: list[list[Any]] = []
    try:
        with os.scandir(longpath(path)) as it:
            for e in it:
                if match(e.name):
                    st = e.stat()
                    if not os.access(e.path, os.R_OK):
                        return None
                    out.append([e.name, st.st_size, st.st_mtime_ns])
    except FileNotFoundError:
        return []
    except OSError:
        return None
    out.sort()
    return out


def _segment_name(name: str) -> bool:
    return fnmatch.fnmatch(name, "segment-*.jsonl")      # * meme motif que read_session_events (glob)


def _spool_name(name: str) -> bool:
    return name.endswith(".json") and not name.startswith("_")


def session_sig(home: str, client: str, skey: str) -> list[Any] | None:
    """Signature des fichiers lus par `read_session_events` ; None si l'un est illisible (rien n'est garde)."""
    seg = _listing(os.path.join(home, SEGMENTS_DIRNAME, client, skey), _segment_name)
    spool = _listing(os.path.join(home, SPOOL_DIRNAME, client, skey), _spool_name)
    if seg is None or spool is None:
        return None
    return [seg, spool]


def row_sig(summary: Any, files: list[Any] | None) -> list[Any] | None:
    """Signature d'une ligne de `index/session-rows.json`, la meme pour `list_sessions` et `cached_rows` : resume de la
    session (nombre d'evenements, premiere et derniere heure, heure d'import) et empreinte de ses fichiers
    (`session_sig`). None si un fichier est illisible : aucune ligne n'est gardee ni servie.

    # ! Le resume seul ne suffisait pas : `reimport` qui corrige un statut (meme evenement, meme nombre, memes heures)
    #   laissait la ligne valable, et `sessions` gardait l'ancien compte d'erreurs pour de bon (trends et report a
    #   jour). Les segments relus portent un autre nom ou une autre date : la signature change."""
    if files is None or not isinstance(summary, dict):
        return None
    data = json.dumps(files, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return [summary.get("count"), summary.get("first_ns"), summary.get("last_ns"), summary.get("import_last_ns"),
            hashlib.sha256(data).hexdigest()]


def current_row_sig(home: str, client: str, skey: str, summary: Any) -> list[Any] | None:
    """Signature d'une ligne pour la session telle qu'elle est sur disque maintenant (`row_sig`)."""
    return row_sig(summary, session_sig(home, client, skey))


# ---------------------------------------------------------------------------------------------- valeurs
def plain(obj: Any) -> bool:
    """Objet JSON simple, relu a l'identique : dict a cles str, list, str, int, float, bool, None (types exacts)."""
    stack = [obj]
    pop, push = stack.pop, stack.extend
    while stack:
        x = pop()
        t = type(x)
        if t is dict:
            for k in x:
                if type(k) is not str:
                    return False
            push(x.values())
        elif t is list:
            push(x)
        elif not (t is str or t is int or t is float or t is bool or x is None):
            return False
    return True


def _encode(value: Any) -> str | None:
    if not plain(value):
        return None
    try:
        data = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    except (TypeError, ValueError, RecursionError):
        return None
    return base64.b64encode(zlib.compress(data, 6)).decode("ascii")


def _decode(text: Any) -> Any:
    """Valeur d'une partie ; leve ValueError si elle est illisible ou abimee."""
    if not isinstance(text, str):
        raise ValueError("partie absente")
    try:
        return json.loads(zlib.decompress(base64.b64decode(text.encode("ascii"), validate=True)))
    except (zlib.error, TypeError, RecursionError) as exc:
        raise ValueError(str(exc)) from None


def base_of(view: Any) -> dict[str, Any]:
    """Ce qui decide si une session est retenue : vide ?, derniere heure d'evenement, dossier du projet."""
    return {"empty": not view.calls and not view.markers, "last_ns": view.last_ns, "project_dir": view.project_dir}


def _base_ok(base: Any) -> bool:
    return (isinstance(base, dict) and type(base.get("empty")) is bool and "project_dir" in base
            and (base.get("last_ns") is None or type(base.get("last_ns")) is int))


class Entry:
    """Entree lue sur disque, deja validee (format, environnement, signature)."""

    def __init__(self, sig: list[Any], base: dict[str, Any], parts: dict[str, Any]) -> None:
        self.sig, self.base, self.parts = sig, base, parts

    def values(self, names: tuple[str, ...], accept: Accept | None) -> dict[str, Any]:
        """Parties demandees lisibles et acceptees ; une partie absente, abimee ou refusee n'y est pas."""
        out: dict[str, Any] = {}
        for name in names:
            try:
                value = _decode(self.parts.get(name))
            except ValueError:
                continue
            if accept is None or accept(name, value):
                out[name] = value
        return out


class DerivedCache:
    """Fichiers `<home>/index/derived/<client>/<session>.json`. Aucune methode ne leve."""

    def __init__(self, home: str, cfg: dict[str, Any]) -> None:
        self.home = home
        self.root = os.path.join(home, *DIRNAME)
        self.env = env_key(cfg)
        self.writable = True

    @property
    def enabled(self) -> bool:
        return self.env is not None

    def _path(self, client: str, skey: str) -> str:
        return os.path.join(self.root, client, skey + ".json")

    def lookup(self, client: str, skey: str) -> Entry | None:
        sig = session_sig(self.home, client, skey)
        if sig is None:
            return None
        try:
            with open(longpath(self._path(client, skey)), "rb") as fh:
                raw = json.loads(fh.read())
        except (OSError, ValueError, RecursionError):
            return None
        if (not isinstance(raw, dict) or raw.get("v") != FORMAT or raw.get("env") != self.env
                or raw.get("sig") != sig or not _base_ok(raw.get("base")) or not isinstance(raw.get("parts"), dict)):
            return None
        return Entry(sig, raw["base"], raw["parts"])

    def save(self, client: str, skey: str, sig: list[Any] | None, base: dict[str, Any], values: dict[str, Any],
             previous: Entry | None, drop: tuple[str, ...] = ()) -> None:
        """Ecrit la base et les parties `values` (plus celles de `previous` si sa signature est la meme, sauf `drop`)."""
        if not self.writable or sig is None or not plain(base):
            return
        parts = dict(previous.parts) if previous is not None and previous.sig == sig else {}
        for name in drop:
            parts.pop(name, None)
        for name, value in values.items():
            text = _encode(value)
            if text is None:
                parts.pop(name, None)
            else:
                parts[name] = text
        doc = {"v": FORMAT, "env": self.env, "sig": sig, "base": base, "parts": parts}
        path = self._path(client, skey)
        try:
            data = json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            os.makedirs(longpath(os.path.dirname(path)), exist_ok=True)
            atomic_write_bytes(path, data, fsync=False)
        except (OSError, ValueError, TypeError):
            self.writable = False     # ? lecture seule, disque plein : rien n'est plus ecrit pendant cette commande

    def prune(self, live: set[tuple[str, str]]) -> None:
        """Supprime les entrees des sessions absentes du store et les fichiers temporaires abandonnes."""
        if not self.writable:
            return
        now = time.time_ns()
        try:
            with os.scandir(longpath(self.root)) as it:
                clients = [(e.name, e.path) for e in it if e.is_dir()]
        except OSError:
            return
        for client, path in clients:
            try:
                with os.scandir(path) as it:
                    entries = [(e.name, e.path, e.stat().st_mtime_ns) for e in it if e.is_file()]
            except OSError:
                continue
            kept = 0
            for name, fpath, mtime in entries:
                gone = name.endswith(".json") and (client, name[:-5]) not in live
                stale_tmp = ".json.tmp-" in name and now - mtime > _TMP_MAX_AGE_NS
                if gone or stale_tmp:
                    try:
                        os.unlink(fpath)
                        continue
                    except OSError:
                        pass
                kept += 1
            if not kept:
                try:
                    os.rmdir(path)
                except OSError:
                    pass


# ---------------------------------------------------------------------------------------------- filtre --project
def cached_rows(home: str, summaries: dict[tuple[str, str], dict[str, Any]],
                cfg: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """Lignes de `index/session-rows.json` encore valables, la regle de `list_sessions` : meme version, meme code et
    memes reglages (`rows_key`), et signature de la session (`row_sig` : resume et fichiers) egale a celle du moment."""
    from agentwatch.core.session import read_rows
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for name, hit in read_rows(home, rows_key(cfg)).items():
        client, sep, skey = str(name).partition("/")
        summ = summaries.get((client, skey))
        if not sep or not isinstance(hit, dict) or not isinstance(hit.get("row"), dict) or not isinstance(summ, dict):
            continue
        sig = hit.get("sig")
        if sig is not None and sig == current_row_sig(home, client, skey, summ):
            out[(client, skey)] = hit["row"]
    return out


def _row_excludes(row: dict[str, Any] | None, project: str | None, since_ns: int | None, strict: bool) -> bool:
    """La ligne en cache suffit-elle a ecarter la session pour `--project`, sans la charger ?

    # * Sans motif compte (mcp) : des que le dossier ne correspond pas.
    # * Avec motifs comptes (trends, proposals : vide, puis fenetre, puis projet) : seulement si ni le premier ni le
    #   second ne peuvent s'appliquer. La ligne compte les appels (non vide des qu'il y en a un) mais ne donne ni les
    #   marqueurs ni l'heure exacte du dernier evenement de la vue : avec une fenetre, la session est chargee."""
    if not project or row is None or "project_dir" not in row:
        return False
    from agentwatch.core.session import project_matches
    if project_matches(project, row["project_dir"]):
        return False
    if not strict:
        return True
    calls = row.get("calls")
    return since_ns is None and type(calls) is int and calls > 0


def _skip_reason(base: dict[str, Any], project: str | None, since_ns: int | None, strict: bool) -> str | None:
    """Motif d'ecart d'une session d'apres sa base, dans l'ordre des commandes : vide, fenetre, projet."""
    from agentwatch.core.session import project_matches
    last = base.get("last_ns")
    if strict:
        if base["empty"]:
            return "empty"
        if since_ns is not None and (last or 0) < since_ns:
            return "out_of_window"
    elif since_ns is not None and last is not None and last < since_ns:
        return "out_of_window"       # * mcp : une session sans heure reste
    if not project_matches(project, base.get("project_dir")):
        return "project_filter"
    return None


# ---------------------------------------------------------------------------------------------- parcours
def load_signed(store: Any, cfg: dict[str, Any], client: str, skey: str) -> tuple[Any, list[Any] | None]:
    """(vue, signature des fichiers lus a garder ou None), pour les resultats gardes et les lignes de `list_sessions`.
    Compaction d'abord (comme load_session) : la signature prise ensuite est celle des fichiers que la lecture verra ;
    gardee seulement si elle n'a pas change pendant la lecture."""
    # * Lecture empechee (OSError, avertissement `ReadFailure`) : rien n'est garde. Sous Windows, `os.access` (voir
    #   `_listing`) ne voit ni verrou ni droit refuse : un segment tenu par l'antivirus pendant la lecture donnait une
    #   vue tronquee gardee pour de bon (session terminee : ses fichiers ne changent plus).
    from agentwatch.core.session import load_session
    threshold = int(cfg.get("auto_compact_threshold", 0) or 0)
    if threshold > 0:
        try:
            store.maybe_compact(client, skey, threshold)
        except OSError:
            pass    # ? la lecture reste possible sans compaction
    home = store.home_s
    before = session_sig(home, client, skey)
    view = load_session(store, client, skey, cfg)
    after = session_sig(home, client, skey)
    if read_failed(view.warnings):
        return view, None
    return view, (before if before is not None and before == after else None)


def _load(store: Any, cfg: dict[str, Any], client: str, skey: str, dc: DerivedCache | None) -> tuple[Any, list[Any] | None]:
    """(vue, signature a garder ou None) ; sans resultats gardes (`dc` None), simple chargement."""
    if dc is None:
        from agentwatch.core.session import load_session
        return load_session(store, client, skey, cfg), None
    return load_signed(store, cfg, client, skey)


def collect(store: Any, cfg: dict[str, Any], parts: tuple[str, ...], build: Build, *, client: str | None = None,
            project: str | None = None, since_ns: int | None = None, only: tuple[str, str] | None = None,
            strict: bool = True, skipped: dict[str, int] | None = None, accept: Accept | None = None,
            keep: Accept | None = None,
            cache: bool = True) -> Iterator[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """(client, cle, base, {partie: valeur}) de chaque session retenue, dans l'ordre de `store.iter_sessions()`.

    `build(vue, parties manquantes, client, cle)` calcule les parties qui manquent ; `accept(partie, valeur)` peut
    refuser une partie relue (elle est alors recalculee) ; `keep(partie, valeur)` peut refuser de garder une partie
    tout juste calculee (echec interne, peut-etre passager : rendue cette fois, recalculee a l'appel suivant).
    `strict` (trends, proposals) : une session vide est ecartee
    et la fenetre exige un dernier evenement connu apres `since_ns` ; sinon (mcp) rien n'est ecarte pour vide et une
    session sans heure reste. `skipped` compte les ecarts par motif (client_filter, empty, out_of_window,
    project_filter). `cache=False` : aucune lecture ni ecriture de resultats gardes (le filtre `--project` par les
    lignes de `session-rows.json` reste)."""
    from agentwatch.collector import session_index as SI
    home = store.home_s
    summaries: dict[tuple[str, str], dict[str, Any]] = {}
    if since_ns is not None:
        if strict:
            summaries = SI.store_summaries(home)
        else:
            try:
                summaries = SI.store_summaries(home)
            except Exception:  # noqa: BLE001 - index illisible : chaque session est chargee et jugee sur sa vue
                summaries = {}
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    if project:
        try:
            rows = cached_rows(home, summaries or SI.store_summaries(home), cfg)
        except Exception:  # noqa: BLE001 - simple acceleration : sans lignes, chaque session est chargee
            rows = {}
    dc = DerivedCache(home, cfg) if cache else None
    if dc is not None and not dc.enabled:
        dc = None

    def count(reason: str) -> None:
        if skipped is not None:
            skipped[reason] = skipped.get(reason, 0) + 1

    sessions = [(c, k) for c, k, _ in store.iter_sessions()]
    for c, skey in sessions:
        if client and c != client:
            count("client_filter")
            continue
        if only and (c, skey) != only:
            continue
        if SI.outside_window(summaries, c, skey, since_ns):
            count("out_of_window")
            continue
        entry = dc.lookup(c, skey) if dc is not None else None
        values: dict[str, Any] = {}
        if entry is not None:
            reason = _skip_reason(entry.base, project, since_ns, strict)
            if reason is not None:
                count(reason)
                continue
            values = entry.values(parts, accept)
            if len(values) == len(parts):
                yield c, skey, entry.base, values
                continue
        elif _row_excludes(rows.get((c, skey)), project, since_ns, strict):
            count("project_filter")
            continue
        view, sig = _load(store, cfg, c, skey, dc)
        if entry is None or sig != entry.sig:
            values = {}     # * session changee depuis la lecture de l'entree : tout est recalcule sur la meme vue
        base = base_of(view)
        reason = _skip_reason(base, project, since_ns, strict)
        if reason is not None:
            if dc is not None:
                dc.save(c, skey, sig, base, {}, entry)
            del view
            count(reason)
            continue
        missing = tuple(p for p in parts if p not in values)
        values.update(build(view, missing, c, skey))
        del view
        if dc is not None:
            refused = tuple(p for p in missing if keep is not None and not keep(p, values[p]))
            dc.save(c, skey, sig, base, {p: values[p] for p in missing if p not in refused}, entry, refused)
        yield c, skey, base, values
    if dc is not None:
        dc.prune(set(sessions))
