"""Sante de la collecte : par client, les evenements arrivent-ils encore, et sinon pourquoi.

# * Le hook ne fait jamais echouer le client (voulu) ; le revers est qu'une collecte cassee
#   ne se voit pas : Python desinstalle, depot deplace, entrees retirees a la main, hook
#   Codex jamais approuve, collecteur arrete. On cherche des preuves indirectes, sans lire aucun contenu :
#   - l'interpreteur fige dans les hooks n'existe plus ;
#   - le point d'entree fige ne correspond plus a celui qui s'execute (depot deplace) ;
#   - les entrees AgentWatch ont disparu du fichier du client, ou disableAllHooks est actif ;
#   - le client a ete actif (journaux natifs) apres le dernier evenement recu : silence anormal.
# * Dernier evenement = heure d'EVENEMENT (session_index : nom du fichier du spool, index des segments), par origine
#   (hooks, transcripts, rollouts), jamais la date des fichiers du store : une copie du store (cp -r) ou un reimport
#   ne fait pas croire qu'un evenement est arrive.
# * Hooks Claude installes pour un seul projet (portee project/local) sans lecture des transcripts : l'activite dans
#   les autres projets n'est pas collectee. C'est une collecte partielle, pas une panne : etats distincts.
# ! Des journaux natifs, seules les dates de modification (et l'heure de la derniere ligne d'un rollout) sont lues,
#   jamais leur contenu.
"""

from __future__ import annotations

import calendar
import glob
import json
import os
import time
from pathlib import Path
from typing import Any, Iterable

from agentwatch import CLIENT_CLAUDE_CODE, CLIENT_CODEX, SUPPORTED_CLIENTS
from agentwatch.collector.store import (ORIGIN_HOOKS, ORIGIN_ROLLOUTS, ORIGIN_TRANSCRIPTS, REAL_TIME_ORIGINS, EventStore,
                                        longpath)

INSTALL_DIRNAME = "install"
LEVEL_WARN = "warn"
STATE_OK, STATE_STALE, STATE_PARTIAL, STATE_OFF = "ok", "stale", "partial", "off"
# * Codes de ligne qui deviennent un avertissement de `check_collection` (doctor, report).
CODE_NEVER_RECEIVED = "never_received"
CODE_SILENT = "silent_since_activity"
CODE_OUTSIDE_SCOPE = "outside_hook_scope"
_WARN_CODES = (CODE_NEVER_RECEIVED, CODE_SILENT, CODE_OUTSIDE_SCOPE)


def install_meta_path(home: Path, client: str) -> Path:
    return home / INSTALL_DIRNAME / f"{client}.json"


def read_install_meta(home: Path, client: str) -> dict[str, Any] | None:
    p = install_meta_path(home, client)
    if not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def _section(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    v = cfg.get(name)
    return v if isinstance(v, dict) else {}


def codex_sessions_dir(cfg: dict[str, Any]) -> Path:
    custom = _section(cfg, "health").get("codex_sessions_dir")
    return Path(os.path.expanduser(str(custom))) if custom else Path.home() / ".codex" / "sessions"


# --------------------------------------------------------------------------- activite des clients (journaux natifs)
def claude_activity(cfg: dict[str, Any]) -> dict[str, float]:
    """{dossier de projet des transcripts : date du transcript principal le plus recent}. Dates de la liste du dossier
    (sans ouvrir de fichier : rapide, et sans limite de 260 caracteres sous Windows)."""
    from agentwatch.collector.transcripts import claude_projects_dir
    out: dict[str, float] = {}
    try:
        with os.scandir(longpath(str(claude_projects_dir(cfg)))) as it:
            projects = [e for e in it if e.is_dir()]
    except OSError:
        return out
    for project in projects:
        try:
            with os.scandir(project.path) as it:
                newest = max((e.stat().st_mtime for e in it if e.name.endswith(".jsonl") and e.is_file()), default=None)
        except OSError:
            continue
        if newest is not None:
            out[project.name] = newest
    return out


def _newest_rollout_activity(paths: Iterable[str], state: dict[str, Any] | None = None) -> float | None:
    """Activite la plus recente des rollouts : date de modification, ou heure de la derniere ligne ecrite. Sous Windows,
    la date d'un rollout que Codex garde ouvert reste celle de sa creation (constate le 2026-09-19). Un rollout deja
    importe et inchange depuis (`state`, etat de l'import) donne sa derniere ligne lue sans rien relire : un `.jsonl.zst`
    devrait sinon etre decompresse en entier.
    # ! Rollout inchange depuis sa lecture (meme signature) : sa derniere ligne seule, lue jusqu'au bout. Sa date de
    #   modification ne dit rien de Codex : un dossier copie ou restaure garde la date de la copie (constate le
    #   2026-12-11 : 251 rollouts copies puis lus jusqu'au bout, annonces « collecte probablement cassee »). Un rollout
    #   que Codex ecrit encore change de taille, donc de signature : il passe par la branche suivante."""
    from agentwatch.collector import rollout_io as RIO
    tracked = (state or {}).get("files") or {}
    best: float | None = None
    unread: list[tuple[float, float, str]] = []
    for p in paths:
        try:
            sig = RIO.signature(p)
        except OSError:
            continue
        m = sig[1] / 1e9
        st = tracked.get(RIO.state_key(p)) or {}
        if st.get("sig") and list(st["sig"]) == sig:
            ns = st.get("last_ns")
            a = ns / 1e9 if ns else m
            best = a if best is None else max(best, a)
            continue
        if RIO.is_compressed(p):
            born = RIO.compressed_at_ns(p)
            unread.append((born / 1e9 if born is not None else float("inf"), m, p))
            continue
        ns = RIO.last_line_ns(p)
        a = max(m, ns / 1e9) if ns else m
        best = a if best is None else max(best, a)
    # * `.jsonl.zst` jamais lu : sa derniere ligne precede sa compression (date de creation du fichier). Du plus
    #   recemment compresse au plus ancien, seuls ceux qui peuvent encore depasser le meilleur sont decompresses.
    for born, m, p in sorted(unread, reverse=True):
        if best is not None and born <= best:
            break
        ns = RIO.last_line_ns(p)
        a = max(m, ns / 1e9) if ns else m
        best = a if best is None else max(best, a)
    return best


def client_activity_mtime(client: str, cfg: dict[str, Any], rollout_state: dict[str, Any] | None = None) -> float | None:
    """Derniere activite des journaux natifs du client (transcripts Claude Code, rollouts Codex `.jsonl` ou `.jsonl.zst`).
    `rollout_state` : etat de l'import des rollouts, pour ne pas relire un rollout deja lu et inchange."""
    if client == CLIENT_CLAUDE_CODE:
        return max(claude_activity(cfg).values(), default=None)
    root = codex_sessions_dir(cfg)
    # * Rollouts ranges par <annee>/<mois>/<jour> de CREATION du fil. Un fil repris continue d'ecrire
    #   dans son rollout d'origine (constate le 2026-09-19 : fil du 15 repris le 19) : les trois derniers
    #   dossiers ne suffisent pas, on regarde tous les rollouts des `health.codex_days` (30) derniers jours.
    span = int(_section(cfg, "health").get("codex_days", 30))
    cutoff = time.strftime("%Y%m%d", time.localtime(time.time() - span * 86400))
    days = [d for d in glob.glob(os.path.join(str(root), "*", "*", "*")) if _day_key(d) >= cutoff]
    from agentwatch.collector import rollout_io as RIO
    paths = {RIO.state_key(f): f for d in days for f in RIO.rollouts_in(d, "*")}
    # * Un fil plus ancien que la fenetre mais deja importe peut etre repris (constate le 2026-12-07 : fils du 7 octobre
    #   et du 2 novembre repris le 26 novembre) : les rollouts suivis par l'import comptent aussi, une date chacun.
    for key in (rollout_state or {}).get("files") or {}:
        if key not in paths:
            found = RIO.existing(key)
            if found:
                paths[key] = found
    return _newest_rollout_activity(paths.values(), rollout_state)


def _day_key(day_dir: str) -> str:
    """'AAAAMMJJ' d'un dossier <annee>/<mois>/<jour> ; '99999999' si le nom ne suit pas ce format (garde)."""
    parts = os.path.normpath(day_dir).split(os.sep)[-3:]
    key = "".join(parts)
    return key if len(key) == 8 and key.isdigit() else "99999999"


def _rollout_state(home: Path) -> dict[str, Any]:
    from agentwatch.collector.rollouts import load_state
    return load_state(str(home))


# --------------------------------------------------------------------------- evenements recus (heure d'evenement)
def client_event_times(store: EventStore, write: bool = True) -> dict[str, dict[str, Any]]:
    """Par client : {"origins": {origine: heure ns du dernier evenement}, "sessions": n}. Heures d'evenement lues dans
    les noms du spool et l'index des segments (session_index), jamais les dates des fichiers du store. `write` False
    (doctor) : le cache des resumes n'est ni cree ni mis a jour."""
    from agentwatch.collector import session_index as SI
    out: dict[str, dict[str, Any]] = {}
    for (client, _), summary in SI.store_summaries(store.home_s, write=write).items():
        c = out.setdefault(client, {"origins": {}, "sessions": 0})
        c["sessions"] += 1
        for origin, ns in summary["origins"].items():
            if ns and ns > (c["origins"].get(origin) or 0):
                c["origins"][origin] = ns
    return out


def _parse_iso(s: Any) -> float | None:
    if not isinstance(s, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def _fmt(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _iso(ns: int | None) -> str | None:
    from agentwatch.core.schema import iso_ns
    return iso_ns(ns) if ns else None


def _iso_s(ts: float | None) -> str | None:
    from agentwatch.core.schema import now_iso
    return now_iso(ts) if ts else None


# --------------------------------------------------------------------------- etat par client (contrat K1)
def claude_hook_roots(meta: dict[str, Any] | None) -> list[str] | None:
    """Dossiers de transcripts des projets couverts par les hooks Claude : None = tous (portee utilisateur, ou portee
    inconnue dans une installation ancienne), [dossier] pour une portee project/local."""
    from agentwatch.collector.transcripts import project_slug
    scope, cfg_path = (meta or {}).get("scope"), (meta or {}).get("config_path")
    if scope in ("project", "local") and isinstance(cfg_path, str) and cfg_path:
        return [project_slug(os.path.dirname(os.path.dirname(cfg_path)))]   # * <projet>/.claude/settings*.json
    return None


def _silence_code(activity: float | None, last_ns: int | None, since: float | None, silence: float) -> str | None:
    """never_received | silent_since_activity si le client a ete actif sans qu'un evenement suive ; `since` : activite
    attendue seulement apres cette date (installation des hooks, quand ils sont la seule source)."""
    if activity is None or (since is not None and activity <= since + silence):
        return None
    if last_ns is None:
        return CODE_NEVER_RECEIVED
    return CODE_SILENT if activity - last_ns / 1e9 > silence else None


def _source(origins: dict[str, int], expected: str) -> str:
    present = [o for o in REAL_TIME_ORIGINS if o in origins]
    return "mixed" if len(present) > 1 else present[0] if present else expected


def _row(client: str, state: str, code: str, origins: dict[str, int], expected: str, activity: float | None,
         detail: str, fix: str) -> dict[str, Any]:
    last_ns = max(origins.values(), default=None)
    return {"client": client, "state": state, "code": code, "last_event_ns": last_ns, "last_event_iso": _iso(last_ns),
            "source": _source(origins, expected), "detail_fr": detail, "fix_fr": fix,
            "activity_iso": _iso_s(activity),
            "origins": {o: _iso(ns) for o, ns in sorted(origins.items())}}


def _seen(origins: dict[str, int], activity: float | None) -> str:
    last_ns = max(origins.values(), default=None)
    parts = [f"dernier evenement le {_fmt(last_ns / 1e9)}" if last_ns else "aucun evenement recu"]
    if activity:
        parts.append(f"derniere activite du client le {_fmt(activity)}")
    return " ; ".join(parts)


def _silent_detail(code: str, activity: float, origins: dict[str, int], where: str) -> str:
    if code == CODE_NEVER_RECEIVED:
        return f"activite dans {where} le {_fmt(activity)} mais aucun evenement dans le store"
    last = max(origins.values()) / 1e9
    return (f"activite dans {where} le {_fmt(activity)} mais dernier evenement le {_fmt(last)} "
            f"({_gap(activity - last)} sans evenement) : collecte probablement cassee")


def _gap(seconds: float) -> str:
    """Duree lisible d'un silence : minutes jusqu'a 2 h, heures jusqu'a 2 jours, jours au-dela (« 15 j », pas
    « 21882 min »)."""
    minutes = int(seconds / 60)
    if minutes < 120:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes // 60} h"
    return f"{minutes // 1440} j"


def _fix_start() -> str:
    from agentwatch.config import command
    return f"lancer `{command('start')}` (collecteur continu)"


def _fix_scope() -> str:
    from agentwatch.config import command
    return (f"lancer `{command('start')}` pour lire les transcripts de tous les projets, ou installer les hooks pour "
            f"tous les projets : `{command('configure --client claude-code --scope user --apply')}`")


# * Qui lit vraiment les journaux natifs, et pas seulement ce que la configuration prevoit : le collecteur en marche
#   (avec SES sources), sinon la lecture avant les rapports (`auto_import` : impossible tant qu'un collecteur tient le
#   verrou), sinon le collecteur deja lance une fois dans ce dossier (arrete pour l'instant) avec cette source.
def readers(home: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    from agentwatch.collector import daemon as D
    try:
        cst = D.collector_status(home)
    except OSError:
        cst = {}
    held = cst.get("state") in ("running", "follow", "stalled", "starting")
    return {"held": held, "running_sources": list(cst.get("sources") or []) if held else [],
            "ever": cst.get("state") not in (None, "never"), "sources": list(D.settings(cfg)["sources"])}


def _reading(r: dict[str, Any], source: str, auto: bool, seen: bool) -> bool:
    if r["held"]:
        return source in r["running_sources"]
    if auto:
        return True
    return source in r["sources"] and (r["ever"] or seen)


def _fix_enable(source: str, section: str, r: dict[str, Any]) -> str:
    """Correction d'un client que personne ne lit. Une valeur de config.json n'est relue qu'au demarrage : arreter
    puis relancer, pas seulement relancer (qui ouvrirait la console deja en marche)."""
    from agentwatch.config import command
    restart = f"`{command('stop')}` puis `{command('start')}`"
    if source not in r["sources"]:
        return f"ajouter \"{source}\" a `collector.sources` dans config.json, puis {restart}"
    if r["held"]:
        return f"le collecteur en marche a ete lance sans la source {source} : {restart}"
    return f"{_fix_start()}, ou activer `{section}.auto_import` dans config.json"


def _fix_reader(r: dict[str, Any]) -> str:
    from agentwatch.config import command
    if r["held"]:
        return f"le collecteur tourne : attendre la fin de son rattrapage, sinon voir son journal (`{command('doctor')}`)"
    return f"verifier que le collecteur tourne : {_fix_start()}"


def _claude_row(home: Path, cfg: dict[str, Any], origins: dict[str, int], silence: float,
                rd: dict[str, Any] | None = None) -> dict[str, Any]:
    from agentwatch.collector.transcripts import claude_projects_dir
    client, where = CLIENT_CLAUDE_CODE, str(claude_projects_dir(cfg))
    meta = read_install_meta(home, client)
    activity = claude_activity(cfg)
    newest = max(activity.values(), default=None)
    rd = rd if rd is not None else readers(home, cfg)
    read_once = ORIGIN_TRANSCRIPTS in origins
    transcripts = _reading(rd, "claude", bool(_section(cfg, "transcripts").get("auto_import", True)), read_once)
    expected = ORIGIN_TRANSCRIPTS if transcripts or not meta else ORIGIN_HOOKS
    if not meta and not transcripts:
        return _row(client, STATE_OFF, "not_collected", origins, expected, newest,
                    "ni hooks ni lecture des transcripts : rien n'est collecte pour Claude Code ; " + _seen(origins, newest),
                    _fix_enable("claude", "transcripts", rd))
    # * Hooks installes, transcripts pas encore lus : l'activite anterieure a l'installation n'est pas un silence.
    since = None if transcripts and (read_once or not meta) else _parse_iso((meta or {}).get("configured_at"))
    roots = None if transcripts else claude_hook_roots(meta)
    if roots:
        in_scope = max((activity[r] for r in roots if r in activity), default=None)
        code = _silence_code(in_scope, origins.get(ORIGIN_HOOKS), since, silence)
        if code:
            return _row(client, STATE_STALE, code, origins, expected, in_scope, _silent_detail(code, in_scope, origins, roots[0]),
                        "verifier les hooks : `agentwatch doctor`")
        outside = max((m for r, m in activity.items() if r not in roots and (since is None or m > since)), default=None)
        if outside is not None:
            return _row(client, STATE_PARTIAL, CODE_OUTSIDE_SCOPE, origins, expected, newest,
                        f"hooks installes seulement pour {roots[0]} et transcripts non lus : activite dans d'autres projets "
                        f"(derniere le {_fmt(outside)}) non collectee ; ce n'est pas une panne", _fix_scope())
        return _row(client, STATE_OK, "ok", origins, expected, newest, _seen(origins, newest), "")
    code = _silence_code(newest, max(origins.values(), default=None), since, silence)
    if code:
        fix = (_fix_reader(rd) if transcripts
               else f"verifier les hooks : `agentwatch doctor` ; ou {_fix_start()} pour lire les transcripts sans hooks")
        return _row(client, STATE_STALE, code, origins, expected, newest, _silent_detail(code, newest, origins, where), fix)
    if newest is None and not origins:
        return _row(client, STATE_OK, "no_activity", origins, expected, None,
                    f"aucun transcript Claude Code dans {where} : rien a collecter pour l'instant", "")
    return _row(client, STATE_OK, "ok", origins, expected, newest, _seen(origins, newest), "")


def _codex_row(home: Path, cfg: dict[str, Any], origins: dict[str, int], silence: float,
               rd: dict[str, Any] | None = None) -> dict[str, Any]:
    client, where = CLIENT_CODEX, str(codex_sessions_dir(cfg))
    meta = read_install_meta(home, client)
    rd = rd if rd is not None else readers(home, cfg)
    read_once = ORIGIN_ROLLOUTS in origins
    # * Comme Claude : le collecteur lit les rollouts s'il a la source codex, quel que soit `rollouts.auto_import`.
    rollouts = _reading(rd, "codex", bool(_section(cfg, "rollouts").get("auto_import", True)), read_once)
    expected = ORIGIN_ROLLOUTS if rollouts else ORIGIN_HOOKS
    if not meta and not rollouts:
        return _row(client, STATE_OFF, "not_collected", origins, expected, None,
                    "ni hooks ni lecture des rollouts : rien n'est collecte pour Codex",
                    _fix_enable("codex", "rollouts", rd))
    activity = client_activity_mtime(client, cfg, _rollout_state(home))
    since = None if rollouts and (read_once or not meta) else _parse_iso((meta or {}).get("configured_at"))
    code = _silence_code(activity, max(origins.values(), default=None), since, silence)
    if code:
        hooks_hint = " ; hooks : Codex ne les execute qu'apres approbation via /hooks" if meta and ORIGIN_HOOKS not in origins else ""
        fix = (_fix_reader(rd) if rollouts else "voir `agentwatch doctor`") + hooks_hint
        return _row(client, STATE_STALE, code, origins, expected, activity, _silent_detail(code, activity, origins, where), fix)
    if activity is None and not origins:
        return _row(client, STATE_OK, "no_activity", origins, expected, None,
                    f"aucun rollout Codex dans {where} : rien a collecter pour l'instant", "")
    return _row(client, STATE_OK, "ok", origins, expected, activity, _seen(origins, activity), "")


def collection_status(home: Path | str, cfg: dict[str, Any], store: EventStore | None = None,
                      write: bool = True) -> list[dict[str, Any]]:
    """Une ligne par client : {client, state: ok|stale|partial|off, last_event_ns, last_event_iso,
    source: hooks|transcripts|rollouts|mixed, detail_fr, fix_fr} (+ code, activity_iso, origins). Fonde sur l'heure
    des evenements recus, comparee a l'activite des journaux natifs du client (`health.silence_minutes` de tolerance).
    Ne leve pas sur un store ou des journaux absents. `write` False (doctor) : aucun cache ecrit."""
    home = Path(home)
    store = store or EventStore(home, cfg)
    silence = float(_section(cfg, "health").get("silence_minutes", 30)) * 60
    times = client_event_times(store, write)
    rd = readers(home, cfg)
    rows = []
    for client in SUPPORTED_CLIENTS:
        origins = {o: ns for o, ns in (times.get(client) or {}).get("origins", {}).items() if o in REAL_TIME_ORIGINS}
        build = _claude_row if client == CLIENT_CLAUDE_CODE else _codex_row
        rows.append(build(home, cfg, origins, silence, rd))
    return rows


# --------------------------------------------------------------------------- avertissements (doctor, report)
def _w(client: str, code: str, message: str) -> dict[str, Any]:
    return {"client": client, "code": code, "level": LEVEL_WARN, "message": message}


def _foreign_path(p: Any) -> bool:
    """Chemin ecrit par un autre systeme : lettre de lecteur ou partage Windows lu sous POSIX, chemin POSIX lu sous
    Windows."""
    if not isinstance(p, str) or not p:
        return False
    if os.name == "nt":
        return p.startswith("/") and not p.startswith("//")
    return p.startswith("\\\\") or (len(p) > 2 and p[0].isalpha() and p[0].isascii() and p[1] == ":" and p[2] in "\\/")


def _dir_key(p: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(p)))


def installed_elsewhere(home: Path | str, meta: dict[str, Any]) -> str | None:
    """Hooks installes sur une autre machine (store copie) : chemins d'un autre systeme, ou autre dossier de donnees
    que `home`. Rien n'y est verifiable ici (interpreteur, point d'entree, fichier de reglages du client) : rend une
    ligne d'information, sans correction a lancer. None : installation de cette machine pour ce dossier.
    # * Seuls les chemins qu'ecrit `configure` lui-meme (dossier de donnees, point d'entree, reglages du client) disent le
    #   systeme : l'interpreteur peut venir de --python."""
    installed_home = meta.get("home") if isinstance(meta.get("home"), str) and meta.get("home") else None
    if any(_foreign_path(meta.get(k)) for k in ("home", "hook_entry", "config_path")):
        where = installed_home or meta.get("config_path")
        return "hooks installes sur une autre machine" + (f" ({where})" if where else "") + " : non verifiables ici"
    if installed_home and _dir_key(installed_home) != _dir_key(str(home)):
        return (f"hooks installes pour un autre dossier de donnees ({installed_home}), sur une autre machine sans "
                f"doute : non verifiables ici")
    return None


def _install_warnings(client: str, meta: dict[str, Any]) -> list[dict[str, Any]]:
    """Configuration des hooks d'un client installe depuis ce dossier de donnees."""
    from agentwatch.installer import claude_code as IC
    from agentwatch.installer import codex as IX
    from agentwatch.installer import common as C
    out: list[dict[str, Any]] = []
    py = meta.get("python")
    if isinstance(py, str) and py and not os.path.isfile(py):
        out.append(_w(client, "interpreter_missing",
                      f"l'interpreteur fige dans les hooks n'existe plus ({py}) : plus aucun evenement ne peut arriver ; "
                      f"relancer `agentwatch configure --client {client} --apply`"))
    entry = meta.get("hook_entry")
    current = str(C.hook_entry_path())
    if isinstance(entry, str) and entry and os.path.normcase(os.path.abspath(entry)) != os.path.normcase(os.path.abspath(current)):
        out.append(_w(client, "entry_moved",
                      f"les hooks pointent vers {entry} mais AgentWatch s'execute depuis {current} (depot deplace ?) ; "
                      f"relancer `agentwatch configure --client {client} --apply`"))
    cfg_path = meta.get("config_path")
    if isinstance(cfg_path, str) and cfg_path:
        try:
            obj, _ = C.read_json_file(Path(cfg_path))
            version = meta.get("client_version") if isinstance(meta.get("client_version"), str) else None
            st = IC.status(obj, client_version=version) if client == CLIENT_CLAUDE_CODE else IX.status(obj)
            if not st["installed_events"]:
                out.append(_w(client, "hooks_missing", f"aucune entree AgentWatch dans {cfg_path} (retiree a la main ?)"))
            elif st.get("outdated"):
                out.append(_w(client, "hooks_outdated",
                              f"hooks installes par une version precedente dans {cfg_path} : relancer "
                              f"`agentwatch configure --client {client} --apply` pour ajouter {st['missing_events']} "
                              f"(attentes de permission, notifications) et lancer les hooks d'outils en arriere-plan"))
            elif not st["complete"]:
                out.append(_w(client, "hooks_partial", f"hooks incomplets dans {cfg_path} : manquent {st['missing_events']}"))
            if st.get("disable_all_hooks"):
                out.append(_w(client, "hooks_disabled", f"disableAllHooks=true dans {cfg_path} : aucun hook ne s'execute"))
        except (OSError, ValueError) as exc:
            out.append(_w(client, "config_unreadable", f"{cfg_path} illisible ({exc})"))
    return out


def check_collection(home: Path | str, cfg: dict[str, Any], store: EventStore | None = None,
                     write: bool = True) -> list[dict[str, Any]]:
    """Avertissements sur la collecte (doctor, report). Liste vide = rien a signaler. Hooks : configuration figee a
    l'installation. Silence : etats stale/partial de `collection_status`, pour un client dont les hooks ont ete
    installes ici ou dont des evenements ont deja ete recus (sinon rien a surveiller)."""
    if not _section(cfg, "health").get("enabled", True):
        return []
    home = Path(home)
    rows = {r["client"]: r for r in collection_status(home, cfg, store, write)}
    out: list[dict[str, Any]] = []
    for client in SUPPORTED_CLIENTS:
        meta = read_install_meta(home, client)
        # * Store copie d'une autre machine : sa configuration des hooks n'est pas verifiable ici, et `configure`
        #   installerait des hooks sur CETTE machine pour un store qu'elle ne collecte pas. doctor le dit, sans alarme.
        if meta and not installed_elsewhere(home, meta):
            out.extend(_install_warnings(client, meta))
        row = rows.get(client) or {}
        if row.get("code") in _WARN_CODES and (meta or row.get("origins")):
            out.append(_w(client, row["code"], f"{row['detail_fr']} ; {row['fix_fr']}"))
    return out


def format_lines(items: list[dict[str, Any]]) -> list[str]:
    return [f"! collecte {it['client']} : {it['message']}" for it in items]
