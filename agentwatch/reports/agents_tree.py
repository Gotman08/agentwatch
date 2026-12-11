"""Arbre des agents d'une session (contrat A1) : l'agent principal et ses sous-agents imbriques.

Chaque noeud porte ce qui est mesure pour l'agent : appels, tokens (regles de `tokens.token_breakdown` : releves
par reponse, sinon cumul du fil ; la seule derniere requete rendue par l'outil Agent reste a part et n'entre dans
aucune somme), duree et budget de temps (couloir de `timing.session_timing`), modele et base du lien avec le parent.
Un parent inconnu ou absent de la session rattache l'agent au principal, et le noeud le dit (`parent_known` False).
Fonction pure de la vue, serialisable en JSON, calculee une fois par vue.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

from agentwatch.core.correlate import SessionView
from agentwatch.reports.labels import agent_labels
from agentwatch.reports.timing import FAILED_STATUSES, session_timing
from agentwatch.reports.tokens import token_breakdown

ROOT = "main"
TOKEN_KEYS = ("requests", "uncached_input", "cached_input", "cache_write", "output", "reasoning", "total",
              "cost_usd_est", "source", "basis")
LAST_REQUEST_KEYS = ("uncached_input", "cached_input", "cache_write", "output", "reasoning", "basis")
NS_PER_MS = 1_000_000


def agent_tree(view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Noeud de l'agent principal ; ses `children` sont les sous-agents, tries par premiere activite. Le noeud racine
    porte aussi `summary` (nombre d'agents, profondeur, parents inconnus) et `method`."""
    timing = session_timing(view, cfg)
    tokens = token_breakdown(view, cfg)
    key = f"agents.tree:{id(timing)}:{id(tokens)}"
    cached = view.cache.get(key)
    if cached is None:
        cached = view.cache[key] = _tree(view, timing, tokens)
    return cached


def _tree(view: SessionView, timing: dict[str, Any], tokens: dict[str, Any]) -> dict[str, Any]:
    infos = {a.agent_id: a for a in view.agent_infos}
    lanes = {lane["agent_id"]: lane for lane in timing.get("lanes") or []}
    rows = {r["agent_id"]: r for r in tokens.get("by_agent") or []}
    last_only = {r["agent_id"]: r for r in (tokens.get("totals") or {}).get("last_request_only") or []}
    calls, failed = Counter(), Counter()
    for c in view.calls:
        calls[c.agent_key] += 1
        failed[c.agent_key] += c.status in FAILED_STATUSES
    ids = list(dict.fromkeys([ROOT, *infos, *view.agents, *calls, *lanes, *rows]))
    labels = agent_labels(ids, [{"agent_id": a.agent_id, "nickname": a.nickname} for a in view.agent_infos])
    nodes = {a: _node(view, a, infos.get(a), lanes.get(a), rows.get(a), last_only.get(a), calls[a], failed[a],
                      labels) for a in ids}
    parents = _parents(nodes, infos)
    for agent in ids[1:]:
        nodes[parents[agent]]["children"].append(nodes[agent])
    root = nodes[ROOT]
    depth = _finish(root, 0)
    unknown = sum(1 for a in ids[1:] if not nodes[a]["parent_known"])
    root["summary"] = {"agents": len(ids) - 1, "max_depth": depth, "parent_unknown": unknown,
                       "tokens_measured": tokens.get("measured", False), "timing_measured": timing.get("measured", False)}
    root["method"] = ("parent lu dans les faits recueillis (lien exact, rollout Codex ou inclusion temporelle) ; "
                      "parent inconnu ou hors session : rattache au principal ; tokens selon la ventilation des tokens "
                      "(unite non caches + sortie) ; duree = premiere a derniere activite du couloir")
    return root


def _node(view: SessionView, agent: str, info: Any, lane: dict[str, Any] | None, row: dict[str, Any] | None,
          last_only: dict[str, Any] | None, calls: int, failed: int, labels: dict[str, str]) -> dict[str, Any]:
    first = lane["first_ns"] if lane else (info.first_ns if info else None)
    last = lane["last_ns"] if lane else (info.last_ns if info else None)
    w_lo, w_hi = view.window or (None, None)      # * vue restreinte a une tranche : bornes coupees comme les couloirs
    if first is not None and w_lo is not None:
        first = max(first, w_lo)
    if last is not None and w_hi is not None:
        last = min(last, w_hi)
    model = (row or {}).get("model") or (lane or {}).get("model") or (info.model if info else None) \
        or (view.model if agent == ROOT else None)
    return {
        "id": agent, "label": labels.get(agent, agent), "agent_type": info.agent_type if info else None,
        "nickname": info.nickname if info else None, "classification": info.classification if info else
        ("main" if agent == ROOT else None),
        "model": model, "model_basis": info.model_basis if info and info.model_basis else
        ("releves de requete" if row and row.get("model") else None),
        "link_basis": info.link_basis if info else None, "parent_call_key": info.parent_call_key if info else None,
        "parent_call_seq": info.parent_call_seq if info else None,
        "calls": calls, "failed_calls": failed, "requests": (row or {}).get("requests", (lane or {}).get("requests", 0)),
        "tokens": {k: row.get(k) for k in TOKEN_KEYS} if row else None,
        "tokens_last_request_only": {k: last_only.get(k) for k in LAST_REQUEST_KEYS} if last_only and not row else None,
        "first_ns": first, "last_ns": last,
        "duration_ms": lane["span_ms"] if lane else (round((last - first) / NS_PER_MS) if first and last else None),
        "busy_ms": (lane or {}).get("busy_ms"), "budget": (lane or {}).get("budget"),
        "client_duration_ms": info.client_duration_ms if info else None,
        "end_state": info.end_state if info else None,
        "timing_reliable": agent not in view.timing_unreliable_agents,
        "children": [],
    }


def _parents(nodes: dict[str, dict[str, Any]], infos: dict[str, Any]) -> dict[str, str]:
    """Parent retenu de chaque sous-agent ; tout lien inconnu, absent ou circulaire rattache au principal."""
    declared = {}
    for agent, node in nodes.items():
        if agent == ROOT:
            continue
        info = infos.get(agent)
        parent = info.parent_agent_id if info else None
        known = parent is not None and parent != agent and parent in nodes
        declared[agent] = parent if known else ROOT
        node["parent_agent_id"] = declared[agent]
        node["parent_known"] = known
        node["parent_basis"] = (info.parent_basis if info and info.parent_basis else "inconnu") if known else \
            ("parent inconnu : rattache au principal" if parent is None else "parent absent de la session : "
             "rattache au principal")
    resolved = {ROOT}
    for agent in declared:
        path: list[str] = []
        on_path: set[str] = set()
        cur = agent
        while cur not in resolved:
            if cur in on_path:
                # ! Cycle dans les liens declares : coupe au membre du cycle vu le premier (puis par identifiant), pas a
                #   l'agent d'ou part la marche ; un agent qui pointe seulement vers le cycle garde son parent, et le
                #   resultat ne depend pas de l'ordre de parcours.
                cycle = path[path.index(cur):]
                cut = min(cycle, key=lambda a: (nodes[a]["first_ns"] is None, nodes[a]["first_ns"] or 0, a))
                declared[cut] = ROOT
                nodes[cut] |= {"parent_agent_id": ROOT, "parent_known": False,
                               "parent_basis": "lien circulaire : rattache au principal"}
                break
            path.append(cur)
            on_path.add(cur)
            cur = declared[cur]
        resolved.update(path)
    nodes[ROOT] |= {"parent_agent_id": None, "parent_known": True, "parent_basis": None}
    return declared


def _finish(node: dict[str, Any], depth: int) -> int:
    """Profondeur, tri des enfants et sommes du sous-arbre (iteratif) ; rend la profondeur maximale."""
    order, stack = [], [(node, depth)]
    while stack:
        n, d = stack.pop()
        n["depth"] = d
        n["children"].sort(key=lambda c: (c["first_ns"] is None, c["first_ns"] or 0, c["id"]))
        order.append(n)
        stack.extend((c, d + 1) for c in n["children"])
    for n in reversed(order):
        tok = (n["tokens"] or {}).get("total")
        sub = {"agents": 0, "calls": n["calls"], "tokens_total": tok or 0, "tokens_known_for": int(tok is not None)}
        for c in n["children"]:
            s = c["subtree"]
            sub["agents"] += 1 + s["agents"]
            sub["calls"] += s["calls"]
            sub["tokens_total"] += s["tokens_total"]
            sub["tokens_known_for"] += s["tokens_known_for"]
        n["subtree"] = sub
    return max(n["depth"] for n in order)
