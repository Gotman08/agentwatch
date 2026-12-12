"""Analyse des sessions en arriere-plan : resultats par session stockes pour des requetes rapides.

# * Debounce par session : une session vivante (evenements recents) est reanalysee au plus toutes les 2 s sous
#   2 000 appels, 10 s jusqu'a 10 000, 30 s au-dela ; une session inactive est analysee une fois, quand sa lecture
#   est stable. La session affichee passe en premier.
# * Deux boucles d'analyse partagent la file (`busy` : une session n'est jamais analysee deux fois a la fois) : la
#   principale prend tout, la seconde seulement les petites sessions (`max_size`). Une grosse session vivante
#   (3 s d'analyse a 5 000 appels) ne retarde plus les petites de toute sa duree.
# * Une erreur ne fige jamais une session : nouvel essai avec delai croissant, efface par toute nouvelle revision.
# * Nouvelle version ou API d'analyse apparue : toutes les sessions sont recalculees en arriere-plan.
# * Les API d'analyse A1 (tokens, timing, arbre d'agents, MCP, gains, formes) sont importees si elles existent ;
#   sinon la section est marquee "indisponible" et le reste de l'analyse est publie.
"""
from __future__ import annotations

import importlib
import json
import math
import threading
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

from agentwatch import __version__
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import SessionView, build_session
from agentwatch.detectors import run_detectors
from agentwatch.detectors.base import tokens_of
from agentwatch.reports.feedback import FEEDBACK_FILENAME, load_feedback
from agentwatch.reports.json_report import build_report
from agentwatch.reports.labels import agent_labels
from agentwatch.reports.stats import compute_stats, coverage_matrix, session_tokens

from .storage import FAILED_STATUSES, NO_PROJECT_NAME, ConsoleDB, bump_generation, encode, identity, pack

# * Sections du rapport fournies par l'analyse (contrat A1) : nom -> (module, fonction de la vue).
SECTIONS: dict[str, tuple[str, str]] = {
    "tokens": ("agentwatch.reports.tokens", "token_breakdown"),
    "timing": ("agentwatch.reports.timing", "session_timing"),
    "agent_tree": ("agentwatch.reports.agents_tree", "agent_tree"),
    "mcp": ("agentwatch.reports.mcp_report", "mcp_session_stats"),
}
SHAPES = ("agentwatch.reports.proposals", "session_shapes")
SAVINGS = ("agentwatch.reports.savings", "estimate_finding")
UNION = ("agentwatch.reports.savings", "estimate_union")
SAVINGS_NOTE = ("Potentiel = gain estime de l'ensemble des signalements actifs (hors faux positifs), chaque appel et chaque "
                "reponse du modele comptes une fois, comme dans le rapport et les tendances ; estimation.")
LANES = ("agentwatch.reports.timing", "lane_intervals")
MCP_ROWS = SECTIONS["mcp"]
UNAVAILABLE = "indisponible"
# * Sections gardees a part (session_sections) pour la page d'une session, sans decompresser le rapport complet.
STORED_SECTIONS = ("tokens", "timing", "agent_tree")
# * Resume d'un signalement (findings.data) : listes coupees, valeurs geantes remplacees par leur taille.
BRIEF_LIST = 20
BRIEF_VALUE_BYTES = 16_384
# * A incrementer quand le contenu publie par session change : les sessions deja analysees sont recalculees.
# * 2 : sections, intervalles du Gantt, ventilation des tokens et signalements complets stockes a part.
# * 3 : reconstructions du cache par session (token_rows, dimension `cache`) pour la page Tokens.
# * 4 : intervalles du Gantt reduits aux champs dessines (LANE_FIELDS).
# * 5 : total_tokens a definition unique (non cache + lu en cache + sortie) ; analyse bornee gardant les marqueurs
#   de session et les releves de tokens, debut de session lu dans la base.
# * 6 : instructions MCP de Claude Code rangees sous le prefixe des outils de leur serveur, champ `deferred` des
#   definitions (outils deja differes).
# * 7 : potentiel de la session = union des signalements actifs (comme le rapport) ; reconstructions du cache Codex
#   et tarif 5 min / 1 h des reconstructions Claude ; parts calculees d'entree et de sortie sommees a part ; gains de
#   sondage limites a ce que le remede retire (signalements G, lignes MCP) ; reglages de fil appliques apres coup et
#   totaux de fil Codex hors des bornes de session et des couloirs (duree murale, inactivite) ; tokens d'un fil Codex
#   pagine sommes sur ses pages (`session_tokens`) ; analyse bornee coupee par appel entier, appels et erreurs hors
#   fenetre comptes dans les totaux ; liens exacts des sous-agents de workflow et des fils spawn_agent ; signalements
#   D (suites par tour, motif et plage choisis), E (rattachement par nom), A et G (outils MCP qui modifient) et formes
#   de session (consignes d'orchestrateur, messages JSON ecartes) recalcules.
# * 8 : appels hors fenetre d'une analyse bornee comptes par agent et call_id (copie d'un appel termine rejouee par un
#   sous-agent fourche : appel ouvert, comme dans l'analyse complete) ; demandes de compaction hors du parcours des
#   fenetres du cache ; heures tirees des nanosecondes ; issue des exec Codex en echec sur l'appel ; cause d'erreur
#   relue dans le transcript Claude Code ; mcp_update_check et mcp_update_status lus comme des lectures.
WORKER_VERSION = 8
# * Boucle d'analyse sans session en attente : seul un reveil apporte du travail ; ce tour n'est qu'un filet (au repos,
#   chaque tour coute une requete et une connexion, quatre fois par seconde avec deux boucles a 0,5 s).
IDLE_WAIT_S = 5.0
# * Attente quand une session attend sans date connue (plan pas encore calcule) ; plancher d'une attente datee.
BUSY_WAIT_S = 0.5
MIN_WAIT_S = 0.05
# * Champs d'un intervalle gardes pour le Gantt : moitie moins de volume et de decodage pour une session de 20 000
#   intervalles. Le reste (identifiant de reponse, source de la duree...) est dans le detail de l'appel.
LANE_FIELDS = ("kind", "key", "agent_id", "start_ns", "end_ns", "start_known", "category", "tool", "mcp_server",
               "mcp_tool", "status", "model", "tokens", "output_bytes", "input", "output")

DEFAULTS: dict[str, Any] = {
    "live_window_s": 600,             # evenement plus recent que cela : session vivante
    "settle_s": 2.0,                  # session inactive : analysee quand sa lecture n'a pas bouge depuis ce delai
    "intervals_s": [2, 10, 30],       # intervalle minimal entre deux analyses d'une session vivante, par taille
    "size_thresholds": [2000, 10000],  # bornes en appels des tailles petite / moyenne
    "retry_base_s": 5,
    "retry_max_s": 600,
    "focus_s": 60,                    # duree de priorite d'une session ouverte dans l'interface
}


DEFAULT_EVENT_LIMIT = 50000


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _valid_setting(value: Any, default: Any) -> bool:
    if isinstance(default, list):
        return isinstance(value, list) and len(value) == len(default) and all(_number(v) for v in value)
    return _number(value)


def settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """Reglages de la console (cle `console` de config.json), avec les valeurs par defaut ci-dessus.

    # ! Une valeur mal formee (type, longueur de liste) arretait l'analyse en silence ou empechait la console de
    #   demarrer : elle est remplacee par sa valeur par defaut et signalee dans `warnings` (page Sante).
    """
    raw = cfg.get("console") if isinstance(cfg.get("console"), dict) else {}
    out, warnings = dict(DEFAULTS), []
    for key, default in DEFAULTS.items():
        if key not in raw:
            continue
        if _valid_setting(raw[key], default):
            out[key] = raw[key]
        else:
            warnings.append(f"console.{key} invalide ({str(raw[key])[:60]}) : valeur par defaut {default} utilisee.")
    limit = raw.get("analysis_event_limit") or cfg.get("console_analysis_event_limit") or DEFAULT_EVENT_LIMIT
    if not _number(limit):
        warnings.append(f"console.analysis_event_limit invalide ({str(limit)[:60]}) : {DEFAULT_EVENT_LIMIT} utilise.")
        limit = DEFAULT_EVENT_LIMIT
    out["event_limit"] = max(100, int(limit))
    out["warnings"] = warnings
    return out


def optional(module: str, name: str) -> Callable[..., Any] | None:
    """Fonction d'un module d'analyse s'il existe dans cette version, sinon None (jamais d'exception).

    # ! Un module present mais casse a l'import (erreur de syntaxe, dependance absente) donne aussi None : la
    #   console demarre et la section est indisponible, au lieu d'arreter toute l'analyse.
    """
    try:
        return getattr(importlib.import_module(module), name)
    except Exception:  # noqa: BLE001
        return None


def analysis_signature() -> str:
    """Ce qui determine les resultats publies : version d'AgentWatch, de ce module et API d'analyse presentes."""
    apis = [f"{module}.{func}" for module, func in (*SECTIONS.values(), SHAPES, SAVINGS, LANES) if optional(module, func)]
    return encode({"agentwatch": __version__, "worker": WORKER_VERSION, "apis": apis})


def run_section(name: str, view: SessionView, report: dict[str, Any]) -> tuple[Any, dict[str, str]]:
    if report.get(name) is not None:
        return report[name], {"status": "ok", "source": "build_report"}
    module, func = SECTIONS[name]
    fn = optional(module, func)
    if fn is None:
        return None, {"status": UNAVAILABLE, "detail": f"{module}.{func} absent de cette version"}
    try:
        return fn(view), {"status": "ok", "source": f"{module}.{func}"}
    except Exception as exc:  # noqa: BLE001 - une section en echec ne bloque pas le reste de l'analyse
        return None, {"status": "erreur", "detail": f"{type(exc).__name__}: {exc}"[:300]}


def ms(ns: Any) -> int | None:
    return ns // 1_000_000 if isinstance(ns, int) and not isinstance(ns, bool) and ns > 0 else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _total(rows: list[dict[str, Any]], key: str) -> int | None:
    """Somme d'un champ ; None s'il n'est connu pour aucune ligne (absent n'est pas zero)."""
    values = [r[key] for r in rows if r[key] is not None]
    return sum(values) if values else None


# ---------------------------------------------------------------------- extraction
def request_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Releves par requete du modele (contrat C1, et releves par reponse Codex), dedoublonnes, dans l'ordre."""
    rows, seen = [], set()
    for ev in events:
        usage = ev.get("usage")
        if ev.get("phase") != S.PHASE_USAGE or not isinstance(usage, dict) or usage.get("scope") != "response":
            continue
        if (ev.get("evidence") or {}).get("inherited_from_parent"):
            continue
        key = (usage.get("thread_id"), usage.get("agent_id"), usage.get("response_id") or ev.get("event_id"))
        if key in seen:
            continue
        seen.add(key)
        at_ns = _int(ev.get("received_time_ns"))
        rows.append({"agent_id": ev.get("agent_id") or usage.get("agent_id"), "model": ev.get("model"),
                     "at_ms": ms(at_ns), "at_ns": at_ns if at_ns and at_ns > 0 else None,
                     "latency_ms": _int(usage.get("latency_ms")),
                     "input_tokens": _int(usage.get("input_tokens")), "cached_input": _int(usage.get("cached_input_tokens")),
                     "cache_write": _int(usage.get("cache_write_input_tokens")),
                     "output_tokens": _int(usage.get("output_tokens")), "response_id": usage.get("response_id")})
    rows.sort(key=lambda r: r["at_ms"] or 0)
    return rows


def token_totals(tokens: Any, requests: list[dict[str, Any]], view: SessionView) -> dict[str, Any]:
    """Totaux de la session : section tokens (A1) > somme des releves par requete > releve de session historique.

    # * total_tokens a une seule definition, quelle que soit la source : entree non mise en cache + entree lue en
    #   cache + sortie (all_tokens de token_breakdown). Son `total` a lui est l'unite des gains, sans lecture en cache.
    """
    totals = _source_totals(tokens, requests, view)
    parts = [totals[k] for k in ("uncached_input", "cached_input", "output_tokens") if totals[k] is not None]
    totals["total_tokens"] = sum(parts) if parts else None
    return totals


def _source_totals(tokens: Any, requests: list[dict[str, Any]], view: SessionView) -> dict[str, Any]:
    if isinstance(tokens, dict) and tokens.get("measured") and isinstance(tokens.get("totals"), dict):
        t = tokens["totals"]
        return {"uncached_input": _int(t.get("uncached_input")), "cached_input": _int(t.get("cached_input")),
                "cache_write": _int(t.get("cache_write")), "output_tokens": _int(t.get("output")),
                "cost_usd": t.get("cost_usd_est"), "tokens_source": "token_breakdown"}
    if requests:
        inp, cached, write, out = (_total(requests, key) for key in ("input_tokens", "cached_input", "cache_write",
                                                                     "output_tokens"))
        return {"uncached_input": None if inp is None else inp - (cached or 0), "cached_input": cached,
                "cache_write": write, "output_tokens": out, "cost_usd": None, "tokens_source": "requests"}
    session = session_tokens(view)
    if not session:
        return {"uncached_input": None, "cached_input": None, "cache_write": None, "output_tokens": None,
                "cost_usd": None, "tokens_source": None}
    if session.get("source") == "codex:rollout":
        return {"uncached_input": _int(session.get("uncached_input_tokens")),
                "cached_input": _int(session.get("cached_input_tokens")), "cache_write": None,
                "output_tokens": _int(session.get("output_tokens")), "cost_usd": None, "tokens_source": "session_usage"}
    # * Transcript Claude : input_tokens est deja l'entree non mise en cache ; la creation de cache en fait partie.
    write = _int(session.get("cache_creation_tokens"))
    uncached = _int(session.get("input_tokens"))
    return {"uncached_input": None if uncached is None else uncached + (write or 0),
            "cached_input": _int(session.get("cache_read_tokens")), "cache_write": write,
            "output_tokens": _int(session.get("output_tokens")), "cost_usd": None, "tokens_source": "session_usage"}


def call_rows(view: SessionView, sid: str) -> list[dict[str, Any]]:
    rows = []
    for call in view.calls:
        data = asdict(call)
        timeline = call.agent_key not in view.timing_unreliable_agents
        duration = timeline or not str(call.duration_source or "").startswith("reconstructed")
        data.update(id=identity(sid + "\0" + call.key), session=sid, label=call.label, order_ns=call.order_ns,
                    timeline_reliable=timeline, duration_reliable=duration, tokens=tokens_of(call))
        rows.append(data)
    return rows


def agent_rows(tree: Any, view: SessionView) -> list[dict[str, Any]]:
    """Agents de la session : arbre A1 aplati s'il existe, sinon agents observes par la correlation."""
    if isinstance(tree, dict) and tree.get("id"):
        rows, stack = [], [(tree, None)]
        while stack:
            node, parent = stack.pop()
            data = {k: v for k, v in node.items() if k != "children"}
            rows.append({"agent_id": str(node["id"]), "parent_id": parent, "label": node.get("label"),
                         "agent_type": node.get("agent_type"), "model": node.get("model"), "calls": _int(node.get("calls")),
                         "first_ms": ms(node.get("first_ns")), "last_ms": ms(node.get("last_ns")), "data": data})
            stack.extend((child, str(node["id"])) for child in reversed(node.get("children") or []) if isinstance(child, dict))
        return rows
    infos = {a.agent_id: a for a in view.agent_infos}
    labels = agent_labels(view.agents, [asdict(a) for a in view.agent_infos])
    spans: dict[str, list[int]] = {}
    counts: Counter[str] = Counter()
    for call in view.calls:
        counts[call.agent_key] += 1
        if call.order_ns:
            span = spans.setdefault(call.agent_key, [call.order_ns, call.order_ns])
            span[0], span[1] = min(span[0], call.order_ns), max(span[1], call.end_ns or call.order_ns)
    rows = []
    for aid in dict.fromkeys(["main", *view.agents, *infos]):
        info = infos.get(aid)
        span = spans.get(aid) or [None, None]
        rows.append({"agent_id": aid, "parent_id": None if aid == "main" else (info.parent_agent_id if info else None) or "main",
                     "label": labels.get(aid), "agent_type": info.agent_type if info else None,
                     "model": (info.model if info else None) or (view.model if aid == "main" else None),
                     "calls": counts.get(aid, 0), "first_ms": ms(span[0]), "last_ms": ms(span[1]),
                     "data": asdict(info) if info else {"agent_id": aid}})
    return rows


def mcp_rows(section: Any, view: SessionView) -> list[dict[str, Any]]:
    """Lignes mcp_session_stats (A1) : la section du rapport si c'est deja cette liste, sinon l'API appelee ici."""
    rows = section
    if not isinstance(rows, list):
        fn = optional(*MCP_ROWS)
        try:
            rows = fn(view) if fn else []
        except Exception:  # noqa: BLE001 - le statut de la section dit deja si l'API a echoue
            rows = []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def finding_rows(report: dict[str, Any], findings: list[Any], view: SessionView) -> list[dict[str, Any]]:
    """Signalements du rapport, chacun avec son estimation de gain (`savings`) quand l'analyse la fournit."""
    estimate = optional(*SAVINGS)
    by_id = {f.finding_id: f for f in findings}
    rows = []
    for item in report.get("findings") or []:
        if item.get("savings") is None and estimate and item.get("finding_id") in by_id:
            try:
                item["savings"] = estimate(by_id[item["finding_id"]], view)
            except Exception:  # noqa: BLE001 - estimation absente plutot qu'une analyse perdue
                item["savings"] = None
        savings = item.get("savings") if isinstance(item.get("savings"), dict) else {}
        rows.append({"id": item.get("finding_id"), "rule_id": item.get("rule_id"), "kind": item.get("kind"),
                     "confidence": item.get("confidence"), "title": item.get("title"),
                     "savings_low": _int(savings.get("uncached_low")), "savings_high": _int(savings.get("uncached_high")),
                     "false_positive": (item.get("feedback") or {}).get("mark") == "false-positive", "data": item})
    return rows


def union_savings(report: dict[str, Any], findings: list[Any], found: list[dict[str, Any]], view: SessionView,
                  cfg: dict[str, Any]) -> tuple[int | None, int | None]:
    """Potentiel de la session (bas, haut) : gain estime de l'UNION des signalements actifs, chaque appel et chaque
    reponse du modele comptes une fois. C'est celui du rapport (`finding_cost_union`, memes avis de faux positif) ;
    recalcule par `estimate_union` si le rapport ne le porte pas.

    # ! La somme des estimations par signalement, plafonnee par les tokens de la session, comptait deux fois les appels
    #   communs : 178 a 5 440 tokens dans la console pour 01a11551, contre 178 a 3 158 dans `agentwatch report`.
    """
    est = (report.get("finding_cost_union") or {}).get("savings_estimate")
    if not isinstance(est, dict):
        fn = optional(*UNION)
        kept = {f["id"] for f in found if not f["false_positive"]}
        try:
            est = fn(view, [f for f in findings if f.finding_id in kept], cfg) if fn else None
        except Exception:  # noqa: BLE001 - potentiel inconnu plutot qu'une analyse perdue
            est = None
    if not isinstance(est, dict):
        return None, None
    return _int(est.get("uncached_low")), _int(est.get("uncached_high"))


def brief_finding(item: dict[str, Any]) -> dict[str, Any]:
    """Resume d'un signalement pour les listes : le detail complet est garde a part (finding_details).

    # * Les scenarios de remplacement pesent jusqu'a quelques Mo par signalement : seul leur nombre est garde ; une
    #   liste longue est coupee (avec son total), une valeur encore trop grosse est remplacee par sa taille.
    """
    out: dict[str, Any] = {}
    for key, value in item.items():
        if key == "replacement_analysis" and isinstance(value, dict) and "scenarios" in value:
            scenarios = value["scenarios"]
            value = {k: v for k, v in value.items() if k != "scenarios"}
            value["scenarios_count"] = len(scenarios) if isinstance(scenarios, list) else None
        if isinstance(value, list) and len(value) > BRIEF_LIST:
            out[f"{key}_total"] = len(value)
            value = value[:BRIEF_LIST]
        size = len(encode(value))
        out[key] = value if size <= BRIEF_VALUE_BYTES else {"omitted": True, "bytes": size}
    out["brief"] = True
    return out


def _call_lane(c: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "call", "key": c["key"], "agent_id": c["agent_id"] or "main", "start_ns": c["start_ns"] or c["end_ns"],
            "end_ns": c["end_ns"], "category": c["category"], "tool": c["tool_name"], "mcp_server": c["mcp_server"],
            "mcp_tool": c["mcp_tool"], "status": c["status"], "model": c["model_observed"] or c["model"],
            "output_bytes": c["output_size_bytes"], "tokens": c["tokens"]}


def _request_lane(r: dict[str, Any]) -> dict[str, Any]:
    # * Fin = horodatage du releve ; debut = fin - latence quand le client la donne, sinon un instant (debut inconnu).
    end = r["at_ns"]
    start = end - r["latency_ms"] * 1_000_000 if end and r["latency_ms"] is not None else end
    return {"kind": "request", "agent_id": r["agent_id"] or "main", "start_ns": start, "end_ns": end, "model": r["model"],
            "input": r["input_tokens"], "output": r["output_tokens"], "start_known": r["latency_ms"] is not None}


def lane_items(view: SessionView, calls: list[dict[str, Any]],
               requests: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Intervalles du Gantt : lane_intervals (A1) s'il existe, sinon appels et releves de requete de la console."""
    fn = optional(*LANES)
    status = {"status": UNAVAILABLE, "detail": f"{LANES[0]}.{LANES[1]} absent de cette version"}
    if fn is not None:
        try:
            items = fn(view)
            if isinstance(items, list):
                return [i for i in items if isinstance(i, dict)], {"status": "ok", "source": f"{LANES[0]}.{LANES[1]}"}
            status = {"status": "erreur", "detail": "lane_intervals ne retourne pas une liste"}
        except Exception as exc:  # noqa: BLE001 - repli sur les appels de la console
            status = {"status": "erreur", "detail": f"{type(exc).__name__}: {exc}"[:300]}
    items = [_call_lane(c) for c in calls if c["start_ns"] or c["end_ns"]]
    items += [_request_lane(r) for r in requests if r["at_ns"]]
    items.sort(key=lambda i: i["start_ns"] or 0)
    return items, {**status, "fallback": "appels et requetes observes par la console"}


def lane_rows(sid: str, items: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """Lignes de la table lanes : identifiant stable (cle d'appel, sinon agent et bornes) pour ne reecrire que le neuf."""
    rows, seen = [], Counter()
    for item in items:
        start, end = _int(item.get("start_ns")), _int(item.get("end_ns"))
        if start is None and end is None:
            continue
        kind = str(item.get("kind") or "call")
        agent = str(item.get("agent_id") or "main")
        base = f"c:{item['key']}" if kind == "call" and item.get("key") else f"{kind[:1]}:{agent}:{start}:{end}"
        seen[base] += 1
        lid = base if seen[base] == 1 else f"{base}#{seen[base]}"
        kept = {k: item[k] for k in LANE_FIELDS if item.get(k) is not None}
        rows.append((sid, lid, start if start is not None else end, end, agent, kind, encode(kept)))
    return rows


TOKEN_NUMBERS = (("calls", "calls"), ("requests", "requests"), ("tokens_added", "tokens_added"),
                 ("tokens_reread", "tokens_reread"), ("uncached_input", "uncached_input"),
                 ("cached_input", "cached_input"), ("cache_write", "cache_write"), ("output", "output"),
                 ("cost_usd", "cost_usd_est"))
TOKEN_DIMENSIONS = (("family", "by_family", "family"), ("mcp_server", "by_mcp_server", "server"),
                    ("tool", "by_tool", "tool"), ("model", "by_model", "model"), ("agent", "by_agent", None),
                    ("output", "top_outputs", "key"))


def _token_details(dim: str, row: dict[str, Any]) -> dict[str, Any]:
    if dim == "family":
        return {k: row.get(k) for k in ("kind", "estimate", "basis") if row.get(k) is not None}
    if dim == "mcp_server":
        return {"definitions": row.get("definitions"), "tools_called": row.get("tools_called")}
    if dim == "output":
        return {k: row.get(k) for k in ("tool", "family", "label", "later_requests", "output_bytes", "truncated", "agent")}
    return {}


def token_dimension_rows(sid: str, tokens: Any) -> list[tuple[Any, ...]]:
    """Ventilation token_breakdown (A1) par dimension, sommee par cle dans la session (agents : par type)."""
    if not isinstance(tokens, dict) or not tokens.get("measured"):
        return []
    acc: dict[tuple[str, str], dict[str, Any]] = {}
    for dim, field, key_field in TOKEN_DIMENSIONS:
        for row in tokens.get(field) or []:
            if not isinstance(row, dict):
                continue
            if key_field is None:
                key = "main" if row.get("agent_id") == "main" else str(row.get("agent_type") or "sous-agent")
            else:
                key = str(row.get(key_field) or "?")
            entry = acc.setdefault((dim, key), {"data": _token_details(dim, row), **{c: None for c, _ in TOKEN_NUMBERS}})
            for column, source in TOKEN_NUMBERS:
                value = row.get(source)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    entry[column] = (entry[column] or 0) + value
    rows = [(sid, dim, key, *(e[c] for c, _ in TOKEN_NUMBERS), encode(e["data"])) for (dim, key), e in acc.items()]
    cache = tokens.get("cache")
    if isinstance(cache, dict) and cache.get("requests"):
        rows.append(cache_row(sid, cache))
    return rows


def cache_row(sid: str, cache: dict[str, Any]) -> tuple[Any, ...]:
    """Ligne `cache` de la session : calls = reconstructions du cache, cache_write = tokens ecrits par elles,
    requests = releves par requete, cost_usd = surcout estime ; data garde le taux de lecture et sa base."""
    return (sid, "cache", "rebuilds", _int(cache.get("rebuilds_total")), _int(cache.get("requests")), None, None, None,
            None, _int(cache.get("rebuild_write_tokens")), None, cache.get("rebuild_extra_cost_usd_est"),
            encode({k: cache.get(k) for k in ("hit_ratio", "basis", "cache_write_known_for", "threshold_share")}))


def section_rows(report: dict[str, Any]) -> list[tuple[str, bytes]]:
    rows = [(name, pack(report[name])) for name in STORED_SECTIONS if report.get(name) is not None]
    rows.append(("scope", pack({"sections": report.get("console_sections"), "scope": report.get("console_scope"),
                                "coverage": report.get("coverage")})))
    return rows


def session_label(project_name: str | None, native: str | None) -> str:
    """Libelle court et stable : projet + debut de l'identifiant natif (aucun texte de prompt n'est conserve)."""
    return f"{project_name or NO_PROJECT_NAME} - {(native or '?')[:8]}"


# ---------------------------------------------------------------------- analyse d'une session
def analyse_session(db: ConsoleDB, sid: str, cfg: dict[str, Any], feedback: dict[str, Any],
                    event_limit: int = 50000) -> dict[str, Any]:
    """Analyse complete d'une session et publication de ses resultats. Retourne le resume publie."""
    started = time.monotonic()
    # * Demandes de reanalyse lues avant les observations : une demande arrivee pendant l'analyse la fera refaire.
    request_seq = db.reanalysis_seq(sid)
    # * Analyse bornee : la fenetre garde des appels entiers ; `outside` totalise les appels laisses hors fenetre.
    outside: dict[str, int] = {}
    events, revision, client = db.session_events(sid, event_limit, outside, cfg)
    with db.connect() as conn:
        meta = conn.execute("SELECT event_count,project,project_path,project_name,native_id,first_ns FROM sessions "
                            "WHERE id=?", (sid,)).fetchone()
    view = build_session(events, cfg)
    if view.client == "unknown":
        view.client = client
    findings = run_detectors(view, cfg)
    report = build_report(view, compute_stats(view, cfg), coverage_matrix(view), findings, cfg, feedback, None)
    sections = {}
    for name in SECTIONS:
        report[name], sections[name] = run_section(name, view, report)
    shapes, sections["shapes"] = _shapes(view)
    requests = request_rows(events)
    calls = call_rows(view, sid)
    lanes, sections["lanes"] = lane_items(view, calls, requests)
    if outside:
        sections["lanes"]["partial"] = f"{outside['calls']} appel(s) les plus anciens hors de l'analyse bornee"
    agents = agent_rows(report.get("agent_tree"), view)
    found = finding_rows(report, findings, view)
    totals = token_totals(report.get("tokens"), requests, view)
    models = Counter(r["model"] for r in requests if r["model"])
    models.update(c.model_observed for c in view.calls if c.model_observed)
    if view.model and view.model not in models:
        models[view.model] += 1
    low, high = union_savings(report, findings, found, view, cfg)
    truncated = meta["event_count"] > len(events)
    first_ns = view.first_ns
    if truncated and meta["first_ns"]:
        # * Analyse bornee : les premiers appels ne sont pas lus, le debut de la session vient de la base.
        first_ns = min(first_ns or meta["first_ns"], meta["first_ns"])
    report["console_sections"] = sections
    report["console_scope"] = {"project": meta["project"], "project_path": meta["project_path"],
                               "events_retained": meta["event_count"], "events_analysed": len(events),
                               "truncated": truncated, "revision": revision,
                               "truncation": ("derniers appels, chacun entier ; marqueurs de session et releves de "
                                              "tokens tous gardes") if truncated else None,
                               # * Appels hors fenetre : comptes dans les totaux de la session (appels, erreurs).
                               "calls_outside_window": outside or None,
                               "savings_note": SAVINGS_NOTE}
    summary = {"label": session_label(meta["project_name"], meta["native_id"]),
               "start_ms": ms(first_ns), "end_ms": ms(view.last_ns),
               "models": encode([m for m, _ in models.most_common()]),
               "calls": len(view.calls) + outside.get("calls", 0), "agents": len(agents),
               "errors": sum(1 for c in view.calls if c.status in FAILED_STATUSES) + outside.get("errors", 0),
               "requests": len(requests), **totals, "savings_low": low, "savings_high": high,
               "sections": encode(sections), "analysis_ms": round((time.monotonic() - started) * 1000)}
    publish(db, sid, revision, summary, report, {
        "calls": calls, "agents": agents, "requests": requests, "mcp": mcp_rows(report.get("mcp"), view),
        "findings": found, "shapes": shapes, "lanes": lane_rows(sid, lanes),
        "tokens": token_dimension_rows(sid, report.get("tokens")), "sections": section_rows(report)},
        request_seq=request_seq)
    return summary


def _shapes(view: SessionView) -> tuple[Any, dict[str, str]]:
    fn = optional(*SHAPES)
    if fn is None:
        return None, {"status": UNAVAILABLE, "detail": f"{SHAPES[0]}.{SHAPES[1]} absent de cette version"}
    try:
        return fn(view), {"status": "ok"}
    except Exception as exc:  # noqa: BLE001
        return None, {"status": "erreur", "detail": f"{type(exc).__name__}: {exc}"[:300]}


CALL_COLUMNS = ("id", "session", "project", "client", "seq", "at_ms", "end_ms", "duration_ms", "agent_id", "model",
                "tool", "category", "mcp", "mcp_tool", "status", "output_bytes", "tokens", "duration_reliable",
                "timeline_reliable", "data")
FINDING_COLUMNS = ("session", "id", "rule_id", "kind", "confidence", "title", "savings_low", "savings_high", "data")
LANE_COLUMNS = ("session", "id", "start_ns", "end_ns", "agent_id", "kind", "data")


def call_values(c: dict[str, Any], sid: str, project: str) -> tuple[Any, ...]:
    return (c["id"], sid, project, c["client"], c["seq"], ms(c["start_ns"]) or ms(c["end_ns"]) or 0, ms(c["end_ns"]),
            c["duration_ms"], c["agent_id"] or "main", c["model_observed"] or c["model"], c["tool_name"], c["category"],
            c["mcp_server"], c["mcp_tool"], c["status"], c["output_size_bytes"], c["tokens"],
            int(c["duration_reliable"]), int(c["timeline_reliable"]), encode(c))


def upsert_changed(conn: Any, table: str, columns: tuple[str, ...], key: tuple[str, ...], sid: str,
                   rows: list[tuple[Any, ...]], watched: tuple[str, ...] = ("data",)) -> None:
    """Remplace les lignes d'une session en n'ecrivant que les nouvelles et celles qui ont change.

    # * Une session vivante est reanalysee toutes les quelques secondes et presque tous ses appels sont identiques
    #   d'une analyse a l'autre : un remplacement complet reecrirait des Mo a chaque fois (base et WAL).
    """
    index = columns.index("id")
    conn.execute(f"DELETE FROM {table} WHERE session=? AND id NOT IN (SELECT value FROM json_each(?))",
                 (sid, encode([r[index] for r in rows])))
    updates = ",".join(f"{c}=excluded.{c}" for c in columns if c not in key)
    changed = " OR ".join(f"{table}.{c} IS NOT excluded.{c}" for c in watched)
    conn.executemany(f"INSERT INTO {table}({','.join(columns)}) VALUES({','.join('?' * len(columns))}) "
                     f"ON CONFLICT({','.join(key)}) DO UPDATE SET {updates} WHERE {changed}", rows)


def publish(db: ConsoleDB, sid: str, revision: int, summary: dict[str, Any], report: dict[str, Any],
            parts: dict[str, Any], request_seq: int | None = None) -> bool:
    """Remplace d'un bloc tous les resultats de la session. Une revision plus recente reste marquee en attente.

    `parts` : calls, agents, requests, mcp, findings, shapes (extraits de l'analyse) ; lanes, tokens, sections (lignes
    de table deja formees). `request_seq` : compteur de demandes de reanalyse lu au debut de l'analyse ; s'il a avance
    depuis (Recalculer, avis sur un signalement), les resultats sont publies mais la session reste en attente.
    """
    # * Encodage et compression avant la transaction : le verrou d'ecriture (lecteur, autre boucle) n'attend pas
    #   la compression du rapport (1,5 s pour 14 000 appels).
    with db.connect() as conn:
        row = conn.execute("SELECT project FROM sessions WHERE id=?", (sid,)).fetchone()
    if not row:
        return False
    project = row["project"]
    findings = [f for f in parts["findings"] if f["id"]]
    call_table = [call_values(c, sid, project) for c in parts["calls"]]
    finding_table = [(sid, f["id"], f["rule_id"], f["kind"], f["confidence"], f["title"], f["savings_low"],
                      f["savings_high"], encode(brief_finding(f["data"]))) for f in findings]
    detail_rows = [(sid, f["id"], pack(f["data"])) for f in findings]
    blob = pack(report)
    with db.connect(background=True) as conn:
        row = conn.execute("SELECT project FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            return False
        if row["project"] != project:
            call_table = [call_values(c, sid, row["project"]) for c in parts["calls"]]
        upsert_changed(conn, "calls", CALL_COLUMNS, ("id",), sid, call_table, ("data", "project"))
        upsert_changed(conn, "findings", FINDING_COLUMNS, ("session", "id"), sid, finding_table)
        upsert_changed(conn, "finding_details", ("session", "id", "data"), ("session", "id"), sid, detail_rows)
        upsert_changed(conn, "lanes", LANE_COLUMNS, ("session", "id"), sid, parts["lanes"])
        for table in ("agents", "requests", "mcp_stats", "shapes", "token_rows", "session_sections"):
            conn.execute(f"DELETE FROM {table} WHERE session=?", (sid,))
        conn.executemany("INSERT OR REPLACE INTO agents VALUES(?,?,?,?,?,?,?,?,?,?)",
                         [(sid, a["agent_id"], a["parent_id"], a["label"], a["agent_type"], a["model"], a["calls"],
                           a["first_ms"], a["last_ms"], encode(a["data"])) for a in parts["agents"]])
        conn.executemany("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         [(sid, i, r["agent_id"], r["model"], r["at_ms"], r["latency_ms"], r["input_tokens"],
                           r["cached_input"], r["cache_write"], r["output_tokens"], r["response_id"])
                          for i, r in enumerate(parts["requests"])])
        conn.executemany("INSERT OR REPLACE INTO mcp_stats VALUES(?,?,?,?)",
                         [(sid, str(m.get("server") or m.get("mcp_server") or "?"), str(m.get("tool") or "*"), encode(m))
                          for m in parts["mcp"]])
        conn.executemany(f"INSERT INTO token_rows VALUES({','.join('?' * 13)})", parts["tokens"])
        conn.executemany("INSERT INTO session_sections VALUES(?,?,?)", [(sid, *r) for r in parts["sections"]])
        if parts["shapes"] is not None:
            conn.execute("INSERT OR REPLACE INTO shapes VALUES(?,?)", (sid, encode(parts["shapes"])))
        # * Lu dans la transaction d'ecriture : une demande est soit deja visible ici, soit appliquee apres.
        seq = conn.execute("SELECT seq FROM reanalysis WHERE session=?", (sid,)).fetchone()
        settled = request_seq is None or (seq[0] if seq else 0) == request_seq
        columns = ", ".join(f"{k}=?" for k in summary)
        # * Demande arrivee pendant l'analyse : en attente et hors debounce (analysed_ns=0), comme Recalculer.
        conn.execute(f"UPDATE sessions SET {columns}, report=?, analysed_revision=?, analysed_ns=?, error=NULL, "
                     "attempts=0, retry_ns=0 WHERE id=?",
                     (*summary.values(), blob, revision if settled else -1, time.time_ns() if settled else 0, sid))
        bump_generation(conn)
    return True


# ---------------------------------------------------------------------- ordonnancement
class AnalysisWorker:
    def __init__(self, db: ConsoleDB, home: str | Path, cfg: dict[str, Any] | None = None):
        self.db, self.home = db, Path(home)
        self.cfg = cfg if cfg is not None else load_config(self.home)
        self.settings = settings(self.cfg)
        self.lock = threading.RLock()
        self.focused: dict[str, float] = {}
        self.busy: set[str] = set()
        # * Par boucle (max_size) : date ou la prochaine session en attente sera due (plan).
        self.upcoming: dict[int | None, int | None] = {}
        self.feedback_cache: tuple[int, dict[str, Any]] = (-1, {})
        # * Erreurs en cours par origine : une session en echec (son id) ou une boucle d'analyse ("boucle", max_size).
        self.errors: dict[Any, tuple[int, str]] = {}
        self.status: dict[str, Any] = {"analysed": 0, "failed": 0, "last_session": None, "last_ms": None,
                                       "last_error": None, "last_error_ns": None, "past_error": None, "pending": 0,
                                       "requeued": self.requeue_if_outdated(),
                                       "settings_warnings": list(self.settings["warnings"])}

    def _error(self, source: Any, message: str | None = None) -> None:
        """Erreur en cours d'une origine (`message`), ou resolue (None) : `last_error` montre la plus recente des
        erreurs encore en cours, rien sinon. Une erreur resolue reste lisible dans `past_error` (message, heure de
        l'erreur et de sa resolution), jamais comme une erreur en cours.

        # ! Constate sur le store complet : un « database is locked » de la boucle pendant le rattrapage restait affiche
        #   dans la sante (`failed` a 0) bien apres la reprise de l'analyse, comme une panne en cours.
        """
        with self.lock:
            if message is not None:
                self.errors[source] = (time.time_ns(), message)
            else:
                gone = self.errors.pop(source, None)
                if gone is None:
                    return
                self.status["past_error"] = {"error": gone[1], "at_ns": gone[0], "cleared_ns": time.time_ns()}
            current = max(self.errors.values(), default=None)
            self.status.update(last_error=current[1] if current else None, last_error_ns=current[0] if current else None)

    def requeue_if_outdated(self) -> int:
        """Nouvelle version d'AgentWatch ou API d'analyse apparue : les resultats deja publies sont recalcules en
        arriere-plan (ils restent affiches, marques en attente). Retourne le nombre de sessions remises en file."""
        signature = analysis_signature()
        with self.db.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='analysis_signature'").fetchone()
            if row and row[0] == signature:
                return 0
            count = conn.execute("UPDATE sessions SET analysed_revision=-1,error=NULL,attempts=0,retry_ns=0 "
                                 "WHERE analysed_revision>=0").rowcount if row else 0
            conn.execute("INSERT OR REPLACE INTO meta VALUES('analysis_signature',?)", (signature,))
        return count

    def focus(self, sid: str) -> bool:
        """La session affichee passe devant les autres pendant `focus_s` secondes. True si elle ne l'etait pas deja
        (les boucles d'analyse au repos sont alors a reveiller : son debounce change)."""
        with self.lock:
            fresh = self.focused.get(sid, 0.0) <= time.monotonic()
            self.focused[sid] = time.monotonic() + float(self.settings["focus_s"])
        return fresh

    def interval_ns(self, size: int) -> int:
        small, medium = self.settings["size_thresholds"]
        fast, mid, slow = self.settings["intervals_s"]
        seconds = fast if size < small else mid if size < medium else slow
        return int(float(seconds) * 1e9)

    @property
    def small_size(self) -> int:
        """Borne (en appels) des petites sessions, celles de la seconde boucle d'analyse."""
        return int(self.settings["size_thresholds"][0])

    def due(self, now_ns: int | None = None, max_size: int | None = None) -> list[str]:
        """Sessions a analyser maintenant, dans l'ordre : affichees, vivantes (recentes d'abord), inactives. Sans les
        sessions en cours d'analyse ; `max_size` : seulement celles de moins de `max_size` appels."""
        return self.plan(now_ns, max_size)[0]

    def plan(self, now_ns: int | None = None, max_size: int | None = None) -> tuple[list[str], int | None]:
        """(sessions dues maintenant, date en ns ou la prochaine session en attente le deviendra pour cette boucle).

        # * La date tient compte du delai d'un nouvel essai, du debounce et du passage d'une session vivante a
        #   inactive. Une session en cours d'analyse ou trop grosse pour cette boucle n'en donne aucune : la boucle
        #   dort jusqu'a cette date (ou un reveil) au lieu de relire la file toutes les 0,5 s.
        """
        now = now_ns or time.time_ns()
        with self.lock:
            clock = time.monotonic()
            self.focused = {k: v for k, v in self.focused.items() if v > clock}
            focused = set(self.focused)
            busy = set(self.busy)
        live_window = int(float(self.settings["live_window_s"]) * 1e9)
        settle = int(float(self.settings["settle_s"]) * 1e9)
        read_ns = time.time_ns()
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id,last_ns,changed_ns,analysed_ns,retry_ns,calls,event_count FROM sessions "
                                "WHERE revision!=analysed_revision").fetchall()
        ready, upcoming = [], None
        for r in rows:
            if r["id"] in busy:
                continue
            live = bool(r["last_ns"]) and now - r["last_ns"] <= live_window
            size = r["calls"] if r["calls"] is not None else (r["event_count"] or 0) // 2
            if max_size is not None and size >= max_size:
                continue
            idle_at = (r["changed_ns"] or 0) + settle
            if r["id"] in focused or live:
                at = (r["analysed_ns"] or 0) + self.interval_ns(size)
                if live and r["id"] not in focused:
                    at = min(at, max(idle_at, r["last_ns"] + live_window + 1))
            else:
                at = idle_at
            at = max(at, r["retry_ns"] or 0)
            if at <= now:
                ready.append(((0 if r["id"] in focused else 1 if live else 2), -(r["last_ns"] or 0), r["id"]))
            else:
                upcoming = at if upcoming is None else min(upcoming, at)
        with self.lock:
            self.status["pending"] = len(rows)
            self.upcoming[max_size] = upcoming
            pending = {r["id"] for r in rows}
            # * Session en echec qui n'attend plus d'analyse (retiree du store) : son erreur n'est plus en cours. Une
            #   erreur posee pendant la lecture de la file (autre boucle) attend la lecture suivante.
            resolved = [k for k, (at, _) in self.errors.items()
                        if isinstance(k, str) and k not in pending and at < read_ns]
        for sid in resolved:
            self._error(sid)
        return [sid for *_, sid in sorted(ready)], upcoming

    def wait_s(self, max_size: int | None = None) -> float:
        """Attente d'une boucle sans travail : jusqu'a la prochaine session due pour elle, IDLE_WAIT_S au plus."""
        with self.lock:
            if max_size not in self.upcoming:
                return BUSY_WAIT_S if self.status["pending"] else IDLE_WAIT_S
            upcoming = self.upcoming[max_size]
        if upcoming is None:
            return IDLE_WAIT_S
        return min(IDLE_WAIT_S, max(MIN_WAIT_S, (upcoming - time.time_ns()) / 1e9))

    def feedback(self) -> dict[str, Any]:
        path = self.home / FEEDBACK_FILENAME
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = 0
        if stamp != self.feedback_cache[0]:
            self.feedback_cache = (stamp, load_feedback(self.home))
        return self.feedback_cache[1]

    def analyse(self, sid: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute("SELECT revision,attempts FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row:
            return False
        try:
            summary = analyse_session(self.db, sid, self.cfg, self.feedback(), self.settings["event_limit"])
        except Exception as exc:  # noqa: BLE001 - une session en echec ne doit jamais bloquer les autres
            self._failed(sid, row["revision"], row["attempts"] or 0, exc)
            return False
        with self.lock:
            self.status.update(analysed=self.status["analysed"] + 1, last_session=sid, last_ms=summary["analysis_ms"])
        self._error(sid)
        return True

    def _failed(self, sid: str, revision: int, attempts: int, exc: Exception) -> None:
        delay = min(float(self.settings["retry_max_s"]), float(self.settings["retry_base_s"]) * 2 ** attempts)
        now = time.time_ns()
        message = f"{type(exc).__name__}: {exc}"[:500]
        with self.db.connect(background=True) as conn:
            # * L'essai compte pour le debounce d'une session vivante, meme si sa revision a change entre-temps.
            conn.execute("UPDATE sessions SET analysed_ns=? WHERE id=?", (now, sid))
            # * Erreur rattachee a la revision essayee : si de nouvelles observations sont arrivees entre-temps,
            #   la session reste simplement a analyser (sans delai d'erreur).
            conn.execute("UPDATE sessions SET error=?,attempts=attempts+1,retry_ns=? WHERE id=? AND revision=?",
                         (message, now + int(delay * 1e9), sid, revision))
        with self.lock:
            self.status["failed"] += 1
        self._error(sid, f"{sid} : {message}")

    def step(self, max_size: int | None = None) -> int:
        """Analyse la session la plus prioritaire (de moins de `max_size` appels si donne), s'il y en a une et
        qu'aucune autre boucle ne l'analyse deja. Retourne 1 si une session a ete traitee."""
        due = self.due(max_size=max_size)
        with self.lock:
            sid = next((s for s in due if s not in self.busy), None)
            if sid is None:
                return 0
            self.busy.add(sid)
        try:
            self.analyse(sid)
        finally:
            with self.lock:
                self.busy.discard(sid)
        return 1

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(encode(self.status))

    def run(self, stop: threading.Event, after_step: Callable[[], Any] | None = None,
            wake: threading.Event | None = None, max_size: int | None = None) -> None:
        """Boucle d'analyse. `after_step` est appele apres chaque session publiee ; `wake` (pose par le lecteur quand
        de nouvelles observations sont lues, ou par un recalcul demande) interrompt l'attente au lieu d'attendre le
        prochain tour : sans travail, la boucle dort jusqu'a la prochaine session due (debounce, nouvel essai),
        IDLE_WAIT_S au plus (wait_s). `max_size` : boucle des petites sessions seulement."""
        loop = ("boucle", max_size)
        while not stop.is_set():
            worked = 0
            try:
                worked = self.step(max_size)
                if worked and after_step:
                    after_step()
            except Exception as exc:  # noqa: BLE001 - la boucle d'analyse ne s'arrete jamais sur une erreur
                self._error(loop, f"{type(exc).__name__}: {exc}"[:500])
            else:
                self._error(loop)       # * tour sans erreur : l'erreur precedente de cette boucle est passee
            if worked:
                stop.wait(0.02)
            elif wake is None:
                stop.wait(BUSY_WAIT_S)
            else:
                wake.wait(self.wait_s(max_size))
                wake.clear()
