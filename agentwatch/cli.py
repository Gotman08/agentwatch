"""Interface de commande AgentWatch.

`agentwatch` seul (ou `agentwatch start`) lance le collecteur continu et la console ; `agentwatch stop` les arrete. Autres commandes : collect,
doctor, sessions, report, trends, mcp, proposals, compare, inspect, claude-context, import-transcripts,
import-rollouts, reimport, prune, configure, uninstall, feedback, compact, self-test, bench, replay, ingest, import-usage,
agenttrail. Les messages utilisateur sont en francais.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from agentwatch import CLIENT_CLAUDE_CODE, CLIENT_CODEX, SUPPORTED_CLIENTS, __version__
from agentwatch.collector.health import install_meta_path as _install_meta_path
from agentwatch.collector.health import read_install_meta as _read_install_meta
from agentwatch.config import command, home_dir, load_config, set_hint_home, write_default_config

# * `agentwatch stop` : une console occupee peut tarder a repondre (recherche tant qu'elle tient son dossier), puis
#   finit ses analyses en cours (12 s au plus) avant de rendre son dossier.
STOP_FIND_S = 10.0
STOP_CONSOLE_S = 30.0


# ---------------------------------------------------------------------------- utilitaires
def _out(msg: str = "") -> None:
    if sys.stdout is not None:        # * `pythonw` (suivi lance a l'ouverture de session) : pas de sortie standard
        print(msg)


def _err(msg: str) -> None:
    if sys.stderr is not None:
        print(msg, file=sys.stderr)


def _under_appdata(path: Path) -> bool:
    """Vrai si `path` est sous %APPDATA% ou %LOCALAPPDATA% (zones redirigees pour les applications MSIX)."""
    try:
        target = os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError):
        return False
    for var in ("APPDATA", "LOCALAPPDATA"):
        root = os.environ.get(var)
        if root:
            root = os.path.normcase(os.path.abspath(root))
            if target == root or target.startswith(root + os.sep):
                return True
    return False


def _health(home: Path, cfg: dict[str, Any], store: Any = None, write: bool = True) -> list[dict[str, Any]]:
    """Avertissements de collecte (panne silencieuse) ; jamais d'exception. `write` False : aucun cache ecrit."""
    from agentwatch.collector.health import check_collection
    try:
        return check_collection(home, cfg, store, write=write)
    except Exception as exc:  # noqa: BLE001 - un diagnostic ne doit pas empecher un rapport
        return [{"client": "?", "code": "health_failed", "level": "warn", "message": f"verification de la collecte impossible ({exc})"}]


def _print_health(items: list[dict[str, Any]]) -> None:
    from agentwatch.collector.health import format_lines
    for line in format_lines(items):
        _err(line)


def _transcripts_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    t = cfg.get("transcripts")
    return t if isinstance(t, dict) else {}


def _window_days(section: dict[str, Any]) -> float | None:
    """Fenetre de premiere lecture (jours) d'une section rollouts / transcripts ; None : tout l'historique."""
    try:
        return float(section.get("days", 7) or 0) or None
    except (TypeError, ValueError):
        return 7.0


def _import_transcripts(store: Any, cfg: dict[str, Any], client: str, skey: str) -> dict[str, Any]:
    from agentwatch.collector.transcripts import import_session
    from agentwatch.core.session import load_session
    view = load_session(store, client, skey, cfg)
    events, _ = store.read_session_events(client, skey)
    existing = {e.get("event_id") for e in events if isinstance(e, dict) and e.get("event_id")}
    return import_session(store, cfg, client, skey, view, existing)


def _rollouts_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    r = cfg.get("rollouts")
    return r if isinstance(r, dict) else {}


def _rollout_paths(cfg: dict[str, Any], days: float | None, thread: str | None,
                   state: dict[str, Any] | None = None) -> list[str]:
    """Rollouts de la fenetre ; avec `thread`, ce fil et ses sous-agents (lus dans leur session_meta).
    `state` (etat de l'import) : un fichier deja lu qui a grandi reste dans la fenetre malgre une date figee."""
    from agentwatch.collector import rollouts as R
    paths = R.list_rollouts(cfg, days, state=state)
    if not thread:
        return paths
    keep = []
    for p in paths:
        if (R._thread_id_from_path(p) or "").startswith(thread):
            keep.append(p)
            continue
        meta = R.read_thread_meta(p) or {}
        if str(meta.get("root_id") or "").startswith(thread) or str(meta.get("parent_id") or "").startswith(thread):
            keep.append(p)
    return keep


def _import_rollouts(home: Path, cfg: dict[str, Any], store: Any, days: float | None = None, thread: str | None = None,
                     sink: Any = None) -> dict[str, Any]:
    """Import incremental des rollouts Codex `.jsonl` et `.jsonl.zst` (lecture seule, priorite d'arriere-plan). Sans
    `thread` : fichiers nouveaux ou modifies seulement, la fenetre `days` (defaut rollouts.days, 0 : tout) ne bornant
    que la premiere lecture d'un fichier. Jamais d'exception."""
    from agentwatch.collector import rollouts as R
    rcfg = _rollouts_cfg(cfg)
    if days is None:
        days = _window_days(rcfg)
    empty = {"files": 0, "lines": 0, "events": 0, "bytes": 0, "sessions": {}, "errors": [], "skipped_zstd": 0}
    try:
        with R.background_priority(bool(rcfg.get("background_priority", True))):
            if not thread:
                return R.import_changed_rollouts(store, cfg, days or None, sink=sink)
            todo = R.pending_rollouts(str(home), _rollout_paths(cfg, days, thread, R.load_state(str(home))))
            return R.import_rollouts(store, cfg, todo, sink=sink) if todo else empty
    except Exception as exc:  # noqa: BLE001 - un import rate ne doit pas empecher un rapport
        return {**empty, "errors": [f"{type(exc).__name__}: {exc}"]}


def _rollout_state_lines(cfg: dict[str, Any], rstate: dict[str, Any]) -> list[str]:
    """Trois etats distincts des rollouts : importe (lu et traduit), en attente (pas encore lu, ou element a rapprocher),
    lu mais non interprete (ligne comptee, aucun evenement). Plus les doublons reconnus, qui ne sont pas des pertes."""
    from agentwatch.collector import rollouts as R
    tracked = rstate.get("files") or {}
    lines: list[str] = []
    read_lines = sum(int((st or {}).get("line_no") or 0) for st in tracked.values())
    counted = [st for st in tracked.values() if isinstance((st or {}).get("uninterpreted"), dict)]
    lines.append(f"importees : {len(tracked)} rollout(s) suivi(s), lus jusqu'a leur derniere ligne complete"
                 + (f" ({read_lines} ligne(s) numerotee(s) pour la source des evenements)" if read_lines else ""))
    try:
        pending = R.pending_with_sizes(rstate, R.list_rollouts(cfg, _window_days(_rollouts_cfg(cfg)) or 7, state=rstate))
    except OSError:
        pending = []
    lag_s = 0.0
    waiting_bytes = 0
    compressed = 0
    for p, size in pending:
        st = tracked.get(R.state_key(p)) or {}
        if R.RIO.is_compressed(p):
            # * Taille sur disque compressee, decalage en octets decompresses : leur difference ne veut rien dire, et
            #   dater la derniere ligne demanderait de decompresser tout le fichier. Compte a part, sans retard.
            compressed += 1
            continue
        waiting_bytes += max(0, size - int(st.get("offset", 0) or 0))
        last_written = R.last_line_ns(p)
        if last_written and st.get("last_ns"):
            lag_s = max(lag_s, (last_written - int(st["last_ns"])) / 1e9)
        elif last_written:
            lag_s = max(lag_s, time.time() - last_written / 1e9)
    plain = len(pending) - compressed
    lines.append(f"en attente de lecture : {len(pending)} rollout(s)"
                 + (f" dont {compressed} compresse(s) .zst (taille non comparable)" if compressed else "")
                 + (f", {waiting_bytes} octet(s) pas encore lus" if plain or not pending else "")
                 + (f", retard {lag_s:.0f} s (heure de la derniere ligne ecrite par Codex moins celle de la derniere ligne lue)"
                    if plain else "") + " ; reprise a l'octet pres apres une interruption")
    items = sum(len((st or {}).get("pending_items") or []) for st in tracked.values())
    if items:
        lines.append(f"en attente de rapprochement : {items} element(s) de message (importes s'ils n'ont pas de ligne "
                     "de meme texte dans les 10 lignes suivantes, ou apres 10 min sans ecriture)")

    def total(key: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for st in tracked.values():
            for k, n in ((st or {}).get(key) or {}).items():
                out[k] = out.get(k, 0) + int(n or 0)
        return out

    unint, dups = total("uninterpreted"), total("duplicates")
    scope = (f"sur {len(counted)} rollout(s) lus par cette version"
             + (f" ; {len(tracked) - len(counted)} lus avant, non comptes (import-rollouts --all pour les recompter)"
                if len(counted) < len(tracked) else ""))
    lines.append("lues mais non interpretees (" + scope + ") : "
                 + (", ".join(f"{k} x{n}" for k, n in sorted(unint.items(), key=lambda kv: -kv[1])) if unint else "aucune"))
    if dups:
        lines.append("reconnues sans nouvel evenement (meme fait deja importe, ou vide) : "
                     + ", ".join(f"{k} x{n}" for k, n in sorted(dups.items(), key=lambda kv: -kv[1])[:8]))
    mixed = sum(1 for st in tracked.values() if (st or {}).get("usage_format") == "mixte")
    if mixed:
        lines.append(f"! {mixed} fil(s) aux releves de tokens de format mixte (token_count avant token_usage_record) : totaux a verifier")
    return lines


def _follow_state_lines(home: Path) -> list[str]:
    """Suivi continu : en marche (verrou tenu) ou arrete, dernier passage, journal et etat a verifier."""
    from agentwatch.collector import follow as F
    st = F.describe(str(home))
    if st["running"]:
        age = st.get("last_tick_age_s")
        late = isinstance(age, (int, float)) and isinstance(st.get("interval_s"), (int, float)) and age > 4 * st["interval_s"] + 60
        return [f"suivi continu : EN MARCHE, un seul collecteur (pid {st.get('pid')}, demarre {st.get('started')}, "
                f"{st.get('cycles')} cycle(s), dernier passage {st.get('last_tick')}"
                + (f", il y a {age:.0f} s" if isinstance(age, (int, float)) else "") + ")"
                + (" ; ! dernier passage ancien : collecteur bloque ?" if late else ""),
                f"suivi continu : etat {st['status_file']} ; journal {st['log']}"]
    stopped = st.get("stopped") or {}
    if st.get("started"):
        return [f"suivi continu : ARRETE (dernier demarrage {st.get('started')}, dernier passage {st.get('last_tick')}"
                + (f", arret consigne {stopped.get('time')} : {stopped.get('reason')}" if stopped else
                   ", aucun arret consigne : cause inconnue") + ") ; sans collecteur, sessions, report et trends ne lisent "
                f"que les nouveautes recentes (si l'import automatique est actif) ; relance : {command('start')}"]
    return [f"suivi continu : jamais lance avec ce dossier ({command('start')})"]


def _unfinished_backfill(home: Path, cst: dict[str, Any] | None = None) -> str | None:
    """Message si le premier rattrapage de l'historique a ete commence par un collecteur puis interrompu, et que tout
    l'historique n'a jamais ete lu depuis ; sinon None. Rien tant qu'un collecteur tourne (il le termine).
    `cst` : collector_status deja calcule."""
    from agentwatch.collector import daemon as D
    from agentwatch.collector import follow as F
    if cst is None:
        cst = D.collector_status(home)
    if cst.get("alive") or cst.get("state") in ("starting", "unknown") or D.history_read(home):
        return None
    backfill = F.read_json(F.collector_status_path(str(home))).get("backfill")
    if isinstance(backfill, dict) and backfill.get("done") is False:
        return (f"historique pas encore entierement lu (rattrapage du collecteur interrompu) : `{command('start')}` ou "
                f"`{command('collect --backfill')}` le termine")
    return None


def _catch_up(home: Path, cfg: dict[str, Any], store: Any, client: str | None = None) -> None:
    """Avant `sessions`, `report`, `trends`, `compare` : rollouts Codex et transcripts Claude Code nouveaux ou modifies
    depuis la derniere lecture (actifs par defaut : rollouts.auto_import, transcripts.auto_import). Rien si le
    collecteur continu tourne : il tient le verrou et lit deja. Jamais d'exception."""
    codex = client in (None, CLIENT_CODEX) and bool(_rollouts_cfg(cfg).get("auto_import", True))
    claude = client in (None, CLIENT_CLAUDE_CODE) and bool(_transcripts_cfg(cfg).get("auto_import", True))
    try:
        # * Avant tout : sans import automatique, le collecteur est le seul lecteur ; un rapport sur un historique lu a
        #   moitie doit le dire, quel que soit le reglage.
        unread = _unfinished_backfill(home)
    except OSError:
        unread = None
    if unread:
        _err(f"! {unread}")
    if not (codex or claude):
        return
    from agentwatch.collector import follow as F
    lock = F.FollowLock(str(home))
    if not lock.acquire():
        # * Un seul lecteur a la fois : le collecteur (ou un autre import) tient le verrou et lit deja ; un import
        #   concurrent reecrirait le meme etat.
        return
    try:
        if codex:
            out = _import_rollouts(home, cfg, store)
            if out["files"]:
                _err(f"(rollouts Codex : {out['files']} fichier(s) mis a jour, {out['events']} evenement(s) importe(s))")
            if out.get("skipped_zstd"):
                _err(f"! {out['skipped_zstd']} rollout(s) Codex compresse(s) .zst non lu(s) : voir `agentwatch doctor`")
            for e in out["errors"][:3]:
                _err(f"! import des rollouts Codex : {e}")
        if claude:
            res = _import_claude(home, cfg, store, _window_days(_transcripts_cfg(cfg)))
            if res["events_written"]:
                _err(f"(transcripts Claude Code : {res['files_read']} fichier(s) lu(s), "
                     f"{res['events_written']} evenement(s) importe(s))")
            for e in res["errors"][:3]:
                _err(f"! lecture des transcripts Claude Code : {e}")
    finally:
        lock.release()


def _reader_notice(home: Path, client: str | None = None, counts: dict[str, Any] | None = None) -> str | None:
    """Ligne a afficher si des sessions ont ete importees par une version precedente des lecteurs (a relire avec
    `reimport`) ; None sinon. Compte garde par l'import (`import/readers.json`). Jamais d'exception."""
    from agentwatch.collector import reimport as RI
    try:
        counts = RI.stored_counts(home) if counts is None else counts
        return RI.notice({c: n for c, n in counts.items() if client in (None, c)})
    except Exception:  # noqa: BLE001 - une ligne d'information ne doit pas empecher une commande
        return None


def _stale_notice(home: Path, client: str | None = None) -> dict[str, int]:
    """Apres le rattrapage et AVANT tout calcul long (sessions, report, trends, mcp, proposals, compare) : la ligne de
    `sessions` et `doctor` sur stderr si des sessions restent a relire. Rend {client: n} des sessions dont les chiffres
    changeront apres `reimport` (importees par une version precedente des lecteurs, ou relecture commencee), pour le
    champ `stale_sessions` des sorties JSON ; {} sinon : sortie d'un store a jour inchangee. Compte lu dans
    `import/readers.json` (recalcule depuis les etats d'import s'il manque : 0,2 s sur le store complet de 1.0.0).
    Jamais d'exception.

    # * Constate le 2026-12-12 sur un store de la version 1.0.0 : seuls `sessions` et `doctor` le disaient, et
    #   `sessions` apres avoir construit toutes ses lignes (307 s sur le store complet) ; trends, report, proposals et mcp
    #   montraient des chiffres perimes sans rien dire (Codex 39 867 appels / 1 500 erreurs au lieu de 40 090 / 1 727).
    """
    from agentwatch.collector import reimport as RI
    try:
        counts = {c: n for c, n in RI.stored_counts(home).items() if client in (None, c)}
        stale = {c: int(n.get("stale") or 0) + int(n.get("pending") or 0) for c, n in sorted(counts.items())}
    except Exception:  # noqa: BLE001 - une ligne d'information ne doit pas empecher une commande
        return {}
    line = _reader_notice(home, client, counts)
    if line:
        _err(f"! {line}")
    return {c: n for c, n in stale.items() if n > 0}


def _stale_keys(home: Path, stale: dict[str, int]) -> set[tuple[str, str]]:
    """(client, cle de session) des sessions a relire des clients de `stale` (`_stale_notice`), d'apres les etats
    d'import ; lu seulement s'il en reste. Ensemble vide en cas d'erreur (lignes gardees comme avant)."""
    from agentwatch.collector import reimport as RI
    from agentwatch.collector.store import session_key
    keys: set[tuple[str, str]] = set()
    try:
        if stale.get(CLIENT_CODEX):
            from agentwatch.collector import rollouts as R
            state = R.load_state(str(home))
            readers = RI.codex_readers(state)
            roots = readers["stale"] | readers["pending"]
            ids = set(roots)
            for path, st in (state.get("files") or {}).items():
                # * Page de fil lue comme un fil a part par une version anterieure : comptee sous son fil, ses
                #   evenements sont dans sa session fantome (01a0e860 dans le store de 1.0.0), retiree par `reimport`.
                ghost = R.phantom_of(path, st) if R.rollout_ids(path)[0] in roots else None
                if ghost:
                    ids.add(ghost)
            keys |= {(CLIENT_CODEX, session_key(s)) for s in ids}
        if stale.get(CLIENT_CLAUDE_CODE):
            from agentwatch.collector import transcripts as T
            readers = RI.claude_readers(T.load_index(str(home)))
            keys |= {(CLIENT_CLAUDE_CODE, session_key(s)) for s in readers["stale"] | readers["pending"]}
    except Exception:  # noqa: BLE001 - simple economie d'ecriture
        return set()
    return keys


def _auto_import_rollouts(home: Path, cfg: dict[str, Any], store: Any) -> None:
    """Rattrapage des seuls rollouts Codex (inspect --client codex)."""
    _catch_up(home, cfg, store, CLIENT_CODEX)


def _import_claude(home: Path, cfg: dict[str, Any], store: Any, days: float | None,
                   progress: Any = None) -> dict[str, Any]:
    """Lecture incrementale des transcripts Claude Code (principaux et sous-agents) ; `days` borne la premiere lecture
    d'un fichier (None : tout l'historique). Jamais d'exception."""
    from agentwatch.collector import transcripts as T
    try:
        return T.import_changed(str(home), cfg, days=days, progress=progress, store=store)
    except Exception as exc:  # noqa: BLE001 - un import rate ne doit pas empecher un rapport
        return {"files_checked": 0, "files_read": 0, "events_written": 0, "sessions": 0,
                "errors": [f"{type(exc).__name__}: {exc}"]}
    finally:
        T.flush_index(str(home))     # * import ponctuel : index enregistre avant de rendre le verrou


def _codex_version_from_rollouts(cfg: dict[str, Any] | None = None) -> str | None:
    """Version de Codex ecrite par Codex lui-meme dans son dernier rollout (`cli_version`) : lecture d'un fichier,
    aucun processus lance."""
    from agentwatch.collector import rollouts as R
    try:
        paths = R.list_rollouts(cfg or {}, 30, whole_sessions=False)
    except OSError:
        return None
    # * La version est celle du client au moment ou le fil a ete CREE (premiere ligne) : un fil repris plus tard garde
    #   la sienne. On prend donc le fil cree le plus recemment (le nom du rollout commence par sa date de creation).
    paths.sort(key=lambda p: os.path.basename(p))
    for path in reversed(paths[-5:]):
        try:
            with R.open_rollout(path) as fh:             # * `.jsonl` ou `.jsonl.zst` (decompresse en flux)
                for i, line in enumerate(fh):
                    if i >= 20:
                        break
                    if b'"session_meta"' in line and b'"cli_version"' in line:
                        v = json.loads(line).get("payload", {}).get("cli_version")
                        if isinstance(v, str) and v:
                            return f"codex-cli {v} (version du fil Codex le plus recemment cree, lue dans son rollout, sans lancer Codex)"
        except (OSError, ValueError, AttributeError):
            continue
    return None


def _client_version(client: str, cfg: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
    """(version, chemin executable) ; (None, None) si indisponible. Jamais d'exception.

    # ! Codex : jamais de `codex --version` (consigne du 2026-09-19 : AgentWatch ne lance pas Codex). La version vient
    #   du dernier rollout ; l'executable n'est que localise.
    """
    exe = shutil.which("claude" if client == CLIENT_CLAUDE_CODE else "codex")
    if exe is None and client == CLIENT_CODEX and os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
        if base.is_dir():
            cands = sorted(base.glob("*/codex.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
            if cands:
                exe = str(cands[0])
    if client == CLIENT_CODEX:
        return _codex_version_from_rollouts(cfg), exe
    if exe is None:
        return None, None
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20)
        line = (r.stdout or r.stderr).strip().splitlines()
        return (line[0] if line else None), exe
    except (OSError, subprocess.SubprocessError):
        return None, exe


def _resolve_session(store: Any, ident: str, client: str | None) -> tuple[str, str]:
    matches = store.find_session(ident, client)
    if not matches:
        raise SystemExit(f"session introuvable : {ident!r} (voir `agentwatch sessions`)")
    if len(matches) > 1:
        raise SystemExit("identifiant ambigu : " + ", ".join(f"{c}/{k}" for c, k in matches) + " (precisez --client ou l'identifiant complet)")
    return matches[0]


# ---------------------------------------------------------------------------- commandes
def cmd_ingest(args: argparse.Namespace) -> int:
    from agentwatch.collector.ingest import run_hook
    argv = ["--client", args.client]
    if args.home:
        argv += ["--home", args.home]
    return run_hook(argv)


def cmd_replay(args: argparse.Namespace) -> int:
    """Rejoue des payloads enregistres (JSON objet, liste ou JSONL). Ne rien executer."""
    from agentwatch.collector.ingest import ingest_payload
    from agentwatch.core import schema as S
    home = home_dir(args.home)
    cfg = load_config(home)
    files: list[Path] = []
    for p in args.paths:
        path = Path(p)
        if path.is_dir():
            files += sorted(x for x in path.iterdir() if x.suffix in (".json", ".jsonl"))
        else:
            files.append(path)
    written = dropped = 0
    ns = time.time_ns()
    for f in files:
        text = f.read_text(encoding="utf-8")
        payloads: list[Any] = []
        if f.suffix == ".jsonl":
            payloads = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            obj = json.loads(text)
            payloads = obj if isinstance(obj, list) else [obj]
        for payload in payloads:
            if isinstance(payload, dict):
                payload.pop("_note", None)
                if args.session_id:
                    payload["session_id"] = args.session_id
            path, incident = ingest_payload(payload, args.client, home, cfg, source=S.SOURCE_REPLAY, started_ns=ns)
            ns += 50_000_000
            if path:
                written += 1
            else:
                dropped += 1
    _out(f"rejoue : {written} evenement(s) ecrit(s), {dropped} incident(s) (dossier {home})")
    return 0 if dropped == 0 else 1


def cmd_sessions(args: argparse.Namespace) -> int:
    from agentwatch.collector.store import EventStore
    from agentwatch.core.session import count_sessions, list_sessions
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    _catch_up(home, cfg, store, args.client)
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit doit valoir au moins 1")
    # * Avis avant de construire les lignes (minutes sur un store complet a relire). Les lignes des sessions a relire
    #   sont gardees comme les autres : `reimport` change leurs segments, donc leur signature, et elles sont alors
    #   recalculees ; les garder evite de tout recalculer a chaque `sessions` d'ici la. En JSON (une liste), ces lignes
    #   portent `"stale": true`.
    stale = _stale_keys(home, _stale_notice(home, args.client))
    # * Texte : les 30 plus recentes par defaut (lisible, rapide) ; JSON : toutes, sauf --limit.
    limit = None if args.all else args.limit if args.limit is not None else (None if args.json else 30)
    rows = list_sessions(store, cfg, client=args.client, limit=limit)
    _print_health(_health(home, cfg, store))
    if args.json:
        if stale:
            rows = [{**r, "stale": True} if (r["client"], r["session_key"]) in stale else r for r in rows]
        _out(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        _out(f"aucune session enregistree dans {home}")
        return 0
    _out(f"{'client':<12} {'session':<40} {'debut':<24} {'fin':<24} {'evts':>6} {'appels':>6} {'erreurs':>7} {'ouverts':>7}")
    for r in rows:
        _out(f"{r['client']:<12} {(r['session_id'] or r['session_key'])[:40]:<40} {(r['first_time'] or ''):<24} {(r['last_time'] or ''):<24} "
             f"{r['events']:>6} {r['calls']:>6} {r['errors']:>7} {r['open_calls']:>7}")
    if limit:
        more = count_sessions(store, args.client) - len(rows)
        if more > 0:
            _out(f"... {more} session(s) plus ancienne(s) : agentwatch sessions --all (ou --limit N)")
    return 0


def _slice_bounds(args: argparse.Namespace) -> tuple[int | None, int | None]:
    """Tranche demandee (--day, --since, --until), en nanosecondes UTC ; (None, None) sinon."""
    from agentwatch.core.timeslice import day_bounds, parse_when
    since = until = None
    try:
        if getattr(args, "day", None):
            since, until = day_bounds(args.day)
        if getattr(args, "since", None):
            since = parse_when(args.since)
        if getattr(args, "until", None):
            until = parse_when(args.until)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if since is not None and until is not None and until <= since:
        raise SystemExit("--until doit suivre --since")
    return since, until


_JSON_STREAM_MIN = 64       # * conteneur de profondeur 2 ecrit element par element au-dela de ce nombre d'elements
_JSON_SLICE = 1 << 20       # * caracteres par ecriture


def _write_json(obj: Any, fh: Any) -> None:
    """Ecrit `obj` exactement comme json.dumps(obj, indent=2, ensure_ascii=False), sans construire tout le texte.

    # * Rapport JSON de 176 Mo (session 01a167f7, store complet) : dumps gardait le texte entier (2 octets par
    #   caractere), puis write_text sa copie encodee : 1179 Mo au pic. Ici les conteneurs du haut (et les grands de
    #   profondeur 2 : noeuds du graphe...) sont ecrits element par element ; chaque element est encode seul, par le
    #   codeur C de json (json.dump passe par le codeur Python, environ 3 fois plus lent avec indent).
    """
    enc = json.JSONEncoder(indent=2, ensure_ascii=False)

    def emit(o: Any, depth: int) -> None:
        pad = "  " * depth
        big = isinstance(o, (dict, list, tuple)) and bool(o) and (depth < 2 or (depth == 2 and len(o) > _JSON_STREAM_MIN))
        if big and isinstance(o, dict) and all(isinstance(k, str) for k in o):
            sep = "{\n"
            for k, v in o.items():
                fh.write(f"{sep}{pad}  {enc.encode(k)}: ")
                emit(v, depth + 1)
                sep = ",\n"
            fh.write(f"\n{pad}}}")
        elif big and isinstance(o, (list, tuple)):
            sep = "[\n"
            for v in o:
                fh.write(f"{sep}{pad}  ")
                emit(v, depth + 1)
                sep = ",\n"
            fh.write(f"\n{pad}]")
        else:
            # * Ecrit par tranches de 1 Mo : un gros element (un signalement de 46 Mo constate) n'est ni recopie en entier
            #   par le decalage des lignes, ni encode en UTF-8 d'un bloc.
            text = enc.encode(o)
            for i in range(0, len(text), _JSON_SLICE):
                part = text[i:i + _JSON_SLICE]
                fh.write(part.replace("\n", "\n" + pad) if depth else part)

    emit(obj, 0)


def _analyse(home: Path, cfg: dict[str, Any], client: str, skey: str,
             since: int | None = None, until: int | None = None, *, shared_json: bool = False,
             copy_findings: bool = True, stale: dict[str, int] | None = None) -> dict[str, Any]:
    from agentwatch.collector.store import EventStore
    from agentwatch.core.session import load_session
    from agentwatch.detectors import run_detectors
    from agentwatch.reports.feedback import load_feedback
    from agentwatch.reports.json_report import build_report
    from agentwatch.reports.stats import compute_stats, coverage_matrix
    store = EventStore(home, cfg)
    view = load_session(store, client, skey, cfg)
    if since is not None or until is not None:
        from agentwatch.core.timeslice import slice_view
        view = slice_view(view, since, until)
    findings = run_detectors(view, cfg)
    report = build_report(view, compute_stats(view, cfg), coverage_matrix(view), findings, cfg, load_feedback(home),
                          _read_install_meta(home, client), copy_findings=copy_findings and not shared_json)
    report["collection_health"] = _health(home, cfg, store)
    if stale:
        report["stale_sessions"] = stale        # * sessions a relire par `reimport` (`_stale_notice`)
    if shared_json:
        from agentwatch.reports.shared_json import compact_report
        return compact_report(report)
    return report


def cmd_report(args: argparse.Namespace) -> int:
    from agentwatch.collector.store import EventStore
    from agentwatch.reports.markdown import render_markdown
    since, until = _slice_bounds(args)          # * tranche verifiee avant toute lecture du store
    home = home_dir(args.home)
    cfg = load_config(home)
    # * --rank : ordre de CE rapport seulement (copie de la configuration). Ecrit dans `cfg`, il changeait aussi la
    #   configuration vue par le rattrapage et par list_sessions (`--latest`) : lignes de `sessions` reconstruites.
    rcfg = cfg
    if args.rank:
        rcfg = {**cfg, "report": {**(cfg.get("report") if isinstance(cfg.get("report"), dict) else {}),
                                  "ranking": args.rank}}
    store = EventStore(home, cfg)
    _catch_up(home, cfg, store, args.client)
    stale = _stale_notice(home, args.client)
    if args.latest:
        from agentwatch.core.session import list_sessions
        rows = list_sessions(store, cfg, client=args.client, limit=5)
        if not rows:
            raise SystemExit("aucune session enregistree")
        client, skey = rows[0]["client"], rows[0]["session_key"]
    else:
        if not args.session:
            raise SystemExit("precisez --session <id> ou --latest")
        client, skey = _resolve_session(store, args.session, args.client)
    # * JSON : rapport encode aussitot, les signalements n'ont pas a etre copies (asdict) avant l'encodage.
    report = _analyse(home, rcfg, client, skey, since, until, shared_json=args.format == "json-refs",
                      copy_findings=args.format not in ("json", "json-refs"), stale=stale)
    fmt = args.format
    if fmt == "auto":
        # * Rich (optionnel) dans un terminal interactif, Markdown partout ailleurs (tubes, fichiers).
        from agentwatch.reports.rich_view import rich_available
        fmt = "rich" if rich_available() and sys.stdout.isatty() and not args.out else "markdown"
    if fmt in ("rich", "html", "svg"):
        from agentwatch.reports import rich_view
        if not rich_view.rich_available():
            raise SystemExit(rich_view.missing_rich_message())
        if fmt == "rich" and not args.out:
            rich_view.render_to_terminal(report)
            return 0
        text = rich_view.export(report, "text" if fmt == "rich" else fmt, width=args.width)
    elif fmt in ("json", "json-refs"):
        # * Ecrit en flux, meme texte que json.dumps(indent=2) : jamais tout le texte en memoire, ni sa copie encodee.
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                _write_json(report, fh)
            _out(f"rapport ecrit : {args.out}")
        elif sys.stdout is not None:
            _write_json(report, sys.stdout)
            sys.stdout.write("\n")
        return 0
    else:
        text = render_markdown(report)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        _out(f"rapport ecrit : {args.out}")
    else:
        _out(text)
    return 0


def cmd_trends(args: argparse.Namespace) -> int:
    """Vue multi-sessions : motifs recurrents par projet, client et session (rien de nouveau n'est detecte)."""
    from agentwatch.collector.store import EventStore
    from agentwatch.reports.feedback import load_feedback
    from agentwatch.reports.trends import build_trends, render_trends_markdown
    home = home_dir(args.home)
    cfg = load_config(home)
    tcfg = cfg.get("trends") if isinstance(cfg.get("trends"), dict) else {}
    days = args.days if args.days is not None else int(tcfg.get("days", 7))
    min_sessions = args.min_sessions if args.min_sessions is not None else int(tcfg.get("min_sessions", 2))
    store = EventStore(home, cfg)
    _catch_up(home, cfg, store, args.client)
    stale = _stale_notice(home, args.client)
    # * --import-transcripts : relecture complete des transcripts de chaque session retenue (le rattrapage ci-dessus
    #   ne lit que les fichiers nouveaux ou modifies).
    importer = (lambda c, k: _import_transcripts(store, cfg, c, k)) if args.import_transcripts else None
    from agentwatch.collector import follow as F
    lock = F.FollowLock(str(home))
    if importer is not None and not lock.acquire():
        # * Le collecteur lit deja les transcripts : une relecture a part en meme temps ecrirait des doublons.
        _err("! --import-transcripts ignore : le collecteur AgentWatch lit deja les transcripts (verrou tenu)")
        importer = None
    try:
        report = build_trends(store, cfg, load_feedback(home), days=days, client=args.client,
                              project=args.project, min_sessions=min_sessions, importer=importer)
    finally:
        lock.release()
    report["collection_health"] = _health(home, cfg, store)
    if stale:
        report["stale_sessions"] = stale
    text = json.dumps(report, indent=2, ensure_ascii=False) if args.format == "json" else render_trends_markdown(report)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        _out(f"rapport ecrit : {args.out}")
    else:
        _out(text)
    return 0


def _emit(text: str, out: str | None, what: str = "rapport") -> None:
    if out:
        Path(out).write_text(text, encoding="utf-8")
        _out(f"{what} ecrit : {out}")
    else:
        _out(text)


def _mcp_parts(cfg: dict[str, Any], store: Any, *, client: str | None = None, project: str | None = None,
               only: tuple[str, str] | None = None, days: float | None = None) -> Any:
    """Parties MCP (`mcp_report.mcp_part`) des sessions retenues, une a la fois (generateur). `days` : dernier evenement
    dans les N derniers jours, lu dans l'index des sessions avant tout chargement. Parties gardees par session et filtre
    `--project` avant chargement : reports/derived_cache.py."""
    from agentwatch.reports import derived_cache as DC
    from agentwatch.reports.mcp_report import mcp_part
    cutoff = time.time_ns() - int(days * 86_400e9) if days else None

    def build(view: Any, _parts: tuple[str, ...], _client: str, _skey: str) -> dict[str, Any]:
        return {"mcp": mcp_part(view, cfg)}

    for _c, _k, _base, values in DC.collect(store, cfg, ("mcp",), build, client=client, project=project,
                                            since_ns=cutoff, only=only, strict=False):
        yield values["mcp"]


def cmd_mcp(args: argparse.Namespace) -> int:
    """Serveurs MCP sur plusieurs sessions : cout en tokens (sorties et definitions), echecs, durees et conseils."""
    from agentwatch.collector.store import EventStore
    from agentwatch.reports.mcp_report import mcp_rollup_parts, render_mcp_markdown
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    _catch_up(home, cfg, store, args.client)
    stale = _stale_notice(home, args.client)
    only = _resolve_session(store, args.session, args.client) if args.session else None
    rollup = mcp_rollup_parts(_mcp_parts(cfg, store, client=args.client, project=args.project, only=only,
                                         days=None if only else args.days), cfg)
    if stale:
        rollup["stale_sessions"] = stale
    _emit(json.dumps(rollup, indent=2, ensure_ascii=False) if args.format == "json" else render_mcp_markdown(rollup), args.out)
    return 0


def cmd_proposals(args: argparse.Namespace) -> int:
    """Taches repetitives a outiller : motifs presents dans plusieurs sessions, gains estimes, brouillons."""
    from agentwatch.collector.store import EventStore
    from agentwatch.reports import proposals as PR
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    _catch_up(home, cfg, store, args.client)
    stale = _stale_notice(home, args.client)
    report = PR.build_proposals(store, cfg, days=args.days, client=args.client, project=args.project,
                                min_sessions=args.min_sessions)
    if stale:
        report["stale_sessions"] = stale
    if args.draft:
        pattern = PR.select_pattern(report["patterns"], args.draft)
        if pattern is None:
            _err("motif introuvable : donner un rang ou une cle (debut de cle sans ambiguite) ; voir `agentwatch proposals`")
            return 2
        out_dir = Path(args.draft_dir) if args.draft_dir else home / "exports" / "proposals"
        for path in PR.draft(pattern, out_dir):
            _out(f"brouillon ecrit : {path}")
        _out("a relire et adapter avant usage : un brouillon decrit le motif observe, il n'est pas teste")
        return 0
    _emit(json.dumps(report, indent=2, ensure_ascii=False) if args.format == "json"
          else PR.render_proposals_markdown(report), args.out)
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    """Avant / apres une correction : memes mesures sur deux periodes, rapportees a l'activite, avec IC 95 %."""
    import json as _json
    from agentwatch.collector.store import EventStore
    from agentwatch.core import schema as S
    from agentwatch.core.correlate import SessionView
    from agentwatch.core.session import list_sessions, load_session, project_matches
    from agentwatch.core.timeslice import parse_when, slice_view
    from agentwatch.reports import compare as CMP
    # * Arguments verifies AVANT toute lecture du store : une faute de frappe ne doit pas couter le chargement de toutes
    #   les sessions (constate le 2026-12-11 : 50 s puis MemoryError sur 354 sessions avant « precisez --at »).
    try:
        since = parse_when(args.since) if args.since else None
        until = parse_when(args.until) if args.until else None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    ref: dict[str, Any] = {}
    at: int | None = None
    at_label = pref = ""
    by_md = False                       # * --at agents-md:<empreinte> : instant connu seulement apres lecture de tout
    if args.save_reference:
        if since is None or until is None:
            raise SystemExit("une reference exige une periode explicite : --since et --until")
        target = Path(args.save_reference)
        if target.is_dir() or not target.absolute().parent.is_dir():
            raise SystemExit(f"--save-reference : fichier impossible a ecrire ici : {args.save_reference}")
    elif args.reference:
        try:
            ref = _json.loads(Path(args.reference).read_text(encoding="utf-8"))
            ref_until = int(ref["period"]["until_ns"])
            if not isinstance(ref["measure"], dict):
                raise ValueError("mesure absente")
            str(ref["period"]["since"]), str(ref["period"]["until"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SystemExit(f"reference illisible : {exc}") from None
        if since is None:
            raise SystemExit("--since est requis avec --reference : debut de la periode a comparer (ex. date de l'ajout a AGENTS.md)")
        if since < ref_until:
            raise SystemExit("la periode comparee doit commencer apres la fin de la reference")
    elif args.list_agents_md:
        pass
    elif not args.at:
        raise SystemExit("precisez --at <instant> ou --at agents-md:<empreinte> (voir --list-agents-md)")
    elif args.at.startswith("agents-md:"):
        by_md, pref = True, args.at.split(":", 1)[1]
    else:
        try:
            at = parse_when(args.at)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        at_label = S.now_iso(at / 1e9)
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    _catch_up(home, cfg, store, args.client)
    stale = _stale_notice(home, args.client)
    # * --project juge d'abord la ligne de `list_sessions` (meme dossier de projet que la vue, sans l'ouvrir) ; une ligne
    #   sans dossier connu est gardee et jugee apres chargement. L'ordre de cette liste est garde : CMP.merge et
    #   CMP.agents_md_versions recoivent les memes parties dans le meme ordre.
    rows = [r for r in list_sessions(store, cfg, client=args.client)
            if "project_dir" not in r or project_matches(args.project, r["project_dir"])]
    want_md = bool(args.save_reference or args.list_agents_md or by_md)

    def views(keys: set[tuple[str, str]] | None = None) -> Any:
        """Vues retenues, UNE A LA FOIS (aucune n'est gardee : 18 a 25 Ko par appel, plus de 2 Go pour tout le store)."""
        for r in rows:
            key = (r["client"], r["session_key"])
            if keys is not None and key not in keys:
                continue
            view = load_session(store, key[0], key[1], cfg)
            if project_matches(args.project, view.project_dir):
                yield key, view
            del view                # * rendue avant de charger la suivante

    def in_window(v: Any) -> bool:
        return bool(v.calls) and not (since and (v.last_ns or 0) < since) and not (until and (v.first_ns or 0) >= until)

    def split_at(v: Any, at_ns: int, before: list[dict[str, Any]], after: list[dict[str, Any]]) -> None:
        if (v.first_ns or 0) < at_ns:
            before.append(CMP.measure(slice_view(v, since, at_ns), cfg))
        if (v.last_ns or 0) >= at_ns:
            after.append(CMP.measure(slice_view(v, at_ns, until), cfg))

    # * Un seul passage : chaque vue donne ses mesures, son drapeau d'horodatage et ses marqueurs AGENTS.md (seuls gardes,
    #   dans une vue reduite), puis elle est rendue. --at agents-md: : l'instant depend de toutes les sessions ; ce
    #   passage note quelles sessions mesurer, un second les recharge une a une.
    n_unreliable = 0
    md_views: list[SessionView] = []
    parts: list[dict[str, Any]] = []
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    later: set[tuple[str, str]] = set()
    for key, v in views():
        if v.timing_unreliable_agents:
            n_unreliable += 1           # * leur heure reelle est inconnue : aucune periode sure
            del v
            continue
        if want_md:
            marks = [m for m in v.markers if m.phase == S.PHASE_MESSAGE and m.meta.get("role") == "context"
                     and m.meta.get("agents_md_fp")]
            if marks:
                md_views.append(SessionView(client=v.client, session_id=v.session_id, markers=marks))
        if in_window(v):
            if args.save_reference or args.reference:
                parts.append(CMP.measure(slice_view(v, since, until), cfg))
            elif at is not None:
                split_at(v, at, before, after)
            elif by_md:
                later.add(key)
        del v

    if args.save_reference:
        assert since is not None and until is not None
        m = CMP.merge(parts)
        in_period = CMP.agents_md_versions(md_views)
        ref = {"kind": "agentwatch-reference", "compare_version": CMP.COMPARE_VERSION, "agentwatch_version": __version__,
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "period": {"since": S.now_iso(since / 1e9), "until": S.now_iso(until / 1e9), "since_ns": since, "until_ns": until},
               "filters": {"client": args.client or "tous", "project": args.project},
               "excluded_unreliable_sessions": n_unreliable, "measure": m,
               "agents_md_versions": [{k: r[k] for k in ("fingerprint", "chars", "first_time", "last_time")} for r in in_period
                                      if r["first_time"] and r["first_time"] < S.now_iso(until / 1e9)
                                      and r["last_time"] and r["last_time"] >= S.now_iso(since / 1e9)]}
        if stale:
            ref["stale_sessions"] = stale
        Path(args.save_reference).write_text(_json.dumps(ref, ensure_ascii=False, indent=1), encoding="utf-8")
        text = CMP.render_reference(ref)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            _out(f"reference ecrite : {args.save_reference} ; rapport : {args.out}")
        else:
            _out(text)
            _out(f"reference ecrite : {args.save_reference}")
        return 0
    if args.reference:
        assert since is not None
        b, a = ref["measure"], CMP.merge(parts)
        result = {"client": args.client or "tous", "at_ns": since,
                  "at_label": f"reference du {ref['period']['since']} au {ref['period']['until']} ; periode comparee a partir du "
                              f"{S.now_iso(since / 1e9)}" + (f" jusqu'au {S.now_iso(until / 1e9)}" if until else ""),
                  "before": b, "after": a, "excluded_unreliable_sessions": n_unreliable, "comparison": CMP.compare(b, a)}
        if stale:
            result["stale_sessions"] = stale
        text = _json.dumps(result, ensure_ascii=False, indent=2) if args.format == "json" else CMP.render_markdown(result)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            _out(f"comparaison ecrite : {args.out}")
        else:
            _out(text)
        return 0
    if args.list_agents_md:
        versions = CMP.agents_md_versions(md_views)
        if not versions:
            _out("aucune version d'AGENTS.md observee (marqueurs world_state des rollouts Codex)")
            return 0
        _out("Versions d'AGENTS.md vues par Codex (empreinte du texte injecte, jamais le texte) :")
        for r in versions:
            _out(f"- agents-md:{r['fingerprint'][:8]} : {r['chars']} caracteres ; vue du {r['first_time']} au {r['last_time']} ; "
                 f"{r['sessions']} session(s)")
        _out("Comparer avant / apres une version : agentwatch compare --at agents-md:<empreinte>")
        return 0
    if at is None:
        match = [r for r in CMP.agents_md_versions(md_views) if r["fingerprint"].startswith(pref)]
        if len(match) != 1:
            raise SystemExit(f"empreinte AGENTS.md {pref!r} : {len(match)} version(s) correspondante(s) (voir --list-agents-md)")
        at, at_label = int(match[0]["first_ns"]), f"premiere apparition d'AGENTS.md {pref} ({match[0]['first_time']})"
        del md_views
        for _key, v in views(later):
            if not v.timing_unreliable_agents and in_window(v):
                split_at(v, at, before, after)
            del v
    b, a = CMP.merge(before), CMP.merge(after)
    result = {"client": args.client or "tous", "at_ns": at, "at_label": at_label, "before": b, "after": a,
              "excluded_unreliable_sessions": n_unreliable, "comparison": CMP.compare(b, a)}
    if stale:
        result["stale_sessions"] = stale
    text = _json.dumps(result, ensure_ascii=False, indent=2) if args.format == "json" else CMP.render_markdown(result)
    if n_unreliable and args.format != "json":
        text += f"\n{n_unreliable} session(s) ecartee(s) : horodatages reecrits d'un bloc, periode reelle inconnue.\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        _out(f"comparaison ecrite : {args.out}")
    else:
        _out(text)
    return 0


def _inspect_source(home: Path, cfg: dict[str, Any], session: str, client: str | None) -> tuple[str, Any, list[Any]]:
    """(client, module d'export, fichiers sources) de la session a inspecter, resolus AVANT d'ouvrir la sortie.

    # * Sans --client : le client que le store connait pour cet identifiant, sinon celui dont les journaux contiennent
    #   la session. Constate le 2026-12-11 : le defaut codex repondait « aucun rollout pour la session » a un identifiant
    #   Claude Code copie depuis `agentwatch sessions`.
    """
    from agentwatch.reports import inspect as codex_export
    from agentwatch.reports import inspect_claude as claude_export
    mods = {CLIENT_CODEX: codex_export, CLIENT_CLAUDE_CODE: claude_export}
    other = {CLIENT_CODEX: CLIENT_CLAUDE_CODE, CLIENT_CLAUDE_CODE: CLIENT_CODEX}
    if client:
        candidates = [client]
    else:
        from agentwatch.collector.store import EventStore
        known = {c for c, _k in EventStore(home, cfg).find_session(session) if c in mods}
        candidates = sorted(known) if len(known) == 1 else [CLIENT_CODEX, CLIENT_CLAUDE_CODE]
    found: dict[str, list[Any]] = {}
    errors: list[str] = []
    for c in candidates:
        try:
            files = mods[c].session_files(cfg, session)
        except ValueError as exc:
            if not (c == CLIENT_CLAUDE_CODE and str(exc).startswith("aucun transcript")):
                errors.append(str(exc))         # * prefixe ambigu, identifiant invalide
            continue
        if files:
            found[c] = list(files)
    if len(found) > 1:
        raise SystemExit(f"session {session!r} trouvee chez codex et chez claude-code : precisez --client")
    if found:
        c, files = next(iter(found.items()))
        return c, mods[c], files
    if errors:
        raise SystemExit(" ; ".join(errors))
    if client:
        what = "aucun rollout Codex" if client == CLIENT_CODEX else "aucun transcript Claude Code"
        raise SystemExit(f"{what} pour la session {session!r} (session {other[client]} ? --client {other[client]}, "
                         "ou sans --client pour le deduire)")
    raise SystemExit(f"aucun rollout Codex ni transcript Claude Code pour la session {session!r} (voir `agentwatch sessions`)")


def _write_replacing(out_path: Path, write: Any) -> Any:
    """Ecrit dans un fichier temporaire voisin, renomme sur `out_path` seulement en cas de succes : un echec ne laisse
    ni fichier vide ni fichier existant tronque (constate le 2026-12-11 : --out sur un fichier existant et une session
    mal tapee vidaient ce fichier).

    # * Comme l'ecriture directe d'avant (`open(out_path, "w")`) : un lien symbolique est suivi (sa cible est
    #   remplacee, le lien reste) ; un fichier protege en ecriture (droits, attribut lecture seule sous Windows) est
    #   refuse avant tout travail, par la meme PermissionError, au lieu d'etre remplace ; dans un dossier ou rien ne
    #   peut etre cree, un fichier inscriptible recoit le contenu prepare en memoire, ecrit seulement en cas de succes.
    """
    import errno
    import io
    import tempfile
    target = Path(os.path.realpath(out_path)) if out_path.is_symlink() else out_path
    if target.exists() and not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(out_path))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    except PermissionError:
        if not target.is_file():
            raise
        buf = io.StringIO(newline="\n")
        result = write(buf)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(buf.getvalue())
        return result
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as fh:
            result = write(fh)
        # * Memes droits qu'une ecriture directe : ceux du fichier remplace, sinon ceux d'un nouveau fichier.
        if target.exists():
            shutil.copymode(target, tmp)
        else:
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(tmp, 0o666 & ~mask)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.chmod(tmp, 0o600)        # * rendu lecture seule (copymode) : sinon Windows refuse de le supprimer
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return result


def cmd_inspect(args: argparse.Namespace) -> int:
    """Export detaille relu dans les journaux du client, secrets masques, fichier local."""
    from agentwatch.collector.store import EventStore
    home = home_dir(args.home)
    cfg = load_config(home)
    filters = {k: getattr(args, k, None) for k in ("kinds", "role", "contains", "source_line")}
    run_view = getattr(args, "list_runs", False) or getattr(args, "run", None) is not None
    if getattr(args, "fields", None) and not getattr(args, "run", None):
        raise SystemExit("--field necessite --run")
    if getattr(args, "through_line", None) is not None and not run_view:
        raise SystemExit("--through-line necessite --run ou --list-runs")
    if getattr(args, "fields_only", False) and not (getattr(args, "run", None) and getattr(args, "fields", None)):
        raise SystemExit("--fields-only necessite --run et --field")
    since, until = _slice_bounds(args)
    claude_only = run_view or any(v is not None for v in filters.values())
    if claude_only and getattr(args, "client", None) == CLIENT_CODEX:
        raise SystemExit("les filtres types de cette version concernent --client claude-code")
    # * Session et fichiers sources resolus (introuvable, prefixe ambigu) avant toute ecriture.
    client, INS, sources = _inspect_source(home, cfg, args.session, getattr(args, "client", None))
    if claude_only and client != CLIENT_CLAUDE_CODE:
        raise SystemExit(f"les filtres types de cette version concernent --client claude-code (session {client})")
    ext = "md" if args.format == "markdown" else "jsonl"
    out_path = Path(args.out) if args.out else home / "exports" / f"{args.session[:13]}-{time.strftime('%Y%m%d-%H%M%S')}.{ext}"
    # * L'export ne doit jamais tronquer son propre journal source (ni un autre
    #   fil de la session), meme via un lien ou un chemin relatif equivalent.
    for item in sources:
        source_path = Path(item[0] if isinstance(item, tuple) else item)
        same = out_path.resolve() == source_path.resolve()
        if not same and out_path.exists():
            same = out_path.samefile(source_path)
        if same:
            raise SystemExit("le fichier de sortie est un journal source : export refuse pour le preserver")
    if out_path.is_dir():
        raise SystemExit(f"--out designe un dossier : {out_path}")
    if client != CLIENT_CLAUDE_CODE:
        _auto_import_rollouts(home, cfg, EventStore(home, cfg))    # * parts calculees par appel a jour
    if run_view:
        from agentwatch.reports import inspect_runs
        try:
            result = inspect_runs.analyse(cfg, str(home), args.session, run=args.run, fields=args.fields,
                                          thread=args.thread, since=since, until=until, max_chars=args.max_chars,
                                          limit=args.limit, offset=args.offset, through_line=args.through_line, **filters)
            if args.fields_only:
                result = inspect_runs.compact_answer(result)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        _write_replacing(out_path, lambda fh: inspect_runs.render(result, fh, args.format))
        _out(f"vue par run ecrite : {out_path} ({out_path.stat().st_size} octets) ; "
             "versions consignees uniquement, aucune consommation API ni economie deduite")
        return 0
    try:
        summary = _write_replacing(out_path, lambda fh: INS.export_session(
            cfg, str(home), args.session, fh, thread=args.thread, since=since, until=until, max_chars=args.max_chars,
            reasoning=args.reasoning, fmt=args.format, conclusions=not args.no_conclusions,
            **(filters if client == CLIENT_CLAUDE_CODE else {})))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    flags = ", ".join(f"{k.strip('[]')} {v}" for k, v in summary["flags"].items() if v) or "aucun"
    _out(f"export ecrit : {out_path} ({out_path.stat().st_size} octets) ; {len(summary['threads'])} fil(s) ; "
         f"{sum(summary['kinds'].values())} evenement(s) ; signalements : {flags}")
    _out("contenu en clair (secrets masques) : fichier local, a ne pas partager sans relecture")
    if summary.get("selection", {}).get("active"):
        selection = summary["selection"]
        _out(f"selection : {selection['selected']}/{selection['examined']} evenement(s) ; releves de tokens non attribues a la selection")
    return 0


def cmd_claude_context(args: argparse.Namespace) -> int:
    """Analyse passive d'un ensemble explicite de transcripts, sans import ni collecte."""
    from agentwatch.reports import claude_context as CC
    home = home_dir(args.home)
    cfg = load_config(home)
    out_path = Path(args.out)
    try:
        for source in CC.source_files(cfg, args.session):
            if out_path.resolve() == source.resolve() or (out_path.exists() and out_path.samefile(source)):
                raise ValueError("le fichier de sortie est un journal source : export refuse pour le preserver")
        result = CC.analyse(cfg, str(home), args.session)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _out(f"contexte Claude : {result['usage']['requests']} requetes uniques, {len(result['windows'])} fenetres/segments, "
         f"{len(result['compactions'])} compactions distinctes ; {out_path}")
    _out("deltas calcules ; retention par requete indeterminee hors preuves explicites, aucune economie de session deduite")
    return 0


def cmd_feedback(args: argparse.Namespace) -> int:
    from agentwatch.reports.feedback import set_feedback
    home = home_dir(args.home)
    data = set_feedback(home, args.finding, args.mark, args.note)
    _out(f"retour enregistre pour {args.finding} : {args.mark} ({len(data)} retour(s) au total dans {home / 'feedback.json'})")
    return 0


def cmd_compact(args: argparse.Namespace) -> int:
    from agentwatch.collector.store import EventStore
    home = home_dir(args.home)
    store = EventStore(home, load_config(home))
    total = 0
    for client, skey, _ in list(store.iter_sessions()):
        if args.session and not (skey == args.session or skey.startswith(args.session)):
            continue
        n = store.compact_session(client, skey)
        if n:
            _out(f"{client}/{skey} : {n} fichier(s) fusionne(s) en segment")
        total += n
    _out(f"compaction terminee : {total} fichier(s)")
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    from agentwatch.collector.store import EventStore
    home = home_dir(args.home)
    cfg = load_config(home)
    from agentwatch.collector.store import prune_lines
    days = args.days if args.days is not None else int(cfg.get("retention_days", 30))
    if days < 1:
        raise SystemExit("--days doit valoir au moins 1")
    store = EventStore(home, cfg)
    # * Retention d'apres l'heure du dernier evenement de chaque session (jamais la date des fichiers) ; --dry-run
    #   liste exactement les sessions qu'un passage reel supprimerait.
    rows = store.prune(days, dry_run=args.dry_run)
    for line in prune_lines(rows, days, args.dry_run):
        _out(line)
    if args.dry_run and rows:
        # * Meme dossier que l'apercu : sans --home, la commande copiee viserait le dossier par defaut.
        _out(f"pour supprimer : {command(f'prune --days {days}')} (dossier {home})")
    return 0


def cmd_import_usage(args: argparse.Namespace) -> int:
    """Interface d'import d'usage (tokens) au format JSONL documente dans docs/events.md.

    Chaque ligne : {"client", "session_id", "scope": "call|turn|session", "tool_use_id"?, "model"?,
    "input_tokens"?, "output_tokens"?, "cache_read_tokens"?, "cache_creation_tokens"?, "source", "timestamp"?}
    """
    from agentwatch.collector.store import EventStore
    from agentwatch.core import schema as S
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    written = rejected = 0
    for line in Path(args.file).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            rejected += 1
            continue
        if not isinstance(row, dict) or row.get("client") not in SUPPORTED_CLIENTS or not row.get("session_id") or not row.get("source"):
            rejected += 1
            continue
        ev = S.empty_event()
        # * Sans tool_use_id, l'observation porte sur la session : un marqueur, jamais un appel fictif.
        ev.update({"source": S.SOURCE_IMPORT, "client": row["client"], "session_id": row["session_id"],
                   "call_id": row.get("tool_use_id"), "phase": S.PHASE_OBSERVATION if row.get("tool_use_id") else S.PHASE_USAGE,
                   "hook_event_name": "usage_import",
                   "model": row.get("model"), "event_time": row.get("timestamp"),
                   "usage": {k: row.get(k) for k in ("scope", "input_tokens", "output_tokens", "cache_read_tokens",
                                                     "cache_creation_tokens", "source")}})
        ev["evidence"]["import_file"] = Path(args.file).name
        store.write_event(ev)
        written += 1
    _out(f"usage importe : {written} observation(s), {rejected} ligne(s) rejetee(s)")
    return 0


def cmd_import_transcripts(args: argparse.Namespace) -> int:
    """Lire les transcripts de Claude Code : `--all` lit tous les transcripts du disque (incremental, sessions sans hooks
    comprises) ; `--session` / `--latest` relisent entierement une session deja connue."""
    from agentwatch.collector.store import EventStore
    from agentwatch.core.session import list_sessions
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    targets: list[tuple[str, str]] = []
    if args.all:
        return _import_all_transcripts(home, cfg, store)
    if args.latest:
        rows = list_sessions(store, cfg, client=CLIENT_CLAUDE_CODE, limit=5)
        if not rows:
            raise SystemExit("aucune session claude-code enregistree")
        targets = [(rows[0]["client"], rows[0]["session_key"])]
    elif args.session:
        targets = [_resolve_session(store, args.session, CLIENT_CLAUDE_CODE)]
    else:
        raise SystemExit("precisez --session <id>, --latest ou --all")
    from agentwatch.collector import follow as F
    lock = F.FollowLock(str(home))
    if not lock.acquire():
        _err("le collecteur AgentWatch lit deja les transcripts (verrou tenu) : il importe cette session lui-meme ; pour "
             f"une relecture complete, `{command('stop')}` puis relancer cette commande")
        return 3
    try:
        return _import_targets(store, cfg, targets)
    finally:
        lock.release()


def _import_targets(store: Any, cfg: dict[str, Any], targets: list[tuple[str, str]]) -> int:
    failures = 0
    for client, skey in targets:
        s = _import_transcripts(store, cfg, client, skey)
        if s["transcript"]:
            token_text = f"{s['total_tokens']} tokens" if s['total_tokens'] is not None else "total de tokens non releve"
            if s['total_tokens'] is None and s.get('observed_tokens') is not None:
                token_text += f" (somme partielle : {s['observed_tokens']})"
            _out(f"{client}/{skey} : {s['requests']} requetes API, {token_text} ; usage attribue a {s['calls_matched']} appel(s), "
                 f"{s['calls_without_hook_events']} appel(s) du transcript sans evenement de hook ; {s['subagent_transcripts']} transcript(s) "
                 f"de sous-agent ; {s['written']} observation(s) ecrite(s), {s['skipped']} deja presente(s)")
        else:
            failures += 1
        for w in s["warnings"]:
            _err(f"  ! {client}/{skey} : {w}")
    _out(f"import termine : {len(targets) - failures}/{len(targets)} session(s) avec transcript lu ; rien d'autre que des nombres et des "
         "identifiants n'a ete extrait")
    return 0 if failures == 0 else 1


def _import_all_transcripts(home: Path, cfg: dict[str, Any], store: Any) -> int:
    from agentwatch.collector import follow as F
    lock = F.FollowLock(str(home))
    if not lock.acquire():
        _err("le collecteur AgentWatch lit deja les transcripts (verrou tenu) : rien n'est lance ; voir `agentwatch doctor`")
        return 3
    last = [0.0]

    def progress(st: dict[str, Any]) -> None:
        if time.monotonic() - last[0] >= 2 or st["sessions_done"] == st["sessions_total"]:
            last[0] = time.monotonic()
            _err(f"  {st['sessions_done']}/{st['sessions_total']} session(s), {st['events_written']} evenement(s)")

    try:
        out = _import_claude(home, cfg, store, None, progress)
    finally:
        lock.release()
    _out(f"transcripts Claude Code : {out['files_checked']} fichier(s) examine(s), {out['files_read']} lu(s), "
         f"{out['events_written']} evenement(s) importe(s), {len(out['errors'])} erreur(s) ; incremental, "
         "les fichiers inchanges ne sont pas rouverts")
    for e in out["errors"][:5]:
        _err(f"  ! {e}")
    return 0 if not out["errors"] else 1


def cmd_import_rollouts(args: argparse.Namespace) -> int:
    """Lire les rollouts Codex (lecture seule, incrementale, priorite d'arriere-plan) ; --follow pour suivre en direct."""
    from agentwatch.collector.store import EventStore
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    days = None if args.all else (args.days if args.days is not None else float(_rollouts_cfg(cfg).get("days", 7) or 0) or None)

    from agentwatch.collector.rollouts import LiveDigest
    digest = LiveDigest(str(home))

    def once() -> dict[str, Any]:
        return _import_rollouts(home, cfg, store, days=days if days is not None else 0, thread=args.thread, sink=digest.feed)

    def show(out: dict[str, Any], stamp: bool) -> None:
        prefix = time.strftime("%H:%M:%S ") if stamp else ""
        sess = " ; ".join(f"{sid[:13]} : {s['threads']} fil(s), {s['events']} evenement(s)" for sid, s in out["sessions"].items())
        _out(f"{prefix}rollouts Codex : {out['files']} fichier(s) lu(s), {out['lines']} ligne(s), {out['events']} evenement(s), "
             f"{round(out['bytes'] / 1e6, 1)} Mo" + (f" ; {sess}" if sess else ""))
        _warn_zstd(out)
        for e in out["errors"]:
            _err(f"  ! {e}")

    from agentwatch.collector import follow as F
    if getattr(args, "stop_follow", False):
        return _stop_follow(home, args.reason or "demande de l'operateur")
    lock = F.FollowLock(str(home), "follow" if args.follow else "oneshot")
    if not lock.acquire():
        # * Un collecteur tient deja le verrou (suivi continu) : ni second suivi, ni import concurrent du meme etat.
        st = F.describe(str(home))
        who = (f"le suivi continu lit deja les rollouts (pid {st.get('pid')}, demarre {st.get('started')}, dernier passage "
               f"{st.get('last_tick')})" if st.get("pid") else "un autre import AgentWatch lit deja les rollouts")
        _err(f"{who} : rien n'est lance, un seul collecteur a la fois. Etat : {st['status_file']} ; journal : {st['log']}")
        return 3
    try:
        if not args.follow:
            out = once()
            show(out, False)
            _out("rien d'autre que des nombres, des identifiants et des empreintes n'a ete extrait ; les rollouts ne sont jamais modifies")
            return 0 if not out["errors"] else 1
        return _follow(home, args, once, show, digest)
    finally:
        lock.release()


def cmd_reimport(args: argparse.Namespace) -> int:
    """Relire les sessions importees par une version precedente des lecteurs : leurs segments d'import sont deplaces
    (jamais supprimes) puis leurs fichiers relus depuis le debut (voir collector/reimport.py)."""
    from agentwatch.collector import reimport as RI
    from agentwatch.collector.store import EventStore
    home = home_dir(args.home)
    cfg = load_config(home)
    store = EventStore(home, cfg)
    clients = [args.client] if args.client else [CLIENT_CODEX, CLIENT_CLAUDE_CODE]
    from agentwatch.collector import follow as F
    lock = F.FollowLock(str(home))
    if not args.dry_run and not lock.acquire():
        _err("le collecteur AgentWatch tourne (verrou tenu) : rien n'est relu ; "
             f"`{command('stop')}`, puis relancer cette commande")
        return 3
    try:
        plans: dict[str, dict[str, Any]] = {}
        if CLIENT_CODEX in clients:
            plans[CLIENT_CODEX] = RI.plan_codex(home, cfg, args.session)
        if CLIENT_CLAUDE_CODE in clients:
            plans[CLIENT_CLAUDE_CODE] = RI.plan_claude(home, cfg, args.session)
        todo = 0
        for client, plan in plans.items():
            units = plan["units"]
            n = sum(len(u["sessions"]) for u in units)
            todo += n
            groups = sum(1 for u in units if len(u["sessions"]) > 1)
            busy = sum(1 for u in units if u["pending"])
            _out(f"{client} : {n} session(s) a relire, {sum(len(u['paths']) for u in units)} fichier(s)"
                 + (f", dont {groups} groupe(s) de reprises relu(s) ensemble" if groups else "")
                 + (f", dont {busy} relecture(s) a terminer" if busy else ""))
            _kept_lines(plan["kept"])
            for note in plan.get("notes") or ():
                _out(f"  {note}")         # * dossier source absent : rien n'est relu, rien n'est garde
            if args.dry_run:
                for u in units:
                    _out(f"  {', '.join(u['sessions'])} : {len(u['paths'])} fichier(s)"
                         + (" (relecture commencee)" if u["pending"] else ""))
        if args.dry_run:
            _out("rien n'a ete change (--dry-run)")
            return 0
        if not todo:
            refused = False
            for client, plan in plans.items():
                if plan["kept"]:
                    (RI.mark_codex if client == CLIENT_CODEX else RI.mark_claude)(home, plan)    # * gardees : comptees
                    _err_lines(plan.get("errors"))  # * annulation d'une relecture refusee : retentee au prochain passage
                    refused |= bool(plan.get("errors"))
            # * meme regle que le chemin avec relecture : ce qui reste a relire (hors filtre --session compris), annulation
            #   refusee comprise (relecture encore commencee)
            left = _reader_notice(home, args.client, RI.counts_from_states(home, tuple(clients)))
            _out(f"reste : {left}" if left else "aucune session a relire")
            return 1 if refused else 0
        failures = 0
        last = [0.0]

        def tick(msg: str) -> None:
            if time.monotonic() - last[0] >= 2:
                last[0] = time.monotonic()
                _err(f"  {msg}")

        if CLIENT_CODEX in plans:
            plan = plans[CLIENT_CODEX]
            RI.mark_codex(home, plan)
            _err_lines(plan.get("errors"))
            failures += bool(plan.get("errors"))
            seen = {"files": 0, "events": 0}

            def sink(_summ: dict[str, Any], events: list[Any]) -> None:
                seen["files"] += 1
                seen["events"] += len(events)
                tick(f"codex : {seen['events']} evenement(s) ecrit(s)")

            if plan["units"]:
                out = RI.run_codex(store, cfg, plan, sink)
                late, left = RI.after_run(home, CLIENT_CODEX, plan)
                _out(f"codex : {len(plan['units']) - len(late) - len(left)} session(s) relue(s), {out['files']} "
                     f"fichier(s) lu(s), {out['events']} evenement(s) ; anciens segments gardes dans "
                     f"{RI.retired_root(home, CLIENT_CODEX)}")
                _not_reread_lines(late, left)
                _err_lines(out["errors"])
                failures += bool(out["errors"])
        if CLIENT_CLAUDE_CODE in plans:
            plan = plans[CLIENT_CLAUDE_CODE]
            RI.mark_claude(home, plan)
            _kept_lines(plan.get("late_kept") or ())     # * transcript efface pendant la phase Codex : groupe garde
            _err_lines(plan.get("errors"))
            failures += bool(plan.get("errors"))

            def progress(st: dict[str, Any]) -> None:
                tick(f"claude-code : {st['sessions_done']}/{st['sessions_total']} session(s), "
                     f"{st['events_written']} evenement(s)")

            if plan["units"]:
                res = RI.run_claude(store, cfg, plan, progress)
                late, left = RI.after_run(home, CLIENT_CLAUDE_CODE, plan)
                _out(f"claude-code : {sum(len(u['sessions']) for u in plan['units']) - len(late) - len(left)} "
                     f"session(s) relue(s), {res['files_read']} fichier(s) lu(s), {res['events_written']} "
                     f"evenement(s) ; anciens segments gardes dans {RI.retired_root(home, CLIENT_CLAUDE_CODE)}")
                _not_reread_lines(late, left)
                _err_lines(res["errors"])
                failures += bool(res["errors"])
    except KeyboardInterrupt:
        _err(f"relecture interrompue : relancer `{command('reimport')}` (ou le collecteur) la termine ; les anciens "
             "segments deja deplaces restent sous import/retired-sessions")
        return 130
    finally:
        if not args.dry_run:
            lock.release()
    left = _reader_notice(home, args.client, RI.counts_from_states(home, tuple(clients)))
    _out(f"reste : {left}" if left else "plus aucune session a relire")
    return 0 if not failures else 1


def _kept_lines(kept: Any) -> None:
    """Sessions gardees telles quelles par `reimport`, une ligne par groupe."""
    for k in kept:
        _out(f"  garde(e)s telle(s) quelle(s) ({k['reason']}) : " + ", ".join(k["sessions"])
             + (f" [{', '.join(k['files'])}]" if k["files"] else ""))


def _err_lines(errors: Any) -> None:
    """Erreurs d'un passage de `reimport`, chacune une fois (une meme cause revient par fichier ou par session)."""
    for e in list(dict.fromkeys(errors or ()))[:5]:
        _err(f"  ! {e}")


def _not_reread_lines(late: list[str], left: list[str]) -> None:
    """Sessions prevues mais pas relues (`reimport.after_run`) : relecture annulee en route, anciennes donnees remises
    (gardees telles quelles) ; ou relecture pas finie (cause sur la sortie d'erreur), reprise au prochain passage."""
    if late:
        _out("  garde(e)s telle(s) quelle(s) (fichier source disparu ou illisible pendant la relecture) : "
             + ", ".join(late))
    if left:
        _out(f"  relecture pas terminee, reprise par le prochain `{command('reimport')}` : " + ", ".join(left))


def _warn_zstd(out: dict[str, Any]) -> None:
    if out.get("skipped_zstd"):
        from agentwatch.collector import rollout_io as RIO
        _err(f"  ! {out['skipped_zstd']} rollout(s) .zst non lu(s) : {RIO.zstd_support()[1]}")


def _stop_follow(home: Path, reason: str, timeout: float = 90.0) -> int:
    """Demande au collecteur (ou au suivi `import-rollouts --follow`) de s'arreter apres son passage en cours, et
    attend qu'il ait rendu le verrou. 0 : arrete (ou deja arrete, ou seul un import ponctuel tient le verrou) ; 4 :
    toujours en marche apres le delai (la demande reste posee : il s'arretera a la fin de son passage), ou verrou
    illisible."""
    from agentwatch.collector import daemon as D
    from agentwatch.collector import follow as F
    st = D.collector_status(home)
    if st["state"] == "unknown":
        _err(f"collecteur : {st['detail_fr']}")
        return 4
    if not st["running"]:
        _out("suivi continu : deja arrete, rien a faire")
        return 0
    if st["state"] == "busy":
        # * Verrou tenu par un import ponctuel (rattrapage avant un rapport, collect --once...) : il ne lit pas les
        #   demandes d'arret et se termine seul.
        _out("collecteur : aucun en marche ; un import ponctuel AgentWatch est en cours et se termine seul")
        return 0
    F.request_stop(str(home), reason)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not F.is_running(str(home)):
            F.clear_stop(str(home))      # * deja retiree par le collecteur ; jamais laissee derriere soi
            stopped = (D.collector_status(home).get("stopped") or F.read_status(str(home)).get("stopped") or {})
            _out(f"suivi continu : arrete ({stopped.get('reason') or 'arret non consigne'})")
            return 0
        time.sleep(0.5)
    # * La demande reste posee : le collecteur la lit a la fin de son passage en cours (un premier passage peut durer).
    _err(f"collecteur : toujours en marche apres {timeout:g} s (pid {st.get('pid') or 'inconnu'}) ; l'arret est demande, "
         "il s'arretera a la fin de son passage en cours (sinon : Ctrl+C dans sa fenetre, ou arreter ce processus)")
    return 4


def _follow(home: Path, args: argparse.Namespace, once: Any, show: Any, digest: Any) -> int:
    """Boucle du suivi continu : etat reecrit a chaque cycle, journal date, arret propre consigne."""
    from agentwatch import __version__
    from agentwatch.collector import follow as F
    interval = max(2.0, float(args.interval))
    status: dict[str, Any] = {"pid": os.getpid(), "started": F.now_iso(), "interval_s": interval, "cycles": 0,
                              "repo": str(Path(__file__).resolve().parent.parent), "version": __version__,
                              "thread": args.thread, "last_import": None, "errors": [], "stopped": None}

    def cycle() -> None:
        out = once()
        status["cycles"] += 1
        status["last_tick"], status["last_tick_epoch"] = F.now_iso(), time.time()
        if out["events"]:
            status["last_import"] = {"time": status["last_tick"], "files": out["files"], "events": out["events"]}
        if digest.active():
            line = digest.line()
            _out(time.strftime("%H:%M:%S ") + line)
            F.append_log(str(home), line)
            if status["cycles"] == 1:
                _warn_zstd(out)
        elif status["cycles"] == 1:
            show(out, True)
        for e in out["errors"]:
            _err(f"  ! {e}")
            F.append_log(str(home), f"! {e}")
            status["errors"] = ([{"time": status["last_tick"], "error": str(e)[:300]}] + status["errors"])[:20]
        digest.reset()
        F.write_status(str(home), status)

    F.clear_stop(str(home))          # * une demande restee d'un suivi precedent ne doit pas arreter celui-ci
    # * Etat ecrit avant le premier passage (qui peut durer) : doctor et `stop` voient ce suivi des son demarrage.
    status["started_epoch"] = time.time()
    try:
        F.write_status(str(home), status)
    except OSError:
        pass
    F.append_log(str(home), f"suivi demarre (pid {os.getpid()}, toutes les {interval:g} s, depot {status['repo']}, AgentWatch {__version__})")
    reason = "interruption clavier"
    try:
        while True:
            cycle()
            waited = 0.0
            while waited < interval:                     # * la demande d'arret est lue entre deux cycles, a la seconde
                asked = F.stop_requested(str(home))
                if asked is not None:
                    reason = f"arret demande : {asked.get('reason') or 'sans motif'}"
                    F.clear_stop(str(home))
                    return 0
                step = min(1.0, interval - waited)
                time.sleep(step)
                waited += step
    except KeyboardInterrupt:
        return 0
    except BaseException as exc:      # noqa: BLE001 - la cause de l'arret doit etre dans le journal, puis relancee
        reason = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        status["stopped"] = {"time": F.now_iso(), "reason": reason}
        F.append_log(str(home), f"suivi arrete : {reason}")
        try:
            F.write_status(str(home), status)
        except OSError:
            pass


def cmd_agenttrail(args: argparse.Namespace) -> int:
    from agentwatch.connectors.agenttrail import run_bridge
    return run_bridge(args, home_dir(args.home), _out, _err)


def cmd_start(args: argparse.Namespace) -> int:
    """Collecteur continu + console locale (127.0.0.1) + navigateur : la commande par defaut."""
    from agentwatch.collector import rollout_io as RIO
    from agentwatch.console.server import run_console
    home = home_dir(args.home)
    cfg = load_config(home)
    for w in cfg["_config_warnings"]:
        _err(f"! {w}")
    collect = not getattr(args, "no_collector", False)
    if collect:
        ok, detail = RIO.zstd_support()
        if not ok:
            _err(f"! {detail}")
    notice = _history_notice(home) if collect else None
    return run_console(home=home, port=args.port, open_browser=not getattr(args, "no_browser", False),
                       with_collector=collect, cfg=cfg, notice=notice, no_collector=not collect)


def _history_notice(home: Path) -> str | None:
    """Message du premier lancement (ou de la reprise d'une premiere lecture interrompue) : tout l'historique n'a encore
    jamais ete lu en entier. Les lectures avant un rapport, bornees a quelques jours, ne comptent pas."""
    from agentwatch.collector import daemon as D
    try:
        if D.history_read(home):
            return None
        resumed = (home / "import" / "collector.json").is_file()
    except OSError:
        return None
    what = ("Reprise de la premiere lecture : le collecteur termine de lire l'historique" if resumed else
            "Premier lancement : le collecteur lit tout l'historique")
    return (f"{what} de Claude Code et de Codex en arriere-plan (quelques minutes) ; la console est utilisable pendant "
            "ce temps (page Sante : avancement).")


def cmd_stop(args: argparse.Namespace) -> int:
    """Arrete la console de ce dossier (et son collecteur), puis un collecteur lance a part (`agentwatch collect`).
    0 : arrete, ou rien ne tournait ; 4 : toujours en marche apres le delai."""
    from agentwatch.collector import follow as F
    from agentwatch.console import server as SV
    home = home_dir(args.home)
    did = False
    # * Une console occupee (analyse en cours) peut tarder a repondre : tant qu'elle tient son verrou, on la cherche.
    other = SV.find_console(home, args.port, wait_s=STOP_FIND_S)
    if other:
        port = other["port"]
        if not _ask_console_stop(home, port):
            _err(f"la console (http://127.0.0.1:{port}/, processus {other.get('pid')}) ne repond pas a la demande "
                 "d'arret : Ctrl+C dans sa fenetre, ou arreter ce processus")
            return 4
        # * Arretee quand elle a rendu son dossier : apres la fin de ses analyses en cours, pas a la fermeture du port.
        #   Une console relancee entre-temps (`start` qui attendait) tient le dossier a son tour : seule celle-ci compte.
        mine = (SV.read_instance(home) or {}).get("pid") == other.get("pid")
        deadline, told = time.time() + STOP_CONSOLE_S, False
        while SV.console_held(home):
            if mine and (SV.read_instance(home) or {}).get("pid") != other.get("pid"):
                break
            if time.time() >= deadline:
                _err(f"la console (http://127.0.0.1:{port}/, processus {other.get('pid')}) tourne toujours apres "
                     f"{STOP_CONSOLE_S:g} s : Ctrl+C dans sa fenetre, ou arreter ce processus")
                return 4
            if not told and time.time() >= deadline - STOP_CONSOLE_S + 2:
                _out("arret de la console : fin des analyses en cours...")
                told = True
            time.sleep(0.3)
        _out(f"console arretee (http://127.0.0.1:{port}/)")
        did = True
    elif SV.console_held(home):
        inst = SV.read_instance(home) or {}
        _err(f"une console AgentWatch tient {home / 'console'} (processus {inst.get('pid') or 'inconnu'}) mais ne "
             f"repond pas depuis {STOP_FIND_S:g} s : Ctrl+C dans sa fenetre, ou arreter ce processus")
        return 4
    if F.is_running(str(home)):
        code = _stop_follow(home, "agentwatch stop", timeout=30)
        if code:
            return code
        did = True
    if not did:
        _out(f"rien a arreter : aucune console ni collecteur AgentWatch en marche pour {home}")
    return 0


def _ask_console_stop(home: Path, port: int) -> bool:
    """Demande d'arret a la console, retentee tant qu'elle tient son dossier (occupee, elle peut tarder a repondre).
    Vrai aussi si elle s'arrete deja (une demande precedente arrivee malgre un delai depasse)."""
    from agentwatch.console import server as SV
    deadline = time.time() + STOP_FIND_S
    while True:
        if SV.request_shutdown(port):
            return True
        if not SV.console_held(home) or SV.port_free(port):
            return True          # * partie, ou port deja ferme : elle finit son arret (verifie ensuite)
        if time.time() >= deadline:
            return False
        time.sleep(0.5)


def cmd_collect(args: argparse.Namespace) -> int:
    """Collecteur seul, au premier plan : continu (Ctrl+C pour arreter), un passage (--once) ou tout l'historique
    maintenant (--backfill)."""
    from agentwatch.collector import daemon as D
    from agentwatch.collector import rollout_io as RIO
    home = home_dir(args.home)
    cfg = load_config(home)
    collector = D.Collector(home, cfg)
    if args.once or args.backfill:
        last = [0.0]

        def progress(st: dict[str, Any]) -> None:
            if st.get("source") == "pass" and time.monotonic() - last[0] >= 2:
                last[0] = time.monotonic()
                _err(f"  passage {st['passes']} : {st['files_read']} fichier(s) lu(s), {st['events_written']} "
                     f"evenement(s), reste {st['pending']}")

        res = collector.backfill(progress) if args.backfill else collector.run_once()
        if res.get("busy"):
            _err(f"un autre collecteur AgentWatch tourne deja : rien n'est lance ({D.collector_status(home)['detail_fr']})")
            return 3
        skipped = 0
        for src in collector.sources:
            s = res.get(src) or {}
            skipped += int(s.get("skipped_zstd") or 0)
            _out(f"{src} : {s.get('files_read', 0)} fichier(s) lu(s), {s.get('events_written', 0)} evenement(s) ecrit(s)"
                 + (f", {len(s['errors'])} erreur(s)" if isinstance(s.get("errors"), list) and s["errors"] else "")
                 + (f", {s['skipped_zstd']} rollout(s) .zst non lu(s)" if s.get("skipped_zstd") else ""))
        if skipped:
            _err(f"! {RIO.zstd_support()[1]}")
        if args.backfill:
            done = "termine" if res.get("complete") else f"interrompu : {res.get('reason')}"
            if res.get("complete") and skipped:
                done = "termine sans les rollouts .zst (voir agentwatch doctor)"
            _out(f"rattrapage {done} en {res.get('duration_ms', 0) / 1000:.0f} s")
        return 0
    for w in cfg["_config_warnings"]:
        _err(f"! {w}")
    ok, detail = RIO.zstd_support()
    if not ok and "codex" in collector.sources:
        _err(f"! {detail}")
    _out(f"Collecteur AgentWatch : {home} (Ctrl+C pour arreter)")
    return D.run_follow(home, cfg, 2.0, _out, _err)


def cmd_console(args: argparse.Namespace) -> int:
    """Ancien nom de `start` (--state-dir et --project-dir sont acceptes, sans effet)."""
    return cmd_start(args)


def cmd_self_test(args: argparse.Namespace) -> int:
    from agentwatch.selftest import run_selftest
    ok, lines = run_selftest(runs=args.runs)
    for line in lines:
        _out(line)
    _out("self-test : " + ("OK" if ok else "ECHEC"))
    return 0 if ok else 1


def cmd_bench(args: argparse.Namespace) -> int:
    import tempfile
    from agentwatch.selftest import hook_subprocess_check
    with tempfile.TemporaryDirectory(prefix="agentwatch-bench-") as tmp:
        res = hook_subprocess_check(Path(tmp), runs=args.runs)
    _out(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


_INFO_DIAGNOSTICS = {"rollout_page_session_retired": "Sessions fantomes retirees (pages de fil Codex relues sous leur fil, "
                                                     "dossiers deplaces sous import/retired-sessions, rien de perdu)"}


def cmd_doctor(args: argparse.Namespace) -> int:
    from agentwatch.collector import privacy as P
    from agentwatch.collector.store import EventStore
    from agentwatch.installer import claude_code as IC
    from agentwatch.installer import codex as IX
    from agentwatch.installer import common as C
    home = home_dir(args.home)
    cfg = load_config(home)
    _out(f"AgentWatch {__version__} - diagnostic")
    _out(f"- Python : {sys.version.split()[0]} ({sys.executable}) ; plateforme {sys.platform}")
    not_dir = home.exists() and not home.is_dir()
    _out(f"- Dossier de donnees : {home} ("
         + ("existe mais n'est pas un dossier : rien ne peut y etre enregistre" if not_dir else
            "present" if home.is_dir() else "absent, sera cree") + ")")
    if _under_appdata(home):
        _out("    ! ce dossier est sous AppData : une application de bureau empaquetee (MSIX, ex. Claude) redirige ses "
             "ecritures AppData vers un dossier prive, donc les hooks et votre terminal ne verraient pas les memes fichiers. "
             "Choisissez un dossier hors AppData (defaut : ~/.agentwatch).")
    _out(f"- Config : {cfg['_config_path']}" + (" ; avertissements : " + "; ".join(cfg["_config_warnings"]) if cfg["_config_warnings"] else ""))
    key_ok = (home / P.KEY_DIRNAME / P.KEY_FILENAME).is_file()
    _out(f"- Cle HMAC locale : {'presente' if key_ok else 'absente (creee au premier evenement)'}")
    entry = C.hook_entry_path()
    _out(f"- Point d'entree des hooks : {entry} ({'ok' if entry.is_file() else 'INTROUVABLE'})")
    from agentwatch.reports import rich_view
    if rich_view.rich_available():
        _out(f"- Affichage Rich (optionnel) : disponible pour cet interpreteur (rich {rich_view.rich_version() or 'version inconnue'})")
    else:
        _out(f"- Affichage Rich (optionnel) : absent pour cet interpreteur ; installer avec : {rich_view.install_command()}")
    # * doctor ne cree rien : le test d'ecriture ne se fait que si le dossier existe deja.
    issues: list[str] = []
    if not_dir:
        issues.append(f"{home} n'est pas un dossier : rien ne peut etre enregistre (choisir un autre --home)")
    if home.is_dir():
        try:
            probe = home / f".probe-{os.getpid()}"
            probe.write_text("x", encoding="utf-8")
            probe.unlink()
            _out("- Ecriture dans le dossier de donnees : ok")
        except OSError as exc:
            _out(f"- Ecriture dans le dossier de donnees : ECHEC ({exc})")
            issues.append(f"dossier de donnees non inscriptible ({home}) : rien ne peut etre enregistre ; verifier ses droits")
    else:
        _out("- Ecriture dans le dossier de donnees : non testee (dossier cree par `configure --apply` ou au premier evenement)")
    store = EventStore(home, cfg)
    st = store.stats()
    _out(f"- Stockage : {st['sessions']} session(s), {st['spool_files']} fichier(s) spool, {st['segment_files']} segment(s), {st['bytes']} octets")
    if st.get("diagnostics_dropped"):
        _out(f"    {st['diagnostics_dropped']} incident(s) plus ancien(s) supprime(s) par rotation (max_diagnostics_files)")
    from agentwatch.collector import daemon as D
    from agentwatch.collector import rollout_io as RIO
    zst_ok, zst_detail = RIO.zstd_support()
    _out(f"- Rollouts Codex compresses (.jsonl.zst) : {'lisibles' if zst_ok else 'ILLISIBLES'} ({zst_detail})")
    try:
        cst = D.collector_status(home)
        _out(f"- Collecteur continu : {cst['state']} ; {cst['detail_fr']}")
        unread = _unfinished_backfill(home, cst)
        if unread:
            _out(f"    ! {unread}")
            issues.append(unread)
    except OSError as exc:
        _out(f"- Collecteur continu : etat illisible ({exc})")
    diags = store.read_diagnostics()
    # * Nettoyage attendu, pas une perte : une page de fil Codex lue par une version anterieure comme une session a part
    #   est relue sous son fil et sa session fantome deplacee (jamais supprimee).
    info = {d.get("kind"): 0 for d in diags if d.get("kind") in _INFO_DIAGNOSTICS}
    for d in diags:
        if d.get("kind") in info:
            info[d["kind"]] += 1
    losses = [d for d in diags if d.get("kind") not in info]
    if losses:
        kinds: dict[str, int] = {}
        for d in losses:
            kinds[d.get("kind", "?")] = kinds.get(d.get("kind", "?"), 0) + 1
        _out(f"- Incidents de collecte (pertes comptees, {len(losses)} plus recents) : {kinds}")
    else:
        _out("- Incidents de collecte : aucun")
    for kind, n in info.items():
        _out(f"- {_INFO_DIAGNOSTICS[kind]} : {n}")
    trust_alerts: list[dict[str, Any]] = []
    rstate: dict[str, Any] | None = None
    for client in SUPPORTED_CLIENTS:
        version, exe = _client_version(client, cfg)
        _out(f"- {client} : " + (f"version {version or 'inconnue'} ({exe})" if exe else "executable introuvable"))
        meta = _read_install_meta(home, client)
        if meta:
            _out(f"    configure le {meta.get('configured_at')} dans {meta.get('config_path')} (version alors : {meta.get('client_version')})")
            from agentwatch.collector.health import installed_elsewhere
            elsewhere = installed_elsewhere(home, meta)
            if elsewhere:
                _out(f"    {elsewhere}")
        if client == CLIENT_CLAUDE_CODE:
            for scope in ("user", "project", "local"):
                p = IC.settings_path(scope)
                try:
                    obj, _ = C.read_json_file(p)
                except ValueError as exc:
                    _out(f"    {scope}: {p} : JSON invalide ({exc})")
                    continue
                s = IC.status(obj, client_version=version)
                if s["installed_events"] or p.is_file() and scope == "user":
                    state = ("complets" if s["complete"] else
                             "d'une version precedente : relancer configure --apply" if s.get("outdated") else
                             "partiels " + str(s["missing_events"]) if s["installed_events"] else "absents (optionnels : "
                             "les transcripts suffisent)")
                    _out(f"    {scope}: {p} : hooks AgentWatch {state}"
                         + (f" ; en arriere-plan : {len(s['async_events'])} evenement(s)" if s.get("async_events") else "")
                         + f" ; groupes etrangers preserves : {sum(s['foreign_groups'].values())}"
                         + (" ; disableAllHooks=true !" if s["disable_all_hooks"] else ""))
        else:
            toml = IX.config_toml_status()
            _out(f"    config.toml : {'present' if toml['exists'] else 'absent'} ; features.hooks={toml['features_hooks']} (None = defaut actif) ; hooks inline : {toml['inline_hooks_events'] or 'aucun'}")
            codex_hooks_present = False
            for scope in ("user", "project"):
                p = IX.hooks_path(scope)
                try:
                    obj, _ = C.read_json_file(p)
                except ValueError as exc:
                    _out(f"    {scope}: {p} : JSON invalide ({exc})")
                    continue
                s = IX.status(obj)
                codex_hooks_present = codex_hooks_present or bool(s["installed_events"])
                if s["installed_events"] or p.is_file():
                    _out(f"    {scope}: {p} : hooks AgentWatch {'complets dans le fichier' if s['complete'] else ('partiels ' + str(s['missing_events']) if s['installed_events'] else 'absents')}"
                         f" ; groupes etrangers preserves : {sum(s['foreign_groups'].values())}")
            # * Un fichier complet ne prouve rien : seul Codex sait si l'utilisateur a approuve chaque hook. Mais la sonde
            #   LANCE un processus Codex (`codex app-server`) : jamais par defaut, seulement sur demande explicite
            #   (--codex-trust ou health.codex_trust_probe = true), et seulement si des hooks AgentWatch sont installes.
            probe_on = bool(getattr(args, "codex_trust", False)) or (isinstance(cfg.get("health"), dict)
                                                                   and cfg["health"].get("codex_trust_probe") is True)
            if not codex_hooks_present:
                _out("    aucun hook AgentWatch installe pour Codex : collecte par la lecture passive des rollouts ; "
                     "Codex n'est jamais lance par AgentWatch")
            elif exe and meta and probe_on and not args.no_codex_trust:
                from agentwatch.installer import codex_trust as XT
                cwds = [os.getcwd()]
                if meta.get("scope") == "project" and isinstance(meta.get("config_path"), str):
                    proj = str(Path(meta["config_path"]).parent.parent)
                    if proj not in cwds:
                        cwds.append(proj)
                result = XT.probe([exe], cwds, cwd=os.getcwd())
                for line in XT.format_lines(result):
                    _out(f"    {line}")
                    if line.startswith("! Codex n'executera"):
                        msg = line[2:]
                        if _rollouts_cfg(cfg).get("auto_import", True):
                            msg += " ; sans hooks, la lecture des rollouts couvre deja Codex (voir la ligne rollouts)"
                        trust_alerts.append({"client": CLIENT_CODEX, "code": "hooks_untrusted", "level": "warn", "message": msg})
                if not result.get("ok"):
                    _out("    rappel : Codex n'execute un hook qu'apres que vous l'avez approuve via la commande /hooks (confiance par empreinte).")
            else:
                _out("    rappel : Codex n'execute un hook qu'apres que vous l'avez approuve via la commande /hooks (confiance par empreinte) ; "
                     "etat de confiance non verifie" + (" (--no-codex-trust)" if args.no_codex_trust else
                                                         " (la sonde lance codex app-server : --codex-trust pour l'autoriser)"))
            # * Collecte sans hooks : lecture passive des rollouts (collector/rollouts.py).
            from agentwatch.collector import rollouts as R
            rstate = R.load_state(str(home))
            tracked = rstate.get("files") or {}
            roots = {((st or {}).get("meta") or {}).get("root_id") for st in tracked.values()} - {None}
            _out(f"    rollouts : lecture passive par le collecteur (agentwatch start){' et avant sessions, report et trends' if _rollouts_cfg(cfg).get('auto_import', True) else ''}"
                 f" (lecture seule, sans hooks, sans effet sur Codex) ; {len(tracked)} fichier(s) suivi(s), {len(roots)} session(s) Codex importee(s)")
            lr, li = rstate.get("last_run") or {}, rstate.get("last_import") or {}
            if lr:
                # * Trace ecrite par un passage qui a trouve des lignes nouvelles : sans ecriture de Codex, les passages
                #   (toutes les 30 s en suivi) ne reecrivent pas l'etat. Le retard de lecture ci-dessous dit si rien n'attend.
                _out(f"    derniere lecture du collecteur : {lr.get('time')} ; {lr.get('files_checked')} rollout(s) examine(s), "
                     f"{lr.get('files_read')} lu(s), {lr.get('events')} evenement(s), {lr.get('errors')} erreur(s)"
                     + (f", {lr['skipped_zstd']} .zst ignore(s) faute de decompresseur" if lr.get("skipped_zstd") else "")
                     + (f" ; dernier import d'evenements : {li.get('time')} ({li.get('events')} evenement(s))" if li else ""))
            for line in _rollout_state_lines(cfg, rstate):
                _out(f"    {line}")
            for line in _follow_state_lines(home):
                _out(f"    {line}")
            for e in (rstate.get("errors") or [])[:3]:
                _out(f"    ! erreur de collecte du {e.get('time')} : {e.get('error')}")
    from agentwatch.collector.health import collection_status
    try:
        rows = collection_status(home, cfg, store, write=False)      # * doctor n'ecrit rien, pas meme un cache
    except Exception as exc:  # noqa: BLE001 - un diagnostic ne doit pas s'arreter
        rows = []
        _out(f"- Collecte par client : verification impossible ({exc})")
    if rows:
        _out("- Collecte par client :")
        for r in rows:
            _out(f"    {r['client']} : {r['state']} ({r.get('source') or '?'}) ; {r['detail_fr']}"
                 + (f" ; correction : {r['fix_fr']}" if r.get("fix_fr") else ""))
    health = trust_alerts + _health(home, cfg, store, write=False)
    # * Resume = tout ce qui est signale plus haut : alertes de sante, lignes par client pas ok (sans alerte deja
    #   ecrite pour ce client), historique interrompu, dossier inutilisable.
    issues += [f"{h['client']} : {h['message']}" for h in health]
    warned = {h["client"] for h in health}
    issues += [f"{r['client']} ({r['state']}) : {r['detail_fr']}" + (f" ; correction : {r['fix_fr']}" if r.get("fix_fr") else "")
               for r in rows if r.get("state") != "ok" and r["client"] not in warned]
    if issues:
        _out("- Sante de la collecte : a corriger" + (" (panne silencieuse)" if health else "") + " :")
        for line in issues:
            _out(f"    ! {line}")
    else:
        # * Ne pas dire « hooks presents » pour un client qui n'en a pas : Codex est lu dans ses rollouts, sans hook.
        _out("- Sante de la collecte : rien a signaler (interpreteur et point d'entree en place ; pour chaque client, la voie "
             "de collecte decrite ci-dessus, hooks ou lecture des rollouts, est en place ; aucun silence apres une activite "
             "du client)")
    from agentwatch.collector import transcripts as T
    tindex = T.load_index(str(home))
    tlr = tindex.get("last_run") or {}
    _out(f"- Transcripts Claude Code : lecture passive par le collecteur (agentwatch start)"
         + (" et avant sessions, report et trends" if _transcripts_cfg(cfg).get("auto_import", True) else "")
         + f" ; dossier {T.claude_projects_dir(cfg)} ; {len(tindex.get('files') or {})} fichier(s) suivi(s)"
         + (f" ; derniere lecture {tlr.get('time')} ({tlr.get('files_read')} lu(s), {tlr.get('events')} evenement(s), "
            f"{tlr.get('errors')} erreur(s))" if tlr else ""))
    from agentwatch.collector import reimport as RI
    from agentwatch.collector import rollouts as R
    readers = {CLIENT_CODEX: RI.codex_readers(rstate if rstate is not None else R.load_state(str(home))),
               CLIENT_CLAUDE_CODE: RI.claude_readers(tindex)}
    stale = _reader_notice(home, counts={c: RI._counts(r) for c, r in readers.items()})
    if stale:
        _out(f"- Sessions a relire : {stale}")
    kept = sum(len(r["kept"]) for r in readers.values())
    if kept:
        _out(f"- Sessions gardees telles quelles par reimport (fichier source disparu ou illisible) : {kept}")
    probe_on = bool(getattr(args, "codex_trust", False)) or (isinstance(cfg.get("health"), dict)
                                                           and cfg["health"].get("codex_trust_probe") is True)
    _out("Rappel : la collecte lit passivement les transcripts Claude Code et les rollouts Codex (hooks optionnels) et ne "
         "lance aucun client ; doctor et configure lisent `claude --version` ; doctor ne lance `codex app-server` "
         "qu'avec --codex-trust ou health.codex_trust_probe"
         + (" (demande ici)" if probe_on and not args.no_codex_trust else "")
         + " ; le chat de la console lance le client choisi (`codex exec` ou `claude --print`) quand vous lui envoyez "
         "une question ; limites par client : docs/compatibility.md.")
    return 0


def cmd_configure(args: argparse.Namespace) -> int:
    from agentwatch.installer import claude_code as IC
    from agentwatch.installer import codex as IX
    from agentwatch.installer import common as C
    home = home_dir(args.home).resolve()
    if args.apply and not args.remove:
        write_default_config(home)   # * jamais en dry-run : aucune ecriture avant --apply
    python = args.python or C.hook_python_executable()
    entry = C.hook_entry_path()
    if not entry.is_file():
        raise SystemExit(f"point d'entree introuvable : {entry}")
    project_dir = Path(args.project_dir).resolve() if args.project_dir else None
    if args.client == CLIENT_CLAUDE_CODE:
        path = IC.settings_path(args.scope, project_dir)
        current, raw = C.read_json_file(path)
        version = None if args.remove else _client_version(args.client, load_config(home))[0]
        proposed, summary = (IC.plan_uninstall(current) if args.remove else
                             IC.plan_install(current, python, entry, home,
                                             async_hooks=not getattr(args, "blocking_hooks", False), client_version=version))
    else:
        if args.scope == "local":
            raise SystemExit("Codex : scopes disponibles user|project")
        path = IX.hooks_path(args.scope, project_dir)
        current, raw = C.read_json_file(path)
        proposed, summary = (IX.plan_uninstall(current) if args.remove else IX.plan_install(current, python, entry, home, args.posix_python))
    new_text = C.dump_json(proposed)
    diff = C.unified_diff(raw, new_text, path)
    action = "retrait" if args.remove else "installation"
    _out(f"{action} des hooks AgentWatch pour {args.client} ({args.scope}) : {path}")
    _out(f"resume : {summary}")
    if not diff:
        _out("aucun changement necessaire (deja a jour).")
    else:
        _out(diff)
    if not args.apply:
        _out("mode dry-run : rien n'a ete ecrit. Ajoutez --apply pour appliquer (une sauvegarde sera creee).")
        return 0
    if diff:
        bak = C.backup(path)
        C.write_json_atomic(path, proposed)
        _out(f"ecrit : {path}" + (f" (sauvegarde : {bak})" if bak else ""))
    meta_path = _install_meta_path(home, args.client)
    if args.remove:
        if meta_path.is_file():
            meta_path.unlink()
    else:
        version, exe = _client_version(args.client, load_config(home_dir(args.home)))
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps({"client": args.client, "client_version": version, "client_executable": exe,
                                         "configured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                         "config_path": str(path), "scope": args.scope, "python": python,
                                         "hook_entry": str(entry), "home": str(home)}, indent=2), encoding="utf-8")
        if args.client == CLIENT_CODEX:
            _out("Codex : ouvrez Codex et approuvez le hook via /hooks (confiance par empreinte) ; sinon il est ignore.")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    args.remove = True
    args.python = None
    args.posix_python = "python3"
    return cmd_configure(args)


# ---------------------------------------------------------------------------- parseur
MIN_WIDTH = 20


def _width(text: str) -> int:
    """--width : au moins MIN_WIDTH colonnes (0 ou moins ecrivait un rapport vide avec le code 0)."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"nombre entier attendu : {text!r}") from None
    if value < MIN_WIDTH:
        raise argparse.ArgumentTypeError(f"au moins {MIN_WIDTH} colonnes (recu {value})")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agentwatch", description="Observateur local passif pour Claude Code et Codex : ce que chaque agent a fait, "
        "ce que cela a coute, et ce qui peut etre economise. Sans commande : agentwatch start.")
    p.add_argument("--home", help="dossier de donnees (defaut : $AGENTWATCH_HOME ou ~/.agentwatch)")
    p.add_argument("--version", action="version", version=f"agentwatch {__version__}")
    sub = p.add_subparsers(dest="command", metavar="<commande>")

    def console_flags(s: argparse.ArgumentParser) -> None:
        s.add_argument("--port", type=int, default=5330, help="port local de la console (defaut 5330, 127.0.0.1 seulement)")
        s.add_argument("--no-browser", action="store_true", help="ne pas ouvrir le navigateur")
        s.add_argument("--no-collector", action="store_true", help="console seule, sans collecteur continu")

    s = sub.add_parser("start", help="collecteur continu + console sur http://127.0.0.1:5330 (commande par defaut)")
    console_flags(s)
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("collect", help="collecteur seul, au premier plan, sans console (Ctrl+C pour arreter)")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="un seul passage puis arret")
    mode.add_argument("--backfill", action="store_true", help="lire tout l'historique maintenant, avec progression")
    s.set_defaults(func=cmd_collect)

    s = sub.add_parser("stop", help="arreter la console et le collecteur de ce dossier (lances par start ou collect)")
    s.add_argument("--port", type=int, default=5330, help="port de la console si son adresse n'est pas enregistree")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("doctor", help="diagnostic de l'installation et des clients")
    s.add_argument("--codex-trust", action="store_true",
                   help="interroger codex app-server (hooks/list) sur l'approbation des hooks : LANCE un processus Codex")
    s.add_argument("--no-codex-trust", action="store_true",
                   help="ne jamais interroger codex app-server (comportement par defaut, garde pour compatibilite)")
    s.set_defaults(func=cmd_doctor)

    for name, func, help_ in (("configure", cmd_configure, "installer les hooks, optionnels (dry-run par defaut)"),
                              ("uninstall", cmd_uninstall, "retirer uniquement les hooks AgentWatch (dry-run par defaut)")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--client", required=True, choices=SUPPORTED_CLIENTS)
        s.add_argument("--scope", default="user", choices=("user", "project", "local"))
        s.add_argument("--project-dir", help="racine du projet pour les scopes project/local")
        s.add_argument("--apply", action="store_true", help="ecrire reellement (sauvegarde automatique)")
        s.add_argument("--dry-run", action="store_true", help="(defaut) afficher le diff sans ecrire")
        if name == "configure":
            s.add_argument("--python", help="interpreteur du hook (defaut : pythonw.exe a cote de celui-ci sous Windows, sinon celui-ci)")
            s.add_argument("--blocking-hooks", action="store_true",
                           help="Claude Code : hooks bloquants (defaut : en arriere-plan, sauf Stop et SessionEnd)")
            s.add_argument("--posix-python", default="python3", help="interpreteur pour le champ POSIX de Codex")
            s.add_argument("--remove", action="store_true", help=argparse.SUPPRESS)
        s.set_defaults(func=func)

    s = sub.add_parser("sessions", help="lister les sessions enregistrees (les 30 plus recentes par defaut)")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS)
    s.add_argument("--json", action="store_true", help="sortie JSON (toutes les sessions, sauf --limit)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--limit", type=int, help="les N sessions les plus recentes (defaut 30 en texte)")
    g.add_argument("--all", action="store_true", help="toutes les sessions")
    s.set_defaults(func=cmd_sessions)

    s = sub.add_parser("report", help="analyser une session et produire un rapport")
    who = s.add_mutually_exclusive_group()      # * les deux ensemble : --session etait ignore sans un mot
    who.add_argument("--session", help="identifiant (complet ou prefixe) ou cle de dossier")
    who.add_argument("--latest", action="store_true", help="derniere session enregistree (filtre --client possible)")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS)
    s.add_argument("--format", default="auto", choices=("auto", "markdown", "json", "json-refs", "rich", "html", "svg"),
                   help="auto = rich si disponible en terminal, sinon markdown ; json = 1.2, json-refs = 2.0 partage ; html/svg = Rich exporte")
    s.add_argument("--rank", choices=("recoverable", "confidence"),
                   help="ordre des signalements : gain estime (recoverable, defaut report.ranking) ou solidite de la preuve")
    s.add_argument("--width", type=_width, default=120,
                   help=f"largeur du rendu Rich exporte (html/svg/rich vers fichier), au moins {MIN_WIDTH}")
    s.add_argument("--out", help="fichier de sortie (sinon stdout)")
    s.add_argument("--day", help="seulement ce jour (AAAA-MM-JJ, jour local)")
    s.add_argument("--since", help="seulement a partir de cet instant (AAAA-MM-JJ[THH:MM], heure locale sans fuseau)")
    s.add_argument("--until", help="seulement avant cet instant (meme format)")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("inspect", help="export detaille d'une session (messages, appels, resultats, tokens), "
                                       "relu dans les journaux du client, secrets masques")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS,
                   help="client source (defaut : deduit de la session, par le store puis par les journaux des clients)")
    s.add_argument("--kind", dest="kinds", action="append", help="Claude : type canonique a garder (message, appel, resultat, notification...), repetable")
    s.add_argument("--role", choices=("user", "assistant", "tool"), help="Claude : role du contenu, resultats d'outils separes")
    s.add_argument("--contains", help="Claude : texte litteral insensible a la casse, recherche avant bornage")
    s.add_argument("--source-line", type=int, help="Claude : numero de ligne physique dans le fichier source")
    runs = s.add_mutually_exclusive_group()
    runs.add_argument("--list-runs", action="store_true", help="Claude : decouvrir des runs par references et apercus bornes")
    runs.add_argument("--run", help="Claude : run par identifiant, task-id, chemin, label ou call-id complet; appel non relie: diagnostic")
    s.add_argument("--field", dest="fields", action="append", help="vue run : champ demande, repetable (hitch_ms, stream.MB, tests_failed...)")
    s.add_argument("--fields-only", action="store_true", help="lecteur run : champs demandes et table de preuves partagee, sans chronologie complete")
    s.add_argument("--limit", type=int, default=20, help="decouverte de runs : taille de page (1 a 100)")
    s.add_argument("--offset", type=int, default=0, help="decouverte de runs : decalage dans les references")
    s.add_argument("--through-line", type=int, help="vue run : arret inclusif a cette ligne du --thread, sans supposer l'ordre des horodatages")
    s.add_argument("--session", required=True, help="identifiant (ou prefixe) du fil racine de la session")
    s.add_argument("--thread", help="seulement ce fil (identifiant ou prefixe)")
    s.add_argument("--day", help="seulement ce jour (AAAA-MM-JJ, jour local)")
    s.add_argument("--since", help="seulement a partir de cet instant (heure locale sans fuseau ; Z ou +02:00 acceptes)")
    s.add_argument("--until", help="seulement avant cet instant")
    s.add_argument("--max-chars", type=int, default=4000, help="texte affiche par champ (defaut 4000) ; au-dela : [tronque]")
    s.add_argument("--reasoning", action="store_true", help="inclure le raisonnement brut quand le client l'ecrit en clair")
    s.add_argument("--no-conclusions", action="store_true", help="ne pas ajouter l'annexe des conclusions des detecteurs")
    s.add_argument("--format", default="markdown", choices=("markdown", "jsonl"))
    s.add_argument("--out", help="fichier de sortie (defaut : <donnees>/exports/<session>-<date>.md)")
    s.set_defaults(func=cmd_inspect)

    s = sub.add_parser("claude-context", help="fenetres de contexte, compactions et requetes uniques depuis les transcripts Claude")
    s.add_argument("--session", action="append", required=True, help="session ou prefixe, repetable pour dedoublonner les reprises")
    s.add_argument("--out", required=True, help="rapport JSON local avec mesures, limites et references")
    s.set_defaults(func=cmd_claude_context)

    s = sub.add_parser("compare", help="avant / apres une correction : les pertes ont-elles reellement baisse ? (IC 95 %%)")
    s.add_argument("--at", help="instant de la correction (AAAA-MM-JJ[THH:MM], heure locale) ou agents-md:<empreinte>")
    s.add_argument("--since", help="debut de la periode 'avant' (defaut : tout l'historique)")
    s.add_argument("--until", help="fin de la periode 'apres' (defaut : maintenant)")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS)
    s.add_argument("--list-agents-md", action="store_true", help="lister les versions d'AGENTS.md vues par Codex")
    s.add_argument("--project", help="seulement les sessions dont le dossier de projet contient ce texte")
    s.add_argument("--save-reference", help="enregistrer la mesure de [--since, --until[ comme reference (fichier JSON)")
    s.add_argument("--reference", help="comparer [--since, --until[ a une reference enregistree")
    s.add_argument("--format", default="markdown", choices=("markdown", "json"))
    s.add_argument("--out", help="fichier de sortie (sinon stdout)")
    s.set_defaults(func=cmd_compare)

    s = sub.add_parser("mcp", help="serveurs MCP sur plusieurs sessions : cout en tokens, echecs, durees et conseils")
    s.add_argument("--days", type=float, default=30, help="sessions actives dans les N derniers jours (defaut 30 ; 0 = toutes)")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS)
    s.add_argument("--project", help="ne garder que les sessions dont le chemin de projet contient ce texte")
    s.add_argument("--session", help="une seule session (identifiant ou prefixe)")
    s.add_argument("--format", default="markdown", choices=("markdown", "json"))
    s.add_argument("--out", help="fichier de sortie (sinon stdout)")
    s.set_defaults(func=cmd_mcp)

    s = sub.add_parser("proposals", help="taches repetitives a outiller : motifs presents dans plusieurs sessions, gains "
                                         "estimes, brouillons (skill, outil MCP, regle)")
    s.add_argument("--days", type=int, default=0, help="sessions actives dans les N derniers jours (defaut 0 = toutes)")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS)
    s.add_argument("--project", help="ne garder que les sessions dont le chemin de projet contient ce texte")
    s.add_argument("--min-sessions", type=int, help="sessions distinctes minimum par motif (defaut : proposals.min_sessions = 3)")
    s.add_argument("--format", default="markdown", choices=("markdown", "json"))
    s.add_argument("--out", help="fichier de sortie (sinon stdout)")
    s.add_argument("--draft", metavar="RANG|CLE", help="ecrire un brouillon pour ce motif (rang dans la liste ou cle)")
    s.add_argument("--draft-dir", help="dossier des brouillons (defaut : <donnees>/exports/proposals)")
    s.set_defaults(func=cmd_proposals)

    s = sub.add_parser("trends", help="gaspillages recurrents sur plusieurs sessions : par motif, projet, client et session")
    s.add_argument("--days", type=int, help="fenetre en jours sur le dernier evenement de chaque session (defaut : trends.days = 7 ; 0 = toutes)")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS)
    s.add_argument("--project", help="ne garder que les sessions dont le chemin de projet contient ce texte")
    s.add_argument("--min-sessions", type=int, help="sessions distinctes a partir desquelles un motif est recurrent (defaut : trends.min_sessions = 2)")
    s.add_argument("--import-transcripts", action="store_true", help="importer d'abord l'usage en tokens des transcripts Claude Code des sessions retenues")
    s.add_argument("--format", default="markdown", choices=("markdown", "json"))
    s.add_argument("--out", help="fichier de sortie (sinon stdout)")
    s.set_defaults(func=cmd_trends)

    s = sub.add_parser("import-transcripts", help="lire les transcripts Claude Code : appels, tokens, sous-agents (lecture seule)")
    who = s.add_mutually_exclusive_group()
    who.add_argument("--session", help="relire entierement cette session deja connue (identifiant, prefixe ou cle)")
    who.add_argument("--latest", action="store_true", help="relire entierement la derniere session claude-code enregistree")
    s.add_argument("--all", action="store_true", help="tous les transcripts du disque, incremental (sessions sans hooks comprises)")
    s.set_defaults(func=cmd_import_transcripts)

    s = sub.add_parser("import-rollouts", help="lire les rollouts Codex : appels, statuts, durees, tokens, sous-agents (lecture seule, sans effet sur Codex)")
    s.add_argument("--days", type=float, help="rollouts modifies dans les N derniers jours (defaut : rollouts.days = 7)")
    s.add_argument("--all", action="store_true", help="tous les rollouts, quelle que soit leur date")
    s.add_argument("--thread", help="un fil (identifiant ou prefixe) et ses sous-agents")
    s.add_argument("--follow", action="store_true", help="ancien suivi des seuls rollouts Codex toutes les --interval secondes "
                                                         "(preferer `agentwatch start` ou `agentwatch collect`, qui lisent aussi Claude Code)")
    s.add_argument("--interval", type=float, default=30.0, help="periode du suivi en secondes (defaut 30, minimum 2)")
    s.add_argument("--stop-follow", action="store_true",
                   help="demander au suivi continu de s'arreter apres son cycle (arret consigne, verrou rendu) ; ne lit rien")
    s.add_argument("--reason", help="motif de l'arret demande, ecrit dans l'etat et le journal")
    s.set_defaults(func=cmd_import_rollouts)

    s = sub.add_parser("reimport", help="relire les sessions importees par une version precedente des lecteurs (anciens "
                                        "segments deplaces sous import/retired-sessions, jamais supprimes)")
    s.add_argument("--client", choices=SUPPORTED_CLIENTS)
    s.add_argument("--session", help="cette session seulement (identifiant ou prefixe ; Claude Code : avec ses reprises)")
    s.add_argument("--dry-run", action="store_true", help="lister ce qui serait relu, sans rien changer")
    s.set_defaults(func=cmd_reimport)

    s = sub.add_parser("console", help="ancien nom de start (collecteur + console)")
    console_flags(s)
    s.add_argument("--state-dir", help=argparse.SUPPRESS)       # * sans effet : etat sous <donnees>/console
    s.add_argument("--project-dir", help=argparse.SUPPRESS)     # * sans effet : projets deduits des sessions
    s.set_defaults(func=cmd_console)

    s = sub.add_parser("agenttrail", help="relayer les observations nouvelles vers AgentTrail Map (API locale)")
    s.add_argument("--project-dir", required=True, help="dossier du projet a observer")
    s.add_argument("--port", type=int, default=5330, help="port local du tableau Map (defaut 5330)")
    s.add_argument("--follow", action="store_true", help="suivre les nouveaux evenements; Ctrl+C pour arreter")
    s.add_argument("--interval", type=float, default=2.0, help="periode du relais en secondes (defaut 2, minimum 0.5)")
    s.add_argument("--recent-seconds", type=float, default=0.0, help="inclure explicitement des observations recentes (0 a 120 s)")
    s.add_argument("--dry-run", action="store_true", help="export JSONL expurge, sans contacter Map")
    s.set_defaults(func=cmd_agenttrail)

    s = sub.add_parser("self-test", help="scenarios synthetiques + hook reel en sous-processus")
    s.add_argument("--runs", type=int, default=5)
    s.set_defaults(func=cmd_self_test)

    s = sub.add_parser("ingest", help="(commande des hooks) lire un evenement sur stdin")
    s.add_argument("--client", required=True, choices=SUPPORTED_CLIENTS)
    s.set_defaults(func=cmd_ingest)

    s = sub.add_parser("replay", help="reanalyser des payloads enregistres (aucune commande n'est executee)")
    s.add_argument("--client", required=True, choices=SUPPORTED_CLIENTS)
    s.add_argument("--session-id", help="forcer l'identifiant de session")
    s.add_argument("paths", nargs="+")
    s.set_defaults(func=cmd_replay)

    s = sub.add_parser("compact", help="fusionner le spool d'une session en segment JSONL")
    s.add_argument("--session")
    s.set_defaults(func=cmd_compact)

    s = sub.add_parser("prune", help="supprimer les sessions dont le dernier evenement est plus ancien que la retention")
    s.add_argument("--days", type=int, help="retention en jours (defaut : retention_days = 30)")
    s.add_argument("--dry-run", action="store_true", help="lister les sessions qui seraient supprimees, sans rien supprimer")
    s.set_defaults(func=cmd_prune)

    s = sub.add_parser("feedback", help="marquer un signalement (pertinent / faux positif)")
    s.add_argument("--finding", required=True)
    s.add_argument("--mark", required=True, choices=("relevant", "false-positive", "clear"))
    s.add_argument("--note")
    s.set_defaults(func=cmd_feedback)

    s = sub.add_parser("bench", help="mesurer la surcharge du hook (sous-processus complet)")
    s.add_argument("--runs", type=int, default=20)
    s.set_defaults(func=cmd_bench)

    s = sub.add_parser("import-usage", help="importer des observations d'usage (JSONL documente)")
    s.add_argument("file")
    s.set_defaults(func=cmd_import_usage)
    return p


def _configure_stdout() -> None:
    """Consoles Windows en cp1252 : ne jamais planter sur un chemin accentue ou un symbole.

    # * Vers un tube ou un fichier (`> rapport.json`), la sortie est toujours en UTF-8 : le JSON
    #   et le Markdown doivent etre relisibles partout, pas seulement avec la page de code locale.
    #   Dans une vraie console, l'encodage detecte par Python est conserve.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.isatty():
                stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
            else:
                stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def _stdout_pipe_closed(exc: BaseException) -> bool:
    """Vrai si l'erreur vient d'un tube de sortie ferme par son lecteur (EPIPE, ou EINVAL sous Windows).

    # ? EINVAL est ambigu : on ne conclut a un tube ferme que si stdout n'est pas une console ET
    #   qu'un nouveau flush echoue aussi. Stdout est alors redirige vers le neant pour eviter le
    #   message "Exception ignored" a l'arret de l'interpreteur.
    """
    import errno
    if not isinstance(exc, OSError) or exc.errno not in (errno.EPIPE, errno.EINVAL):
        return False
    if not isinstance(exc, BrokenPipeError):  # EPIPE est sans ambiguite ; EINVAL demande une preuve
        try:
            if sys.stdout.isatty():
                return False
            sys.stdout.flush()
            return False
        except (OSError, ValueError):
            pass
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    except (OSError, ValueError, AttributeError):
        pass
    return True


def _flush_stdout() -> None:
    """Vide stdout dans main : un tube ferme par son lecteur (`report --latest | head -1`) se voit ici et se tait, au
    lieu de « Exception ignored ... BrokenPipeError » et du code 120 a l'arret de l'interpreteur."""
    if sys.stdout is None:
        return
    try:
        sys.stdout.flush()
    except (OSError, ValueError) as exc:
        if not _stdout_pipe_closed(exc):
            raise


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "func", None) is None:
        # * `agentwatch` seul : collecteur + console, comme `agentwatch start`.
        args = parser.parse_args([*(argv if argv is not None else sys.argv[1:]), "start"])
    set_hint_home(getattr(args, "home", None))      # * commandes conseillees : meme dossier que celle-ci
    try:
        code = int(args.func(args) or 0)
        _flush_stdout()
        return code
    except SystemExit:
        try:
            _flush_stdout()
        except Exception:  # noqa: BLE001 - le message d'arret passe avant un echec d'ecriture de la sortie
            pass
        raise
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - message explicite, pas de trace brute pour l'utilisateur
        if _stdout_pipe_closed(exc):
            return 0  # * `... | head`, `... | Select-Object -First 5` : le lecteur est parti, ce n'est pas une erreur
        _err(f"erreur : {type(exc).__name__}: {exc}")
        if os.environ.get("AGENTWATCH_DEBUG"):
            raise
        return 2
    finally:
        set_hint_home(None)         # * main appele dans un meme processus (tests, outils) : rien ne reste d'un appel
