"""Chargement des sessions depuis le stockage et listage."""

from __future__ import annotations

from typing import Any

from agentwatch.collector.store import EventStore
from agentwatch.core.correlate import SessionView, build_session


def load_session(store: EventStore, client: str, skey: str, cfg: dict[str, Any]) -> SessionView:
    # * Lecture de centaines de petits fichiers = ~13 ms par premiere ouverture sous Windows
    #   (analyse antivirus). Au-dela du seuil, on fusionne d'abord en segment JSONL : ecriture
    #   atomique, sure meme si un hook ecrit en parallele (un fichier absent du listage est
    #   simplement lu la fois suivante).
    threshold = int(cfg.get("auto_compact_threshold", 0) or 0)
    if threshold > 0:
        try:
            store.maybe_compact(client, skey, threshold)
        except OSError:
            pass  # ? la lecture reste possible sans compaction
    events, warnings = store.read_session_events(client, skey)
    view = build_session(events, cfg)
    view.warnings = warnings + view.warnings
    if view.client == "unknown":
        view.client = client
    return view


def project_matches(needle: str | None, project_dir: Any) -> bool:
    """Filtre --project : `needle` contenu dans le dossier du projet, sans tenir compte de la casse ni du separateur
    (barre oblique ou barre inverse : un chemin Windows tape tel quel correspond). Les dossiers sous le dossier
    utilisateur sont enregistres en `~/...` (mask_home_dir) : un chemin complet tape est ramene a la meme forme. Sans
    filtre, ou filtre vide une fois normalise (barre oblique ou inverse seule) : vrai."""
    if not needle:
        return True
    import os
    from agentwatch.collector.privacy import mask_home
    home = os.path.expanduser("~")

    def norm(value: Any) -> str:
        text = str(value or "")
        return (mask_home(text, home) or text).replace("\\", "/").rstrip("/").lower()
    want = norm(needle)
    return not want or want in norm(project_dir)


ROWS_CACHE = ("index", "session-rows.json")
# * 2 : lignes liees au code et a la configuration (cle `env`) ; celles de 1.0.0, calculees par un code d'analyse plus
#   ancien (statut de sortie relu, entre autres), sont recalculees une fois.
# * 3 : signature d'une ligne = resume et fichiers de la session (`derived_cache.row_sig`) ; cle `env` restreinte aux
#   reglages qu'une ligne lit (`derived_cache.rows_key`).
ROWS_VERSION = 3


def read_rows(home: str, env: str | None) -> dict[str, Any]:
    """{"<client>/<cle>": {"sig", "row"}} de `index/session-rows.json` s'il est de cette version d'AgentWatch, de ce
    format et de l'environnement `env` (`derived_cache.rows_key(cfg)` : code source, reglages lus par une ligne,
    emplacements relus) ; sinon {}. Sans cette cle, une correction du code sans changement de version laissait
    `sessions` et le filtre `--project` (trends, proposals, mcp, compare) sur des lignes calculees par l'ancien code."""
    import json
    import os

    from agentwatch import __version__
    from agentwatch.collector.store import longpath
    try:
        with open(longpath(os.path.join(home, *ROWS_CACHE)), "rb") as fh:
            raw = json.loads(fh.read())
    except (OSError, ValueError, RecursionError):
        return {}
    if (not isinstance(raw, dict) or raw.get("v") != ROWS_VERSION or raw.get("agentwatch") != __version__
            or "env" not in raw or raw["env"] != env):
        return {}
    rows = raw.get("rows")
    return rows if isinstance(rows, dict) else {}


def _row(c: str, skey: str, view: SessionView) -> dict[str, Any]:
    errors = sum(1 for call in view.calls if call.status in ("error", "timeout", "denied"))
    return {"client": c, "session_key": skey, "session_id": view.session_id, "model": view.model,
            "project_dir": view.project_dir, "first_time": view.first_time, "last_time": view.last_time,
            "events": view.counts.get("events", 0), "calls": len(view.calls), "errors": errors,
            "open_calls": view.counts.get("open_calls", 0), "turns": view.turns, "agents": len(view.agents)}


def list_sessions(store: EventStore, cfg: dict[str, Any], client: str | None = None,
                  limit: int | None = None, unsaved: Any = ()) -> list[dict[str, Any]]:
    """Resume de chaque session, la plus recente d'abord ; `limit` : les N plus recentes seulement. `unsaved` :
    (client, cle) des sessions dont la ligne est calculee et rendue mais jamais gardee (`sessions` : sessions a relire
    par `reimport`, dont les chiffres vont changer) ; une ligne deja gardee et encore valable sert toujours.

    # * Ordre et choix des N sessions d'apres l'heure du dernier evenement tenue par l'index des segments (aucune
    #   session ouverte pour trier). Ligne d'une session gardee dans `<home>/index/session-rows.json` tant que sa
    #   signature (`derived_cache.row_sig` : resume et fichiers de la session ; un `reimport` la change) est la meme, ni
    #   le code ni les reglages qu'elle lit (`read_rows`) : sinon 333 sessions reelles = 24 s de reconstruction a chaque
    #   `agentwatch sessions`. Ligne d'une lecture empechee (store.ReadFailure) ou d'une session modifiee pendant la
    #   lecture jamais gardee. Simple cache, supprimable."""
    import os

    from agentwatch import __version__
    from agentwatch.collector import session_index as SI
    from agentwatch.collector.store import atomic_write_json, longpath
    from agentwatch.reports import derived_cache as DC
    home = store.home_s
    summaries = SI.store_summaries(home)
    # * Activite reelle d'abord (derniere heure d'evenement) ; une session sans autre date que celle d'un import
    #   (import-usage, ancien import) passe apres toutes les autres : elle ne prouve aucune activite.
    keys = sorted((ck for ck in summaries if not client or ck[0] == client),
                  key=lambda ck: (summaries[ck].get("last_ns") is not None, SI.newest_ns(summaries[ck]) or 0, ck),
                  reverse=True)
    if limit:
        keys = keys[:limit]
    path = os.path.join(home, *ROWS_CACHE)
    env = DC.rows_key(cfg)
    cached = read_rows(home, env)
    rows: list[dict[str, Any]] = []
    changed = False
    for c, skey in keys:
        summ = summaries[(c, skey)]
        name = f"{c}/{skey}"
        hit = cached.get(name)
        if (isinstance(hit, dict) and isinstance(hit.get("row"), dict) and hit.get("sig") is not None
                and hit["sig"] == DC.current_row_sig(home, c, skey, summ)):
            rows.append(hit["row"])
            continue
        view, files = DC.load_signed(store, cfg, c, skey)
        row = _row(c, skey, view)
        rows.append(row)
        sig = DC.row_sig(summ, files)
        if summ.get("complete") and sig is not None and (c, skey) not in unsaved:
            cached[name] = {"sig": sig, "row": row}
            changed = True
        elif cached.pop(name, None) is not None:
            changed = True      # * ligne perimee ou d'une session a relire : retiree, comme celle d'une session disparue
        del view
    live = {f"{c}/{k}" for c, k in summaries}
    stale = [k for k in cached if k not in live]
    for k in stale:
        del cached[k]
    if changed or stale:
        try:
            os.makedirs(longpath(os.path.dirname(path)), exist_ok=True)
            atomic_write_json(path, {"v": ROWS_VERSION, "agentwatch": __version__, "env": env, "rows": cached},
                              fsync=False)
        except OSError:
            pass    # ? dossier en lecture seule : lignes recalculees a chaque appel
    order = {f"{c}/{k}": i for i, (c, k) in enumerate(keys)}
    rows.sort(key=lambda r: (bool(r.get("last_time")), r.get("last_time") or "",
                             -order.get(f"{r['client']}/{r['session_key']}", 0)), reverse=True)
    return rows


def count_sessions(store: EventStore, client: str | None = None) -> int:
    """Nombre de sessions du store (sans en ouvrir aucune)."""
    from agentwatch.collector import session_index as SI
    return sum(1 for c, _k in SI.store_summaries(store.home_s) if not client or c == client)
