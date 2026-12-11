"""Serveurs MCP : ce que coute chaque outil (appels, echecs, durees, tokens, definitions) et ce qu'on peut y changer.

Deux etages, pour fusionner des sessions sans relire leurs appels (contrat A1) :
- `mcp_session_stats(view)` : une ligne par (serveur, outil) de la session, plus une ligne `*definitions*` par serveur
  dont les definitions sont dans le contexte (marqueurs d'inventaire, contrat C6) ;
- `merge_mcp_stats(lignes)` : serveurs et outils fusionnes, classes (tokens, puis temps, puis taux d'echec), et
  conseils en francais, chacun avec ses faits et un gain ESTIME quand il se chiffre.
`mcp_rollup(vues)` enchaine les deux sur plusieurs sessions ; `render_mcp_markdown` le rend pour `agentwatch mcp`.

# * Durees : chaque ligne garde un histogramme a pas logarithmique fixe (10 classes par decade, de 1 ms a 10^8 ms).
#   Mediane et p95 d'une ligne d'UNE session sont exactes (p95 : rang ceil(0,95 n)) ; celles d'une fusion se lisent
#   dans l'histogramme fusionne (milieu geometrique de la classe, borne par le min et le max observes) : erreur relative
#   d'au plus 12 % (demi-classe, 10^0,05). Somme, nombre, min et max restent exacts.
# * Echecs : durs (statut d'erreur rendu par le client), doux (reponse "reussie" dont le texte decrit une erreur :
#   evidence.error_hint), de validation (entree refusee : schema, type, valeur ; parmi les durs et les doux).
# * Taille vue par le modele : croissance du contexte mesuree par reponse, sinon texte rendu / 4, sinon reponse serialisee
#   / 4 (majorant, dit tel quel). Un appel lance par un script en mode code ne rend rien au modele : il n'entre pas
#   dans ces tailles (sa reponse serialisee reste comptee a part).
# * Tokens ajoutes / relus : `context.attribute_added` (meme mesure que la ventilation des tokens, famille `mcp:`).
# * Definitions : `tokens.token_breakdown` (octets / 4 : ESTIMATION), relues par chaque requete de l'agent.
# ! Gains : estimations (reports/savings.py) sommees d'une session a l'autre (appels disjoints) ; deux conseils sur un
#   meme outil ne s'additionnent pas.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from statistics import median
from typing import Any, Iterable

from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, SessionView
from agentwatch.core.usage import as_count, as_int
from agentwatch.detectors import mcp_usage as MU
from agentwatch.detectors.error_loops import cause_kind, is_soft_failure
from agentwatch.detectors.repeated_calls import POLLING_KINDS
from agentwatch.reports import savings as SV
from agentwatch.reports.context import attribute_added

ROW_DEFINITIONS = "*definitions*"
HIST_STEPS = 10               # * classes par decade
HIST_TOP = 80                 # * derniere classe : 10^7,9 ms et au-dela (~ 22 h)
ADVICE_DEFAULTS = {"slow_p95_ms": 30_000, "slow_min_calls": 5, "min_errors": 3, "min_error_share": 0.1,
                   "heavy_definition_tokens": 2_000, "max_used_share": 0.25, "max_advice": 50, "top_tools": 25}
SAVING_KINDS = ("polling", "errors", "large_outputs", "pagination", "id_series")
_HARD = {S.STATUS_ERROR, S.STATUS_TIMEOUT, S.STATUS_DENIED}
_IDENTITY = {"matching_function_call_id": "direct", MU.IN_SCRIPT: "in_script", "standalone_item_id": "standalone"}
_CACHE = "mcp.session_stats"
METHOD = {
    "durations": ("durees ecrites par le client (ou reconstruites entre horodatages fiables) ; mediane et p95 exacts par "
                  "session, fusionnes par histogramme logarithmique (10 classes par decade) : erreur relative <= 12 %"),
    "errors": ("durs : statut d'erreur du client ; doux : reponse sans isError dont le texte decrit une erreur "
               "(heuristique) ; validation : entree refusee (parametre manquant, type, valeur), durs ou doux"),
    "sizes": ("taille vue par le modele : croissance du contexte mesuree par reponse, sinon texte rendu / 4, sinon "
              "reponse serialisee / 4 (majorant) ; appels lances par un script en mode code exclus (sortie rendue au script)"),
    "tokens": "tokens ajoutes au contexte et relus ensuite : mesure par reponse (context.attribute_added)",
    "definitions": "definitions d'outils : octets / 4 (ESTIMATION), relues par chaque requete de l'agent",
    "savings": "gains : estimations (fourchette basse a haute, entree non mise en cache + sortie), voir reports/savings.py",
}


def advice_settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Seuils des conseils (`report.mcp.*`), valeurs par defaut sinon."""
    user = (((cfg or {}).get("report") or {}).get("mcp") or {})
    return {k: MU.typed(user.get(k), v) for k, v in ADVICE_DEFAULTS.items()}


# ---------------------------------------------------------------------------------------------- histogramme
def _bucket(ms: float) -> int:
    if ms < 1:
        return 0
    return min(HIST_TOP, int(math.floor(HIST_STEPS * math.log10(ms))) + 1)


def _bucket_mid(k: int) -> float:
    """Milieu geometrique de la classe k ; la classe 0 couvre [0, 1 ms)."""
    if k <= 0:
        return 0.5
    return 10 ** ((k - 0.5) / HIST_STEPS)


def duration_summary(values: Iterable[float]) -> dict[str, Any]:
    """Resume fusionnable d'une liste de durees (ms) : nombre, somme, min, max, mediane et p95 exacts, histogramme."""
    v = sorted(float(x) for x in values)
    if not v:
        return {"count": 0, "sum_ms": 0, "min_ms": None, "median_ms": None, "p95_ms": None, "max_ms": None, "hist": [],
                "basis": None}
    hist = Counter(_bucket(x) for x in v)
    return {"count": len(v), "sum_ms": round(sum(v)), "min_ms": round(v[0]), "median_ms": round(median(v)),
            "p95_ms": round(v[math.ceil(0.95 * len(v)) - 1]), "max_ms": round(v[-1]),
            "hist": [[k, n] for k, n in sorted(hist.items())], "basis": "exact"}


def _hist_quantile(hist: dict[int, int], n: int, q: float, lo: float, hi: float) -> int:
    rank, acc = max(1, math.ceil(q * n)), 0
    for k in sorted(hist):
        acc += hist[k]
        if acc >= rank:
            return round(min(hi, max(lo, _bucket_mid(k))))
    return round(hi)


def merge_durations(parts: Iterable[dict[str, Any] | None]) -> dict[str, Any]:
    """Fusion de resumes : somme, nombre, min, max exacts ; mediane et p95 lus dans l'histogramme fusionne (une seule
    partie : ses valeurs exactes)."""
    parts = [p for p in parts if _summary_ok(p)]
    if not parts:
        return duration_summary([])
    if len(parts) == 1:
        return dict(parts[0])
    hist: Counter[int] = Counter()
    for p in parts:
        for item in p.get("hist") if isinstance(p.get("hist"), list) else ():
            if isinstance(item, (list, tuple)) and len(item) == 2 and as_int(item[0]) is not None:
                hist[item[0]] += as_count(item[1])
    n = sum(p["count"] for p in parts)
    lo, hi = min(p["min_ms"] for p in parts), max(p["max_ms"] for p in parts)
    return {"count": n, "sum_ms": sum(p["sum_ms"] for p in parts), "min_ms": lo,
            "median_ms": _hist_quantile(hist, n, 0.5, lo, hi), "p95_ms": _hist_quantile(hist, n, 0.95, lo, hi),
            "max_ms": hi, "hist": [[k, c] for k, c in sorted(hist.items())], "basis": "histogram"}


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _summary_ok(p: Any) -> bool:
    """Resume de durees lisible (relu d'une ligne stockee) : nombre, somme, min et max numeriques ; sinon ignore."""
    return (isinstance(p, dict) and as_count(p.get("count")) > 0
            and all(_number(p.get(k)) for k in ("sum_ms", "min_ms", "max_ms")))


# ---------------------------------------------------------------------------------------------- une session
def _duration_ok(c: Call, view: SessionView) -> bool:
    """Duree utilisable : ecrite par le client, ou reconstruite pour un agent aux horodatages fiables."""
    if not isinstance(c.duration_ms, int) or isinstance(c.duration_ms, bool) or c.duration_ms < 0:
        return False
    return (c.duration_source or "").startswith("client") or c.agent_key not in view.timing_unreliable_agents


def _compact(est: dict[str, Any] | None) -> dict[str, Any] | None:
    """Estimation reduite a ses nombres (la methode est redite a la fusion) : lignes legeres d'une session a l'autre."""
    if not isinstance(est, dict):
        return None
    return {**{k: est.get(k) for k in SV.NUMERIC_FIELDS}, "mode": est.get("mode")}


def _polling(view: SessionView, cfg: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """(serveur, outil) -> sondages vus par le detecteur G : groupes, appels, reprises qui ont coute un aller-retour, et
    reprises que retire le remede conseille (attente bloquante : `savings.polling_removed`)."""
    from agentwatch.detectors.repeated_calls import analyse
    by_key = {c.key: c for c in view.calls}
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for g in analyse(view, cfg)["groups"]:
        first = by_key.get((g.get("call_keys") or [None])[0])
        if first is None or not first.mcp_server or g.get("kind") not in POLLING_KINDS:
            continue
        row = out.setdefault((first.mcp_server, str(first.mcp_tool)), {"groups": 0, "calls": 0, "round_trips": 0, "removed": []})
        row["groups"] += 1
        row["calls"] += g["calls"]
        row["round_trips"] += g["round_trips"]
        calls = [by_key.get(k) for k in g["call_keys"]]
        if all(c is not None for c in calls):
            # * Conseil cote serveur : attente bloquante (ou tache asynchrone), quel que soit le remede du signalement.
            row["removed"] += SV.polling_removed(g, calls, cfg, remedy="wait")
    return out


def _series_by_tool(view: SessionView, st: dict[str, Any]) -> dict[tuple[str, str], dict[str, list[list[Call]]]]:
    out: dict[tuple[str, str], dict[str, list[list[Call]]]] = defaultdict(lambda: {"pagination": [], "ids": []})
    for s in MU.series(view, st):
        first = s["calls"][0]
        out[(str(first.mcp_server), str(first.mcp_tool))][s["kind"]].append(s["calls"])
    return out


def _series_counts(runs: list[list[Call]], name: str) -> dict[str, int]:
    return {name: len(runs), "calls": sum(len(r) for r in runs), "round_trips": sum(len(r) - 1 for r in runs)}


def _tool_row(view: SessionView, cfg: dict[str, Any], st: dict[str, Any], key: tuple[str, str], calls: list[Call],
              attr: dict[str, Any], polling: dict[str, Any] | None, runs: dict[str, list[list[Call]]]) -> dict[str, Any]:
    added, resid = attr["added"], attr["resid"]
    hard = [c for c in calls if c.status in _HARD]
    soft = [c for c in calls if is_soft_failure(c)]
    validation = [c for c in hard + soft if cause_kind(c.error_signature, c.error_summary) == "validation"]
    identity = Counter(_IDENTITY.get(str(c.evidence.get("call_identity_basis")), "not_recorded") for c in calls)
    hints = Counter(c.evidence.get("read_only_hint") for c in calls)
    model_bytes, model_basis, serialized, serialized_n = 0, Counter(), 0, 0
    tok_basis: Counter[str] = Counter()
    large: list[tuple[Call, int]] = []
    peak = None
    for c in calls:
        if isinstance(c.output_size_bytes, int) and not isinstance(c.output_size_bytes, bool):
            serialized += c.output_size_bytes
            serialized_n += 1
        nbytes, basis = MU.visible_bytes(c)
        if nbytes is not None:
            model_bytes += nbytes
            model_basis[basis] += 1
        tokens, tbasis = MU.visible_tokens(c, added)
        if tokens is None:
            continue
        tok_basis[tbasis] += 1
        peak = tokens if peak is None else max(peak, tokens)
        if tokens > st["warn_tokens"]:
            large.append((c, tokens))
    measured = [c for c in calls if c.key in added]
    pagination, ids = runs.get("pagination") or [], runs.get("ids") or []
    cap = st["warn_tokens"]
    savings = {
        "polling": (SV.estimate_calls(view, polling["removed"], "remove", cfg,
                                      basis="reprises de sondage retirees par une attente bloquante (detecteur G)")
                    if polling and polling["removed"] else None),
        "errors": (SV.estimate_calls(view, validation, "remove", cfg, basis="appels refuses par la validation, evites par "
                                     "un schema et des valeurs par defaut plus clairs") if validation else None),
        "large_outputs": (SV.estimate_trimmed(view, [(c, (t - cap) / t) for c, t in large], cfg,
                                              basis=f"sorties ramenees a {cap} tokens") if large else None),
        "pagination": (SV.estimate_runs(view, pagination, cfg, basis="pages demandees en une fois") if pagination else None),
        "id_series": (SV.estimate_runs(view, ids, cfg, basis="identifiants demandes en un appel (parametre de lot)")
                      if ids else None),
    }
    return {
        "session_key": f"{view.client}|{view.session_id}", "client": view.client, "server": key[0], "tool": key[1],
        "sessions": 1, "calls": len(calls), "agents": len({c.agent_key for c in calls}),
        "hard_errors": len(hard), "soft_errors": len(soft), "validation_errors": len(validation),
        "open_calls": sum(1 for c in calls if c.status == "open"),
        "durations": duration_summary(c.duration_ms for c in calls if _duration_ok(c, view)),
        "in_script": identity.get("in_script", 0), "identity": dict(identity),
        "read_only": hints.get(True, 0), "read_only_known": hints.get(True, 0) + hints.get(False, 0),
        "model_bytes": model_bytes if model_basis else None, "model_bytes_basis": dict(model_basis),
        "serialized_bytes": serialized if serialized_n else None, "serialized_calls": serialized_n,
        "visible_tokens": {"max": peak, "large": len(large), "huge": sum(1 for _c, t in large if t > st["high_tokens"]),
                           "excess_tokens": sum(t - cap for _c, t in large), "basis": dict(tok_basis)},
        "tokens_added": round(sum(added[c.key] for c in measured)),
        "tokens_reread": round(sum(added[c.key] * resid.get(c.key, 0) for c in measured)),
        "tokens_measured_calls": len(measured), "truncated": sum(1 for c in calls if c.output_truncated),
        "polling": {k: (polling or {}).get(k, 0) for k in ("groups", "calls", "round_trips")},
        "pagination": _series_counts(pagination, "loops"), "id_series": _series_counts(ids, "series"),
        "savings": {k: _compact(v) for k, v in savings.items()},
    }


def _definition_rows(view: SessionView, cfg: dict[str, Any], by_tool: dict[tuple[str, str], list[Call]]) -> list[dict[str, Any]]:
    """Une ligne par serveur dont les definitions sont dans le contexte (inventaire) : outils charges, poids ESTIME,
    outils appeles dans la session."""
    from agentwatch.reports.tokens import token_breakdown
    used: dict[str, set[str]] = defaultdict(set)
    calls: Counter[str] = Counter()
    for (server, tool), cs in by_tool.items():
        used[server].add(tool)
        calls[server] += len(cs)
    rows = []
    for r in token_breakdown(view, cfg)["by_mcp_server"]:
        d = r.get("definitions")
        if not d:
            continue
        server = r["server"]
        rows.append({"session_key": f"{view.client}|{view.session_id}", "client": view.client, "server": server,
                     "tool": ROW_DEFINITIONS, "sessions": 1, "calls": calls.get(server, 0),
                     "tools_used": sorted(used.get(server, ())), "loaded_never_called": not calls.get(server),
                     "definitions": {"tools_loaded": d["tools"], "bytes": d["bytes"], "tokens_est": d["tokens_est"],
                                     "tokens_added_est": d["tokens_added_est"], "tokens_reread_est": d["tokens_reread_est"],
                                     "contexts": d["contexts"], "deferred": bool(d.get("deferred")), "estimate": True}})
    return rows


def mcp_session_stats(view: SessionView, cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Lignes MCP d'une session (contrat A1) : une par (serveur, outil), plus une `*definitions*` par serveur charge.
    Fonction pure de la vue, serialisable en JSON, calculee une fois par vue ; liste vide sans MCP."""
    cfg = cfg or {}
    st = MU.settings(cfg)
    # * Cle de cache : reglages du detecteur H (seuils, ecart entre reponses) ; le reste de la configuration (detecteur G,
    #   prix) est celui de la vue, le meme pour tous ses appelants.
    cache_key = f"{_CACHE}|{sorted(st.items())}"
    cached = view.cache.get(cache_key)
    if cached is not None:
        return cached
    by_tool: dict[tuple[str, str], list[Call]] = defaultdict(list)
    for c in view.calls:
        if c.mcp_server:
            by_tool[(c.mcp_server, str(c.mcp_tool))].append(c)
    has_inventory = any(m.phase == S.PHASE_CONTEXT_INVENTORY for m in view.markers)
    rows: list[dict[str, Any]] = []
    if by_tool:
        attr = attribute_added(view)
        polling = _polling(view, cfg)
        runs = _series_by_tool(view, st)
        rows = [_tool_row(view, cfg, st, key, calls, attr, polling.get(key), runs.get(key) or {})
                for key, calls in sorted(by_tool.items())]
    if has_inventory:
        rows += _definition_rows(view, cfg, by_tool)
    view.cache[cache_key] = rows
    return rows


# ---------------------------------------------------------------------------------------------- fusion
# ! Lignes relues depuis un magasin (fusion entre sessions) : chaque champ est verifie a la lecture ; une valeur
#   illisible compte 0 ou None, jamais une exception qui casserait la vue de toutes les sessions.
def _sum_counter(target: dict[str, int], source: Any) -> None:
    for k, v in (source.items() if isinstance(source, dict) else ()):
        target[k] = target.get(k, 0) + as_count(v)


def _opt_count(v: Any) -> int | None:
    n = as_int(v)
    return n if n is not None and n >= 0 else None


def _session_key(v: Any) -> str | None:
    return None if v is None else str(v)


_SUMMED = ("calls", "hard_errors", "soft_errors", "validation_errors", "open_calls", "in_script", "read_only",
           "read_only_known", "serialized_calls", "tokens_added", "tokens_reread", "tokens_measured_calls", "truncated")


def _new_tool_acc(row: dict[str, Any]) -> dict[str, Any]:
    return {"server": row["server"], "tool": str(row.get("tool")), "sessions": set(), **{k: 0 for k in _SUMMED},
            "durations": [], "identity": {}, "model_bytes": None, "model_bytes_basis": {}, "serialized_bytes": None,
            "visible": {"max": None, "large": 0, "huge": 0, "excess_tokens": 0, "basis": {}},
            "polling": {}, "pagination": {}, "id_series": {}, "savings": defaultdict(list)}


def _add_opt(a: Any, b: Any) -> Any:
    return b if a is None else (a if b is None else a + b)


def _merge_tool(acc: dict[str, Any], row: dict[str, Any]) -> None:
    acc["sessions"].add(_session_key(row.get("session_key")))
    for k in _SUMMED:
        acc[k] += as_count(row.get(k))
    acc["durations"].append(row.get("durations"))
    _sum_counter(acc["identity"], row.get("identity"))
    acc["model_bytes"] = _add_opt(acc["model_bytes"], _opt_count(row.get("model_bytes")))
    _sum_counter(acc["model_bytes_basis"], row.get("model_bytes_basis"))
    acc["serialized_bytes"] = _add_opt(acc["serialized_bytes"], _opt_count(row.get("serialized_bytes")))
    vt = row.get("visible_tokens") if isinstance(row.get("visible_tokens"), dict) else {}
    out = acc["visible"]
    peak = _opt_count(vt.get("max"))
    if peak is not None:
        out["max"] = peak if out["max"] is None else max(out["max"], peak)
    for k in ("large", "huge", "excess_tokens"):
        out[k] += as_count(vt.get(k))
    _sum_counter(out["basis"], vt.get("basis"))
    for k in ("polling", "pagination", "id_series"):
        _sum_counter(acc[k], row.get(k))
    for kind, est in (row["savings"].items() if isinstance(row.get("savings"), dict) else ()):
        if isinstance(est, dict) and est:
            acc["savings"][kind].append(est)


_SAVING_BASIS = {
    "polling": ("reprises de sondage retirees par une attente bloquante (detecteur G : sans apport, hors premier appel "
                "de chaque episode et hors retours de l'attente)"),
    "errors": "appels refuses par la validation retires (un schema clair les fait reussir du premier coup)",
    "large_outputs": "sorties ramenees au seuil d'alerte (appels gardes)",
    "pagination": "pages demandees en une fois (reponses du modele apres la premiere evitees)",
    "id_series": "identifiants demandes en un appel (reponses du modele apres la premiere evitees)",
}


def _publish_tool(acc: dict[str, Any]) -> dict[str, Any]:
    calls = acc["calls"]
    failures = acc["hard_errors"] + acc["soft_errors"]
    return {
        "server": acc["server"], "tool": acc["tool"], "sessions": len(acc["sessions"]), "calls": calls,
        "hard_errors": acc["hard_errors"], "soft_errors": acc["soft_errors"], "validation_errors": acc["validation_errors"],
        "open_calls": acc["open_calls"], "failure_rate": round(failures / calls, 4) if calls else None,
        "durations": merge_durations(acc["durations"]),
        "in_script": acc["in_script"], "in_script_share": round(acc["in_script"] / calls, 4) if calls else None,
        "identity": acc["identity"], "read_only": acc["read_only"], "read_only_known": acc["read_only_known"],
        "read_only_share": round(acc["read_only"] / acc["read_only_known"], 4) if acc["read_only_known"] else None,
        "model_bytes": acc["model_bytes"], "model_bytes_basis": acc["model_bytes_basis"],
        "serialized_bytes": acc["serialized_bytes"], "serialized_calls": acc["serialized_calls"],
        "visible_tokens": acc["visible"], "tokens_added": acc["tokens_added"], "tokens_reread": acc["tokens_reread"],
        "tokens_measured_calls": acc["tokens_measured_calls"], "truncated": acc["truncated"],
        "polling": acc["polling"], "pagination": acc["pagination"], "id_series": acc["id_series"],
        "savings": {k: (SV.sum_estimates(acc["savings"][k], _SAVING_BASIS[k]) if acc["savings"].get(k) else None)
                    for k in SAVING_KINDS},
    }


# * Mode des definitions d'un serveur dans une session : `full` (definitions completes), `deferred` (noms d'outils
#   seulement) ou `instructions` (aucun outil charge : ses seules instructions). Une session `instructions` ne decide
#   pas si le serveur est differe ; comme une session `deferred`, seul le retrait du serveur l'allegerait.
_LIGHT_MODES = ("deferred", "instructions")


def _definition_mode(d: dict[str, Any]) -> str:
    if not as_count(d.get("tools_loaded")):
        return "instructions"
    return "deferred" if d.get("deferred") else "full"


def _snapshot(d: dict[str, Any]) -> tuple[int, int, int]:
    """(tokens estimes, outils charges, octets) d'UNE session : jamais trois valeurs prises a des sessions differentes."""
    return as_count(d.get("tokens_est")), as_count(d.get("tools_loaded")), as_count(d.get("bytes"))


def _typical(snaps: list[tuple[int, int, int]]) -> dict[str, int]:
    """Session mediane par poids des definitions (mediane basse : une session observee, pas une moyenne)."""
    tokens, tools, nbytes = sorted(snaps)[(len(snaps) - 1) // 2] if snaps else (0, 0, 0)
    return {"tools_loaded": tools, "bytes": nbytes, "tokens_est": tokens}


def _merge_definitions(acc: dict[str, Any], row: dict[str, Any]) -> None:
    d = row.get("definitions") if isinstance(row.get("definitions"), dict) else {}
    used = [str(t) for t in row["tools_used"]] if isinstance(row.get("tools_used"), list) else []
    key = _session_key(row.get("session_key"))
    acc["sessions"].add(key)
    mode = _definition_mode(d)
    acc["modes"][mode].add(key)
    acc["snapshots"][mode].append(_snapshot(d))
    if row.get("loaded_never_called"):
        acc["never_called"].add(key)
        acc["unused_added"] += as_count(d.get("tokens_added_est"))
        acc["unused_reread"] += as_count(d.get("tokens_reread_est"))
        part = acc["unused"]["deferred" if mode in _LIGHT_MODES else "full"]
        part["sessions"].add(key)
        part["added"] += as_count(d.get("tokens_added_est"))
        part["reread"] += as_count(d.get("tokens_reread_est"))
        part["snapshots"].append(_snapshot(d))
    else:
        loaded = as_count(d.get("tools_loaded"))
        share = max(0.0, 1 - len(used) / loaded) if loaded else 0.0
        acc["idle_added"] += share * as_count(d.get("tokens_added_est"))
        acc["idle_reread"] += share * as_count(d.get("tokens_reread_est"))
    acc["tools_used"] |= set(used)
    for k in ("tokens_added_est", "tokens_reread_est"):
        acc[k] += as_count(d.get(k))


def _new_def_acc() -> dict[str, Any]:
    return {"sessions": set(), "never_called": set(), "tools_used": set(),
            "modes": {m: set() for m in ("full", *_LIGHT_MODES)}, "snapshots": {m: [] for m in ("full", *_LIGHT_MODES)},
            "unused": {m: {"sessions": set(), "added": 0, "reread": 0, "snapshots": []} for m in ("full", "deferred")},
            "tokens_added_est": 0, "tokens_reread_est": 0, "unused_added": 0, "unused_reread": 0,
            "idle_added": 0.0, "idle_reread": 0.0}


def _publish_definitions(acc: dict[str, Any]) -> dict[str, Any]:
    # * Outils et poids d'UNE session (mediane), parmi celles ou le serveur a des outils charges : des maxima pris a des
    #   sessions differentes melangeaient 108 outils complets d'une session et le poids d'une autre.
    snaps = acc["snapshots"]["full"] + acc["snapshots"]["deferred"] or acc["snapshots"]["instructions"]
    unused = {m: {"sessions": len(p["sessions"]), **_typical(p["snapshots"]), "tokens_added_est": p["added"],
                  "tokens_reread_est": p["reread"]} if p["sessions"] else None
              for m, p in acc["unused"].items()}
    return {"sessions_loaded": len(acc["sessions"]), "sessions_never_called": len(acc["never_called"]),
            **_typical(snaps), "tools_used": sorted(acc["tools_used"]),
            "tokens_added_est": acc["tokens_added_est"], "tokens_reread_est": acc["tokens_reread_est"],
            # * Differe dans toutes les sessions ou il a des outils charges : seuls leurs noms sont dans le contexte. Une
            #   session ou il n'a que ses instructions (aucun outil) ne compte pas.
            "deferred": bool(acc["modes"]["deferred"]) and not acc["modes"]["full"],
            "sessions_by_mode": {m: len(v) for m, v in acc["modes"].items()},
            # * Sessions sans appel, par mode : deja differe ou instructions seules (le retirer), complet (le differer).
            "never_called_by_mode": unused, "estimate": True,
            "method": ("octets des definitions / 4 (estimation) ; outils charges et poids : session mediane (par poids) "
                       "parmi celles ou le serveur a des outils charges")}


def _servers(tools: list[dict[str, Any]], defs: dict[str, dict[str, Any]],
             sessions_of: dict[str, set[Any]]) -> list[dict[str, Any]]:
    per: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in tools:
        per[t["server"]].append(t)
    out = []
    for server in sorted(set(per) | set(defs)):
        ts = per.get(server, [])
        d = _publish_definitions(defs[server]) if server in defs else None
        calls = sum(t["calls"] for t in ts)
        failures = sum(t["hard_errors"] + t["soft_errors"] for t in ts)
        durations = merge_durations(t["durations"] for t in ts)
        tokens = sum(t["tokens_added"] + t["tokens_reread"] for t in ts)
        def_tokens = (d["tokens_added_est"] + d["tokens_reread_est"]) if d else 0
        out.append({"server": server, "sessions": len(sessions_of.get(server, ())), "calls": calls,
                    "tools_called": len(ts), "tools_loaded": d["tools_loaded"] if d else None,
                    "hard_errors": sum(t["hard_errors"] for t in ts), "soft_errors": sum(t["soft_errors"] for t in ts),
                    "validation_errors": sum(t["validation_errors"] for t in ts),
                    "failure_rate": round(failures / calls, 4) if calls else None, "durations": durations,
                    "time_ms": durations["sum_ms"], "tokens_added": sum(t["tokens_added"] for t in ts),
                    "tokens_reread": sum(t["tokens_reread"] for t in ts), "definitions": d,
                    "tokens_rank": tokens + def_tokens,
                    "in_script_share": round(sum(t["in_script"] for t in ts) / calls, 4) if calls else None})
    out.sort(key=lambda r: (-r["tokens_rank"], -r["time_ms"], -(r["failure_rate"] or 0), r["server"]))
    return out


def merge_mcp_stats(rows_iter: Iterable[dict[str, Any]], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fusion de lignes `mcp_session_stats` (une ou plusieurs sessions) : serveurs et outils classes par tokens, puis
    temps, puis taux d'echec ; conseils avec faits et gain estime. Fonction pure, serialisable en JSON."""
    tool_acc: dict[tuple[str, str], dict[str, Any]] = {}
    def_acc: dict[str, dict[str, Any]] = {}
    sessions_of: dict[str, set[Any]] = defaultdict(set)
    for row in rows_iter:
        if not isinstance(row, dict) or not isinstance(row.get("server"), str) or not row["server"]:
            continue
        sessions_of[row["server"]].add(_session_key(row.get("session_key")))
        if row.get("tool") == ROW_DEFINITIONS:
            _merge_definitions(def_acc.setdefault(row["server"], _new_def_acc()), row)
            continue
        key = (row["server"], str(row.get("tool")))
        _merge_tool(tool_acc.setdefault(key, _new_tool_acc(row)), row)
    tools = [_publish_tool(a) for a in tool_acc.values()]
    tools.sort(key=lambda t: (-(t["tokens_added"] + t["tokens_reread"]), -t["durations"]["sum_ms"],
                              -(t["failure_rate"] or 0), t["server"], t["tool"]))
    servers = _servers(tools, def_acc, sessions_of)
    st = advice_settings(cfg)
    return {"sessions": len(set().union(*sessions_of.values())), "servers": servers, "tools": tools,
            "advice": advice(tools, servers, def_acc, st)[: st["max_advice"]], "thresholds": st, "method": METHOD}


# ---------------------------------------------------------------------------------------------- conseils
def _ms(v: Any) -> str:
    from agentwatch.detectors.repeated_calls import fmt_duration
    return "inconnu" if v is None else fmt_duration(float(v) / 1000)


def _not_computable(reason: str) -> dict[str, Any]:
    return {"kind": SV.KIND, "unit": SV.UNIT, **{k: None for k in SV.NUMERIC_FIELDS}, "method": f"non chiffrable : {reason}"}


def _definition_estimate(added: float, reread: float, basis: str) -> dict[str, Any]:
    """Definitions retirees du contexte : ajoutees (non mises en cache) = bas et haut ; relues ensuite (lues en cache au
    plus) en plus dans le total haut. Cout non calcule : le modele n'est pas garde par serveur."""
    a, r = round(added), round(reread)
    return {"kind": SV.KIND, "unit": SV.UNIT, "uncached_low": a, "uncached_high": a, "cached_low": 0, "cached_high": r,
            "total_low": a, "total_high": a + r, "time_ms_low": None, "time_ms_high": None, "cost_usd_low": None,
            "cost_usd_high": None,
            "method": (f"estimation : {basis} ; octets des definitions / 4 ; ajoutees au contexte (bas et haut, entree non "
                       "mise en cache) ; relues par les requetes suivantes (haut du total, entree lue en cache au plus) ; "
                       "temps et cout non calcules")}


def _tool_advice(t: dict[str, Any], st: dict[str, Any]) -> list[dict[str, Any]]:
    name = f"{t['server']}/{t['tool']}"
    out: list[dict[str, Any]] = []
    sv = t["savings"]
    dur = t["durations"]

    def add(kind: str, text: str, evidence: dict[str, Any], saving: dict[str, Any] | None, reason: str) -> None:
        out.append({"server": t["server"], "tool": t["tool"], "kind": kind, "text_fr": text,
                    "evidence": {"calls": t["calls"], "sessions": t["sessions"], **evidence},
                    "savings": saving or _not_computable(reason)})

    p = t["polling"]
    if p.get("round_trips"):
        add("polling", (f"{name} est sonde en boucle : {p['round_trips']} reprise(s) ont coute un aller-retour du modele "
                        f"({p.get('groups', 0)} groupe(s), {p.get('calls', 0)} appels). Cote serveur : une attente bloquante "
                        "(rend la main au changement d'etat, avec delai maximal) ou un outil de tache asynchrone (lancer, "
                        "puis attendre la fin en un seul appel)."),
            {"polling": p, "p95_ms": dur["p95_ms"]}, sv.get("polling"),
            "aucune reprise retirable mesuree : chaque reprise a vu l'etat changer, suit une modification ou une consigne, "
            "ou est un retour de l'attente bloquante")
    elif dur["count"] >= st["slow_min_calls"] and (dur["p95_ms"] or 0) >= st["slow_p95_ms"]:
        add("slow_calls", (f"{name} est lent : p95 {_ms(dur['p95_ms'])} (mediane {_ms(dur['median_ms'])}) sur {dur['count']} "
                           "appels mesures ; l'agent attend pendant ce temps. Cote serveur : un outil de tache asynchrone "
                           "(lancer, suivre, attendre en un appel bloquant) ou une progression rendue en cours de route."),
            {"durations": {k: dur[k] for k in ("count", "median_ms", "p95_ms", "max_ms", "sum_ms", "basis")}}, None,
            "une duree d'appel ne se convertit pas en tokens ; le gain depend du travail fait pendant l'attente")
    vt = t["visible_tokens"]
    if vt["large"]:
        add("large_outputs", (f"{name} rend de grosses sorties au modele : {vt['large']} au-dela du seuil d'alerte (dont "
                              f"{vt['huge']} au-dela du seuil fort), jusqu'a {vt['max']} tokens ; {t['tokens_added']} tokens "
                              f"ajoutes au contexte, relus {t['tokens_reread']} fois en tout. Cote serveur : pagination, "
                              "selection des champs, une taille par defaut plus petite ou un resume."),
            {"visible_tokens": vt, "tokens_added": t["tokens_added"], "tokens_reread": t["tokens_reread"],
             "truncated": t["truncated"]}, sv.get("large_outputs"), "sorties non mesurees")
    soft, valid = t["soft_errors"], t["validation_errors"]
    errors = soft + valid
    if errors >= st["min_errors"] and t["calls"] and errors / t["calls"] >= st["min_error_share"]:
        parts = []
        if valid:
            parts.append(f"{valid} entree(s) refusee(s) par la validation : rendre le schema explicite (types, valeurs "
                         "permises, exemples), donner une valeur par defaut aux parametres optionnels, et nommer le "
                         "parametre fautif dans l'erreur")
        if soft:
            parts.append(f"{soft} reponse(s) sans isError dont le texte ressemble a une erreur (heuristique, a verifier : "
                         "un contenu lu, comme un journal, peut en contenir) ; pour de vrais echecs, renvoyer isError=true "
                         "avec un code stable et la correction attendue")
        add("error_contract", f"{name} : " + " ; ".join(parts) + ".",
            {"hard_errors": t["hard_errors"], "soft_errors": soft, "validation_errors": valid,
             "failure_rate": t["failure_rate"]}, sv.get("errors"),
            "echecs doux seulement : le contrat d'erreur ne retire aucun appel, il evite une mauvaise lecture du resultat")
    ids = t["id_series"]
    if ids.get("series"):
        add("batch_parameter", (f"{name} est rappele avec un identifiant different dans des reponses successives du modele "
                                f"({ids['series']} serie(s), {ids['calls']} appels, {ids['round_trips']} aller(s)-retour(s) "
                                "evitable(s)) : un parametre de lot (liste d'identifiants) ferait le meme travail en un appel."),
            {"id_series": ids}, sv.get("id_series"), "series non mesurees")
    pg = t["pagination"]
    if pg.get("loops"):
        add("pagination", (f"{name} est lu page par page, une page par reponse du modele ({pg['loops']} boucle(s), "
                           f"{pg['calls']} pages) : une taille de page par defaut plus grande, un parametre pour tout rendre "
                           "(avec plafond) ou un resume."),
            {"pagination": pg}, sv.get("pagination"), "boucles non mesurees")
    return out


def _server_advice(server: dict[str, Any], acc: dict[str, Any], st: dict[str, Any]) -> list[dict[str, Any]]:
    d = server.get("definitions")
    if not d:
        return []
    name = server["server"]
    out = []
    loaded, never = d["sessions_loaded"], d["sessions_never_called"]
    if never and (server["calls"] == 0 or never * 2 >= loaded):
        # * Un conseil par mode des sessions sans appel : differer ne gagne rien la ou le serveur l'est deja (ou n'a que
        #   ses instructions) ; seul son retrait y enleve noms d'outils et instructions.
        split = d.get("never_called_by_mode") or {}
        for mode in ("full", "deferred"):
            part = split.get(mode)
            if not part:
                continue
            head = (f"{name} est charge dans {loaded} session(s) et n'est jamais appele dans {never} d'entre elles ; dans "
                    f"{part['sessions']} de ces sessions, ")
            if mode == "deferred":
                text = head + (f"il est deja differe ou n'a que ses instructions ({part['tools_loaded']} outils deja differes, "
                               f"~{part['tokens_est']} tokens de noms d'outils et d'instructions par session, mediane, "
                               "estimation) : le retirer de la configuration (ou le deconnecter) dans les projets qui ne "
                               "s'en servent pas.")
            else:
                text = head + (f"ses definitions sont chargees en entier ({part['tools_loaded']} outils, "
                               f"~{part['tokens_est']} tokens de definitions par session, mediane, estimation) : le "
                               "differer (chargement a la demande, recherche d'outils) ou le retirer de la configuration "
                               "des projets qui ne s'en servent pas.")
            out.append({"server": name, "tool": None, "kind": "unused_server", "text_fr": text,
                        "evidence": {"sessions_loaded": loaded, "sessions_never_called": never, "calls": server["calls"],
                                     "sessions": part["sessions"], "tools_loaded": part["tools_loaded"],
                                     "tokens_est": part["tokens_est"], "deferred": mode == "deferred"},
                        "savings": _definition_estimate(part["tokens_added_est"], part["tokens_reread_est"],
                                                        f"definitions retirees des {part['sessions']} session(s) sans appel "
                                                        + ("ou il est deja differe ou reduit a ses instructions"
                                                           if mode == "deferred" else "ou il est charge en entier"))})
    used = len(d["tools_used"])
    if (server["calls"] and not d.get("deferred") and d["tools_loaded"] >= 2 and d["tokens_est"] >= st["heavy_definition_tokens"]
            and used / d["tools_loaded"] <= st["max_used_share"]):
        text = (f"{name} charge {d['tools_loaded']} outils (~{d['tokens_est']} tokens de definitions, estimation) pour "
                f"{used} utilise(s) : decouper le serveur (profil d'outils essentiels) ou s'appuyer sur la recherche "
                "d'outils (definitions chargees a la demande).")
        out.append({"server": name, "tool": None, "kind": "heavy_definitions", "text_fr": text,
                    "evidence": {"tools_loaded": d["tools_loaded"], "tools_used": used, "tokens_est": d["tokens_est"],
                                 "tokens_reread_est": d["tokens_reread_est"], "sessions_loaded": loaded},
                    "savings": _definition_estimate(acc["idle_added"], acc["idle_reread"],
                                                    "part des definitions des outils jamais appeles (poids egal par outil "
                                                    "suppose) dans les sessions ou le serveur sert")})
    return out


def advice(tools: list[dict[str, Any]], servers: list[dict[str, Any]], defs: dict[str, dict[str, Any]],
           st: dict[str, Any]) -> list[dict[str, Any]]:
    """Conseils, du plus gros gain estime (borne haute) au plus petit ; sans gain chiffre, dans l'ordre des outils."""
    out: list[dict[str, Any]] = []
    for t in tools:
        out += _tool_advice(t, st)
    for s in servers:
        if s["server"] in defs:
            out += _server_advice(s, defs[s["server"]], st)
    return sorted(out, key=lambda a: -(a["savings"].get("uncached_high") or 0))


# ---------------------------------------------------------------------------------------------- sessions, rendu
def mcp_section(view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Section `mcp` du rapport de session : lignes (fusionnables avec d'autres sessions) et leur fusion."""
    rows = mcp_session_stats(view, cfg)
    return {"measured": bool(rows), "rows": rows, **merge_mcp_stats(rows, cfg)}


def mcp_part(view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Ce que `agentwatch mcp` garde d'une session : client, premiere et derniere heure, lignes `mcp_session_stats`.
    Objet JSON simple, garde par session (reports/derived_cache.py)."""
    return {"client": view.client, "first_time": view.first_time, "last_time": view.last_time,
            "rows": mcp_session_stats(view, cfg)}


def mcp_rollup(views: Iterable[SessionView], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Serveurs MCP sur plusieurs sessions (`agentwatch mcp`) : lignes de chaque session fusionnees. Les vues sont lues
    une a une (un generateur suffit) ; seules leurs lignes sont gardees."""
    return mcp_rollup_parts((mcp_part(v, cfg) for v in views), cfg)


def mcp_rollup_parts(parts: Iterable[dict[str, Any]], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Comme `mcp_rollup`, a partir des parties `mcp_part` de chaque session (relues sans recharger les sessions)."""
    rows: list[dict[str, Any]] = []
    sessions = with_mcp = 0
    clients: Counter[str] = Counter()
    first = last = None
    for p in parts:
        sessions += 1
        part = p["rows"]
        if not part:
            continue
        with_mcp += 1
        clients[p["client"]] += 1
        rows += part
        if p["first_time"] and (first is None or p["first_time"] < first):
            first = p["first_time"]
        if p["last_time"] and (last is None or p["last_time"] > last):
            last = p["last_time"]
    merged = merge_mcp_stats(rows, cfg)
    return {"sessions_read": sessions, "sessions_with_mcp": with_mcp, "clients": dict(clients),
            "first_time": first, "last_time": last, **merged}


def _n(v: Any) -> str:
    return "-" if v is None else f"{int(round(v)):,}".replace(",", " ")


def _pct(v: Any) -> str:
    return "-" if v is None else f"{100 * float(v):.0f} %"


def _cell(v: Any, limit: int = 50) -> str:
    s = str(v).replace("|", "\\|").replace("\n", " ")
    return s if len(s) <= limit else s[:limit] + "..."


_ADVICE_FR = {"polling": "sondage", "slow_calls": "appels lents", "large_outputs": "grosses sorties",
              "error_contract": "echecs", "batch_parameter": "parametre de lot", "pagination": "pagination",
              "unused_server": "serveur inutilise", "heavy_definitions": "definitions lourdes"}


def mcp_sections(data: dict[str, Any], heading: str = "##", top_tools: int | None = None) -> list[str]:
    """Conseils, serveurs, outils et definitions (sortie de `merge_mcp_stats` ou de `mcp_rollup`) en Markdown."""
    out: list[str] = []
    adv = data.get("advice") or []
    out += [f"{heading} Conseils", ""]
    if not adv:
        out += ["Aucun conseil : aucun seuil franchi dans les donnees lues.", ""]
    for i, a in enumerate(adv, 1):
        where = f"{a['server']}/{a['tool']}" if a.get("tool") else a["server"]
        out.append(f"{i}. **{_cell(where, 80)}** ({_ADVICE_FR.get(a['kind'], a['kind'])}) : {a['text_fr']}")
        out.append(f"   {SV.range_text(a.get('savings'))}")
    out.append("")
    servers = data.get("servers") or []
    if servers:
        out += [f"{heading} Serveurs", "",
                "| Serveur | Sessions | Appels | Outils appeles / charges | Echecs (durs, doux, validation) | Duree cumulee | "
                "Mediane | p95 | Tokens ajoutes | Relus | Definitions (estimation) | Dans un script |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for s in servers:
            d = s.get("definitions")
            dur = s["durations"]
            defs = f"~{_n(d['tokens_est'])} tokens, {d['sessions_loaded']} session(s)" if d else "-"
            out.append(f"| {_cell(s['server'], 40)} | {s['sessions']} | {_n(s['calls'])} | {s['tools_called']} / "
                       f"{s['tools_loaded'] if s['tools_loaded'] is not None else '?'} | {s['hard_errors']}, {s['soft_errors']}, "
                       f"{s['validation_errors']} ({_pct(s['failure_rate'])}) | {_ms(dur['sum_ms'] if dur['count'] else None)} | "
                       f"{_ms(dur['median_ms'])} | {_ms(dur['p95_ms'])} | {_n(s['tokens_added'])} | {_n(s['tokens_reread'])} | "
                       f"{defs} | {_pct(s['in_script_share'])} |")
        out.append("")
    tools = data.get("tools") or []
    if tools:
        cap = top_tools or (data.get("thresholds") or {}).get("top_tools") or ADVICE_DEFAULTS["top_tools"]
        out += [f"{heading} Outils", "",
                "| Outil | Sessions | Appels | Echecs (durs, doux, validation) | Mediane | p95 | Max | Dans un script | "
                "readOnlyHint | Plus grosse sortie vue (tokens) | Tokens ajoutes | Relus |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for t in tools[:cap]:
            dur = t["durations"]
            out.append(f"| {_cell(t['server'] + '/' + t['tool'], 60)} | {t['sessions']} | {_n(t['calls'])} | "
                       f"{t['hard_errors']}, {t['soft_errors']}, {t['validation_errors']} | {_ms(dur['median_ms'])} | "
                       f"{_ms(dur['p95_ms'])} | {_ms(dur['max_ms'])} | {_pct(t['in_script_share'])} | "
                       f"{_pct(t['read_only_share'])} | {_n(t['visible_tokens']['max'])} | {_n(t['tokens_added'])} | "
                       f"{_n(t['tokens_reread'])} |")
        if len(tools) > cap:
            rest = tools[cap:]
            out.append(f"| *{len(rest)} autre(s) outil(s)* | | {_n(sum(t['calls'] for t in rest))} | | | | | | | | "
                       f"{_n(sum(t['tokens_added'] for t in rest))} | {_n(sum(t['tokens_reread'] for t in rest))} |")
        out.append("")
    loaded = [s for s in servers if s.get("definitions")]
    if loaded:
        out += [f"{heading} Definitions chargees (estimation : octets / 4)", "",
                "| Serveur | Sessions ou il est charge | Jamais appele dans | Outils charges | Outils utilises | "
                "Tokens de definitions | Ajoutes au contexte | Relus |", "|---|---|---|---|---|---|---|---|"]
        for s in loaded:
            d = s["definitions"]
            out.append(f"| {_cell(s['server'], 40)} | {d['sessions_loaded']} | {d['sessions_never_called']} | {d['tools_loaded']} | "
                       f"{len(d['tools_used'])} | ~{_n(d['tokens_est'])} | ~{_n(d['tokens_added_est'])} | "
                       f"~{_n(d['tokens_reread_est'])} |")
        out.append("")
    method = data.get("method") or METHOD
    out += [f"{heading} Methode", ""] + [f"- {v}" for v in method.values()] + [""]
    return out


def render_mcp_markdown(rollup: dict[str, Any]) -> str:
    """Rapport `agentwatch mcp` : sessions lues, conseils, serveurs, outils, definitions, methode."""
    clients = ", ".join(f"{k} {v}" for k, v in sorted((rollup.get("clients") or {}).items())) or "aucun"
    lines = ["# AgentWatch - serveurs MCP", "",
             f"- Sessions lues : {rollup.get('sessions_read', 0)} ; avec des appels ou des definitions MCP : "
             f"{rollup.get('sessions_with_mcp', 0)} ({clients})",
             f"- Periode : {rollup.get('first_time') or '?'} -> {rollup.get('last_time') or '?'}",
             "- Les gains sont des ESTIMATIONS (fourchette basse a haute, entree non mise en cache + sortie) ; les "
             "definitions sont estimees depuis leurs octets.", ""]
    if not rollup.get("servers"):
        lines += ["Aucun appel ni definition MCP dans les sessions lues.", ""]
        return "\n".join(lines)
    lines += mcp_sections(rollup, "##")
    return "\n".join(lines)
