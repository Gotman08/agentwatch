"""Tokens d'une session : ou ils partent (agents, modeles, familles d'outils, serveurs MCP, sorties relues), ce que
fait le cache, et un cout ESTIME en dollars. Descriptif : aucun verdict.

# * Unite principale : entree NON mise en cache + sortie. C'est ce que chaque requete paie au tarif plein ; l'entree lue
#   en cache (relue a chaque requete, a ~10 % du tarif) est donnee a part, jamais additionnee a l'unite.
# * Mesure : releves par requete ecrits par le client (rollout Codex, transcript Claude : contrat C1), ou totaux par fil
#   / par sous-agent. Les tokens d'un sous-agent viennent de SES releves ou de SON transcript ; l'usage de la reponse
#   de l'outil Agent ne decrit que la derniere requete du sous-agent (repli, dit tel quel) ; la part par appel calculee
#   pour l'appel qui l'a lance n'est jamais presentee comme ses tokens.
# * Calcul : ce qu'une sortie d'outil ajoute au contexte et combien de fois elle est relue (`context.attribute_added`).
# ! Estimations, dites comme telles : definitions d'outils (octets / 4, la seule conversion d'octets en tokens) et cout
#   en dollars (tarifs publics, date ci-dessous ; aucune donnee de facturation n'est lue).
"""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from typing import Any

from agentwatch.collector import inventory as INV
from agentwatch.core import schema as S
from agentwatch.core.correlate import AGENT_USAGE_LAST_REQUEST, Call, SessionView
from agentwatch.core.usage import BYTES_PER_TOKEN, as_count, usage_parts
from agentwatch.core.usage import as_int as _int
from agentwatch.detectors.base import MEASURED_SOURCES
from agentwatch.reports.context import attribute_added, family_key
from agentwatch.reports.labels import agent_labels

UNIT = "uncached_input+output"
DEFAULTS = {"top_outputs": 15, "max_rebuilds": 50}
REBUILD_SHARE = 0.5
_CLAUDE_TRANSCRIPTS = ("claude-code:transcript", "claude:transcript")
_MTOK = 1_000_000


def _rates(inp: float, read: float, out: float, w_short: float | None = None, w_long: float | None = None) -> dict[str, float]:
    """Tarif en $ par million de tokens. Sans tarif d'ecriture en cache publie, l'ecriture est comptee au tarif d'entree."""
    return {"input": inp, "write_short": inp if w_short is None else w_short,
            "write_long": inp if w_long is None else w_long, "read": read, "output": out}


# * Tarifs publics, un par famille de modele, dans un seul dictionnaire date. A revoir a chaque changement de tarif.
#   Claude : ecriture en cache 5 min (courte) / 1 h (longue). OpenAI : ecriture courte / longue telles que publiees ;
#   modeles sans tarif d'ecriture publie : tarif d'entree. `long_above` : au-dela de ce nombre de tokens d'entree dans
#   UNE requete, le tarif `long` s'applique a toute la requete (applique aux seuls releves par requete).
# ! Non modelises : residence des donnees (x1,1 chez Anthropic), mode rapide, traitement par lots, niveaux de service
#   (priorite, flex). Un nom absent du tableau reste sans prix (`unpriced`), jamais rapproche d'un voisin.
_CLAUDE_OPUS_45 = _rates(5, 0.50, 25, 6.25, 10)
_CLAUDE_OPUS_4 = _rates(15, 1.50, 75, 18.75, 30)
_CLAUDE_SONNET_4 = _rates(3, 0.30, 15, 3.75, 6)
_OPENAI_SOL = {"rates": _rates(2, 0.10, 10, 2.5, 5), "long_above": 272_000, "long": _rates(4, 0.20, 15, 5, 10)}
PRICING: dict[str, Any] = {
    "as_of": "2026-12-07",
    "currency": "USD", "per": "1M tokens",
    "sources": ["https://platform.claude.com/docs/en/about-claude/pricing",
                "https://developers.openai.com/api/docs/pricing"],
    "models": {
        "claude-fable-5-2": {"rates": _rates(8, 0.20, 40, 10, 16)},
        "claude-mythos-5-2": {"rates": _rates(8, 0.20, 40, 10, 16)},
        "claude-fable-5-1": {"rates": _rates(10, 0.25, 50, 12.5, 20)},
        "claude-mythos-5-1": {"rates": _rates(10, 0.25, 50, 12.5, 20)},
        "claude-fable-5": {"rates": _rates(10, 1, 50, 12.5, 20)},
        "claude-mythos-5": {"rates": _rates(10, 1, 50, 12.5, 20)},
        "claude-opus-5-5": {"rates": _rates(4, 0.20, 20, 5, 8)},
        "claude-opus-5": {"rates": _CLAUDE_OPUS_45},
        "claude-opus-4-8": {"rates": _CLAUDE_OPUS_45},
        "claude-opus-4-7": {"rates": _CLAUDE_OPUS_45},
        "claude-opus-4-6": {"rates": _CLAUDE_OPUS_45},
        "claude-opus-4-5": {"rates": _CLAUDE_OPUS_45},
        "claude-opus-4-1": {"rates": _CLAUDE_OPUS_4},
        "claude-opus-4": {"rates": _CLAUDE_OPUS_4},
        "claude-sonnet-5-5": {"rates": _rates(2, 0.10, 10, 2.5, 4)},
        "claude-sonnet-5": {"rates": _rates(2, 0.20, 10, 2.5, 4)},
        "claude-sonnet-4-6": {"rates": _CLAUDE_SONNET_4},
        "claude-sonnet-4-5": {"rates": _CLAUDE_SONNET_4},
        "claude-sonnet-4": {"rates": _CLAUDE_SONNET_4},
        "claude-haiku-5-5": {"rates": _rates(0.10, 0.01, 0.50, 0.125, 0.20), "long_above": 100_000,
                             "long": _rates(0.50, 0.05, 2.50, 0.625, 1)},
        "claude-haiku-4-5": {"rates": _rates(1, 0.10, 5, 1.25, 2)},
        "gpt-6.2-astra": {"rates": _rates(8, 0.40, 40, 10, 20), "long_above": 272_000, "long": _rates(16, 0.80, 60, 20, 40)},
        "gpt-6.2-sol": _OPENAI_SOL,
        "gpt-6.1-sol": _OPENAI_SOL,
        "gpt-6.1-terra": {"rates": _rates(1, 0.05, 5, 1.25, 2.5), "long_above": 272_000, "long": _rates(2, 0.10, 7.5, 2.5, 5)},
        "gpt-6-astra": {"rates": _rates(10, 1, 50, 12.5, 25), "long_above": 272_000, "long": _rates(20, 2, 75, 25, 50)},
        "gpt-6-sol": {"rates": _rates(2, 0.20, 10, 2.5, 5), "long_above": 272_000, "long": _rates(4, 0.40, 15, 5, 10)},
        "gpt-6-luna": {"rates": _rates(0.10, 0.01, 0.50, 0.125, 0.25), "long_above": 272_000,
                       "long": _rates(0.20, 0.02, 0.75, 0.25, 0.50)},
        "gpt-5.6-sol": {"rates": _rates(5, 0.50, 30, 6.25, 12.5), "long_above": 272_000, "long": _rates(10, 1, 45, 12.5, 25)},
        "gpt-5.6-terra": {"rates": _rates(2, 0.20, 12, 2.5, 5), "long_above": 272_000, "long": _rates(4, 0.40, 18, 5, 10)},
        "gpt-5.6-luna": {"rates": _rates(0.20, 0.02, 1.20, 0.25, 0.50), "long_above": 272_000,
                         "long": _rates(0.40, 0.04, 1.80, 0.50, 1)},
        "gpt-5.5": {"rates": _rates(5, 0.50, 30), "long_above": 272_000, "long": _rates(10, 1, 45)},
        "gpt-5.4": {"rates": _rates(2.5, 0.25, 15), "long_above": 272_000, "long": _rates(5, 0.50, 22.5)},
        "gpt-5.4-mini": {"rates": _rates(0.75, 0.075, 4.50)},
        "gpt-5.4-nano": {"rates": _rates(0.20, 0.02, 1.25)},
        "gpt-5.3-codex": {"rates": _rates(1.75, 0.175, 14)},
        "gpt-5.2": {"rates": _rates(1.75, 0.175, 14)},
        "gpt-5.1": {"rates": _rates(1.25, 0.125, 10)},
        "gpt-5": {"rates": _rates(1.25, 0.125, 10)},
        "gpt-5-mini": {"rates": _rates(0.25, 0.025, 2)},
        "gpt-5-nano": {"rates": _rates(0.05, 0.005, 0.40)},
        "gpt-5.2-codex": {"same_as": "gpt-5.2"},
        "gpt-5.1-codex": {"same_as": "gpt-5.1"},
        "gpt-5-codex": {"same_as": "gpt-5"},
    },
}

_PREFIX_RE = re.compile(r"^(?:[a-z0-9_-]+/)+")                    # * fournisseur/ (openrouter, litellm...)
_BEDROCK_RE = re.compile(r"^(?:(?:global|us|eu|apac|jp|au)\.)?anthropic\.")
_SUFFIX_RE = re.compile(r"(?:\[1m\]|-v\d+(?::\d+)?|@\d{8}|-\d{8}|-\d{4}-\d{2}-\d{2}|-latest|-fast)$")


def normalize_model(name: Any) -> str | None:
    """Nom de modele ramene a la cle du tableau des tarifs : minuscules, sans fournisseur ni prefixe Bedrock, sans date
    ni suffixe de variante (`[1m]`, `-v1:0`, `-latest`). Correspondance EXACTE ensuite, jamais par prefixe."""
    if not isinstance(name, str) or not name.strip():
        return None
    s = _BEDROCK_RE.sub("", _PREFIX_RE.sub("", name.strip().lower()))
    prev = None
    while prev != s:
        prev, s = s, _SUFFIX_RE.sub("", s)
    return s or None


def price_for(model: Any) -> tuple[str | None, dict[str, Any] | None]:
    """(cle du tarif, tarif) ou (cle normalisee, None) pour un modele sans prix connu."""
    key = normalize_model(model)
    entry = PRICING["models"].get(key) if key else None
    if entry and "same_as" in entry:
        key, entry = entry["same_as"], PRICING["models"].get(entry["same_as"])
    return key, entry


def cost_of(parts: dict[str, Any] | None, model: Any, per_request: bool = True) -> dict[str, Any]:
    """Cout estime d'un releve (ou d'un total) : {low, high, priced, price_key}. Ecriture en cache de duree inconnue :
    tarif court (low) a tarif long (high). Tarif long contexte : seulement pour un releve d'UNE requete."""
    key, entry = price_for(model)
    if not parts or not parts.get("complete") or entry is None:
        return {"low": None, "high": None, "priced": False, "price_key": key}
    rates = entry["rates"]
    if per_request and entry.get("long_above") and (parts.get("prompt") or 0) > entry["long_above"]:
        rates = entry["long"]
    write = parts.get("cache_write") or 0
    w5, w1 = parts.get("cache_write_5m"), parts.get("cache_write_1h")
    base = ((parts["uncached_input"] - write) * rates["input"] + (parts.get("cached_input") or 0) * rates["read"]
            + parts["output"] * rates["output"])
    if write and w5 is not None and w1 is not None and w5 + w1 == write:
        low = high = base + w5 * rates["write_short"] + w1 * rates["write_long"]
    else:
        low, high = base + write * rates["write_short"], base + write * rates["write_long"]
    return {"low": low / _MTOK, "high": high / _MTOK, "priced": True, "price_key": key}


_SUM_KEYS = ("uncached_input", "cached_input", "cache_write", "output", "reasoning")


def _blank() -> dict[str, Any]:
    return {"requests": 0, **{k: 0 for k in _SUM_KEYS}, "cache_write_known": 0, "cost_low": 0.0, "cost_high": 0.0,
            "priced_requests": 0, "unpriced_tokens": 0, "unpriced_models": set()}


def _add(acc: dict[str, Any], parts: dict[str, Any], cost: dict[str, Any], requests: int, model: Any) -> None:
    acc["requests"] += requests
    for k in _SUM_KEYS:
        acc[k] += parts.get(k) or 0
    acc["cache_write_known"] += requests if parts.get("cache_write") is not None else 0
    if cost["priced"]:
        acc["cost_low"] += cost["low"]
        acc["cost_high"] += cost["high"]
        acc["priced_requests"] += requests
    else:
        acc["unpriced_tokens"] += (parts.get("uncached_input") or 0) + (parts.get("cached_input") or 0) + (parts.get("output") or 0)
        acc["unpriced_models"].add(str(model or "inconnu"))


def _finish(acc: dict[str, Any]) -> dict[str, Any]:
    """Somme publiee : unite (total), cout estime (milieu de la fourchette) ; ensembles ramenes a des listes."""
    priced = acc["priced_requests"] > 0
    total = acc["uncached_input"] + acc["output"]
    return {"requests": acc["requests"], **{k: acc[k] for k in _SUM_KEYS},
            "cache_write_known_for": acc["cache_write_known"], "total": total,
            "all_tokens": total + acc["cached_input"],
            "cost_usd_est": round((acc["cost_low"] + acc["cost_high"]) / 2, 6) if priced else None,
            "cost_usd_low": round(acc["cost_low"], 6) if priced else None,
            "cost_usd_high": round(acc["cost_high"], 6) if priced else None,
            "unpriced_tokens": acc["unpriced_tokens"], "unpriced_models": sorted(acc["unpriced_models"])}


# ---------------------------------------------------------------------------------------------- releves et totaux
def _records(view: SessionView) -> dict[str, list[dict[str, Any]]]:
    """Releves par requete de chaque agent, dedoublonnes (fil, identifiant de reponse ou rang), dans l'ordre."""
    per: dict[str, dict[Any, dict[str, Any]]] = defaultdict(dict)
    for m in view.markers:
        u = m.meta.get("usage") if m.phase == S.PHASE_USAGE else None
        if not isinstance(u, dict) or u.get("scope") != "response":
            continue
        parts = usage_parts(u)
        if parts is None:
            continue
        agent = str(m.agent_id or u.get("agent_id") or "main")
        index = u.get("index") if isinstance(u.get("index"), int) else None
        ident = u.get("response_id") or (index if index is not None else m.ns)
        # * Ni rang ni fenetre (demande de compaction ou model_call de Claude Code) : la requete n'appartient a aucune
        #   fenetre de la conversation, fenetre None (jamais la fenetre 0). Un releve plus ancien sans fenetre mais
        #   avec un rang reste dans la fenetre 0, comme avant.
        window = None if index is None and u.get("window") is None else as_count(u.get("window"))
        per[agent][(str(u.get("thread_id")), str(ident))] = {
            **parts, "agent": agent, "index": index,
            "window": window, "ns": m.ns, "time": m.time, "model": m.model,
            "latency_ms": _int(u.get("latency_ms")), "source": u.get("source"), "input_tokens": _int(u.get("input_tokens"))}
    out = {}
    for agent, d in per.items():
        out[agent] = sorted(d.values(), key=lambda r: (r["index"] if r["index"] is not None else -1, r["ns"]))
    return out


def _known_models(view: SessionView) -> dict[str, tuple[str, str]]:
    """Agent -> (modele connu, base) : fil principal = modele de la session (son SessionStart / turn_context) ;
    sous-agent = modele etabli par correlate (reponse de l'outil Agent, turn_context du fil, transcript)."""
    out: dict[str, tuple[str, str]] = {}
    # ! Le modele de la vue peut venir du debut d'un sous-agent quand le fil principal n'en ecrit pas : seul celui du
    #   debut du fil principal vaut pour lui.
    main = next((m.meta["model"] for m in view.markers if m.phase == S.PHASE_SESSION_START and not m.agent_id
                 and isinstance(m.meta.get("model"), str) and m.meta["model"]), None)
    if main:
        out["main"] = (main, "modele du fil principal (debut de session)")
    for a in view.agent_infos:
        if a.model:
            out[a.agent_id] = (a.model, a.model_basis or "modele connu de l'agent")
    return out


def _candidates(view: SessionView, records: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Totaux candidats de chaque agent. Les totaux recalcules pour une tranche (`sliced`) sont ignores : la tranche
    garde ses releves par requete, sommes ici directement."""
    cands: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for agent, recs in records.items():
        parts = {k: sum(r[k] or 0 for r in recs) for k in _SUM_KEYS} | {"complete": any(r["complete"] for r in recs)}
        cands[agent].append({"source": "responses", "rank": 2, "requests": len(recs), "parts": parts,
                             "basis": f"{len(recs)} releve(s) par requete ecrits par le client, sommes"})
    for m in view.markers:
        u = m.meta.get("usage") if m.phase == S.PHASE_USAGE else None
        if not isinstance(u, dict) or u.get("sliced") or u.get("scope") not in ("thread", "session"):
            continue
        src = str(u.get("source") or "")
        if u.get("scope") == "thread":
            agent = str(u.get("agent_id") or "main")
            cands[agent].append({"source": "thread", "rank": 1, "requests": as_count(u.get("requests")),
                                 "parts": usage_parts(u), "basis": "total du fil (releves token_usage_record sommes a l'import)"})
            continue
        agents = u.get("agents") if isinstance(u.get("agents"), dict) else m.meta.get("agents")
        if src in _CLAUDE_TRANSCRIPTS:
            # * Total de session d'un transcript Claude : fil principal seulement, les sous-agents sont dans `agents`.
            if as_count(u.get("requests")) or usage_parts(u).get("complete"):
                cands["main"].append({"source": "transcript", "rank": 0, "requests": as_count(u.get("requests")),
                                      "parts": usage_parts(u), "basis": "total du transcript principal (import)",
                                      "model": u.get("model")})
            for aid, entry in (agents.items() if isinstance(agents, dict) else ()):
                if isinstance(entry, dict):
                    cands[str(aid)].append({"source": "agent_transcript", "rank": 0, "requests": as_count(entry.get("requests")),
                                            "parts": usage_parts(entry), "basis": "totaux du transcript du sous-agent",
                                            "model": entry.get("model")})
        else:
            cands["main"].append({"source": "imported_session", "rank": -1, "requests": as_count(u.get("requests")),
                                  "parts": usage_parts(u), "model": u.get("model"),
                                  "basis": f"total de session importe ({src or 'source inconnue'}) ; perimetre non precise"})
    return cands


def _choose(cands: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Le plus complet : le plus de requetes ; a egalite, les releves par requete (detail par modele et par fenetre)."""
    usable = [c for c in cands if c.get("parts") and c["parts"].get("complete")]
    return max(usable, key=lambda c: (c["requests"], c["rank"])) if usable else None


# ---------------------------------------------------------------------------------------------- definitions (C6)
def _est(nbytes: int) -> int:
    """Tokens ESTIMES depuis des octets : reserve aux definitions d'outils, dont aucun releve ne donne le poids."""
    return round(nbytes / BYTES_PER_TOKEN)


def _inventory_timelines(view: SessionView) -> dict[str, list[tuple[int, dict[str, list[int]]]]]:
    """Agent -> [(instant, proprietaire -> [outils, octets, octets de definitions completes, outils differes])] : etat
    des definitions apres chaque marqueur d'inventaire, toutes natures confondues (definitions, instructions MCP, outils
    differes). Proprietaire "" = integre au client. Les instructions Claude Code sont rangees sous le nom du serveur dans
    ses outils (`claude.ai Figma` -> `claude_ai_Figma`) : une seule ligne par serveur."""
    per: dict[str, list[Any]] = defaultdict(list)
    for m in view.markers:
        inv = m.meta.get("inventory") if m.phase == S.PHASE_CONTEXT_INVENTORY else None
        if isinstance(inv, dict):
            per[str(m.agent_id or "main")].append((m.ns, inv))
    out: dict[str, list[tuple[int, dict[str, list[int]]]]] = {}
    for agent, items in per.items():
        state: dict[str, dict[str, Any]] = {}
        timeline = []
        for ns, inv in sorted(items, key=lambda x: x[0]):
            state[str(inv.get("kind") or "?")] = inv
            owners: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
            for kind, cur in state.items():
                count_tools = kind != "mcp_instructions"
                # * Outils differes de Claude Code : leurs seuls noms. Ceux de Codex (`tool_search_output`) arrivent
                #   avec leurs definitions entieres : ils comptent comme des definitions completes.
                names_only = kind == "deferred_tools" and str(cur.get("source") or "").startswith("claude:")
                full = kind == "tool_definitions" or (kind == "deferred_tools" and not names_only)
                servers = cur.get("by_server") if isinstance(cur.get("by_server"), dict) else {}
                for server, row in servers.items():
                    if isinstance(row, dict):
                        key = INV.tool_prefix_of(str(server)) if kind == "mcp_instructions" else str(server)
                        tools, nbytes = as_count(row.get("tools")), as_count(row.get("bytes"))
                        owners[key][0] += tools if count_tools else 0
                        owners[key][1] += nbytes
                        owners[key][2] += nbytes if full else 0
                        owners[key][3] += tools if names_only else 0
                b = cur.get("builtin") if isinstance(cur.get("builtin"), dict) else {}
                owners[""][0] += as_count(b.get("tools")) if count_tools else 0
                owners[""][1] += as_count(b.get("bytes"))
            timeline.append((ns, {k: list(v) for k, v in owners.items()}))
        out[agent] = timeline
    return out


def _definitions(view: SessionView, records: dict[str, list[dict[str, Any]]],
                 requests_of: dict[str, int]) -> dict[str, Any] | None:
    """Poids ESTIME des definitions d'outils : octets / 4. Lues par chaque requete de l'agent (etat en vigueur a
    l'instant de la requete ; avant le premier inventaire, le premier) ; ajoutees une fois, puis a chaque hausse.
    `deferred` : serveur dont le contexte ne porte que des outils differes (leurs noms) et ses instructions, sans
    aucune definition complete ; un serveur vu par ses seules instructions n'est pas reconnu comme differe."""
    timelines = _inventory_timelines(view)
    if not timelines:
        return None
    owners: dict[str, dict[str, Any]] = defaultdict(lambda: {"tools": 0, "bytes": 0, "added_bytes": 0, "read_bytes": 0,
                                                             "contexts": 0, "full_bytes": 0, "deferred_tools": 0})
    bases = set()
    for agent, timeline in timelines.items():
        stamps = [ns for ns, _ in timeline]
        recs = records.get(agent) or []
        reads: dict[str, int] = defaultdict(int)
        if recs:
            bases.add("requetes : releves par requete")
            for r in recs:
                i = max(0, bisect.bisect_right(stamps, r["ns"]) - 1)
                for owner, snap in timeline[i][1].items():
                    reads[owner] += snap[1]
        elif requests_of.get(agent):
            bases.add("requetes : nombre du total de l'agent x derniere definition connue")
            for owner, snap in timeline[-1][1].items():
                reads[owner] += snap[1] * requests_of[agent]
        prev: dict[str, int] = {}
        added: dict[str, int] = defaultdict(int)
        for _ns, state in timeline:
            for owner, snap in state.items():
                added[owner] += max(0, snap[1] - prev.get(owner, 0))
                prev[owner] = snap[1]
        for owner, (tools, nbytes, full_bytes, deferred_tools) in timeline[-1][1].items():
            row = owners[owner]
            row["tools"] = max(row["tools"], tools)
            row["bytes"] = max(row["bytes"], nbytes)
            row["full_bytes"] = max(row["full_bytes"], full_bytes)
            row["deferred_tools"] = max(row["deferred_tools"], deferred_tools)
            row["contexts"] += 1
        for owner in set(added) | set(reads):
            owners[owner]["added_bytes"] += added.get(owner, 0)
            owners[owner]["read_bytes"] += reads.get(owner, 0)
    rows = {owner: {"tools": r["tools"], "bytes": r["bytes"], "contexts": r["contexts"], "tokens_est": _est(r["bytes"]),
                    "tokens_added_est": _est(r["added_bytes"]), "tokens_read_est": _est(r["read_bytes"]),
                    "tokens_reread_est": _est(max(0, r["read_bytes"] - r["added_bytes"])),
                    "deferred": bool(r["deferred_tools"] and not r["full_bytes"])}
            for owner, r in owners.items()}
    return {"owners": rows, "basis": " ; ".join(sorted(bases)) or "aucune requete connue"}


# ---------------------------------------------------------------------------------------------- familles d'outils
def _allocated(c: Call) -> tuple[int | None, int | None]:
    """Part par appel CALCULEE a l'import (contrat C2) : (entree non mise en cache, sortie)."""
    u = c.usage
    if not isinstance(u, dict) or u.get("source") not in MEASURED_SOURCES or u.get("scope") not in (None, "call"):
        return None, None
    return _int(u.get("uncached_input_tokens")), _int(u.get("output_tokens"))


_ROW_FIELDS = ("calls", "measured_calls", "added", "reread", "alloc_in", "alloc_out", "alloc_known", "alloc_in_known",
               "alloc_out_known", "output_bytes", "bytes_known", "truncated")
# * Cles de ventilation calculees en un seul passage : outil, famille d'outils, serveur MCP ("" hors MCP).
_ROW_KEYS: dict[str, Any] = {"tool": lambda c: c.tool_name or "?", "family": family_key,
                             "server": lambda c: c.mcp_server or ""}


def _call_row(c: Call, added: dict[str, float], resid: dict[str, int]) -> tuple[Any, ...]:
    """Contribution d'un appel aux lignes de ventilation, dans l'ordre de `_ROW_FIELDS`.

    # ! Parts d'entree et de sortie sommees chacune avec son propre compte : un appel Codex dont la reponse emettrice
    #   n'est pas reliee (sortie inconnue) garde sa part d'entree calculee. Exiger les deux parts retirait 442 299 tokens
    #   d'entree (214 appels sur 2 385) des tableaux de la session 01a11536.
    """
    a = added.get(c.key)
    a_in, a_out = _allocated(c)
    nbytes = c.output_size_bytes if isinstance(c.output_size_bytes, int) and not isinstance(c.output_size_bytes, bool)         else None
    return (1, int(a is not None), a or 0.0, (a or 0.0) * resid.get(c.key, 0), a_in or 0, a_out or 0,
            int(a_in is not None or a_out is not None), int(a_in is not None), int(a_out is not None),
            nbytes or 0, int(nbytes is not None), int(bool(c.output_truncated)))


def _add_row(rows: dict[str, dict[str, Any]], key: str, contrib: tuple[Any, ...]) -> None:
    row = rows.get(key)
    if row is None:
        row = rows[key] = dict.fromkeys(_ROW_FIELDS, 0)
        row["added"] = row["reread"] = 0.0
    for f, v in zip(_ROW_FIELDS, contrib):
        row[f] += v


def _tool_rows(view: SessionView, attr: dict[str, Any], key_of: Any) -> dict[str, dict[str, Any]]:
    """Ventilation des appels par cle : appels, tokens ajoutes et relus (mesure), parts calculees, octets bruts."""
    for name, fn in _ROW_KEYS.items():
        if key_of is fn:
            return _tool_rows_all(view, attr)[name]
    added, resid = attr["added"], attr["resid"]
    rows: dict[str, dict[str, Any]] = {}
    for c in view.calls:
        _add_row(rows, key_of(c), _call_row(c, added, resid))
    return rows


def _tool_rows_all(view: SessionView, attr: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """Les trois ventilations (outil, famille, serveur) en UN passage sur les appels, gardees dans `view.cache`.

    # ! Trois passages (familles, serveurs, outils), plus un quatrieme pour les statistiques, refaisaient le meme
    #   travail par appel ; la ventilation depend de la seule attribution, donc une fois par vue suffit.
    """
    key = f"tokens.tool_rows:{id(attr)}"
    cached = view.cache.get(key)
    if cached is not None:
        return cached
    added, resid = attr["added"], attr["resid"]
    out: dict[str, dict[str, dict[str, Any]]] = {name: {} for name in _ROW_KEYS}
    for c in view.calls:
        contrib = _call_row(c, added, resid)
        for name, fn in _ROW_KEYS.items():
            _add_row(out[name], fn(c), contrib)
    view.cache[key] = out
    return out


def _publish_row(row: dict[str, Any]) -> dict[str, Any]:
    # * `known_for` : appels avec au moins une part ; chaque part dit combien d'appels elle somme.
    return {"calls": row["calls"], "measured_calls": row["measured_calls"], "tokens_added": round(row["added"]),
            "tokens_reread": round(row["reread"]),
            "allocated": {"uncached_input": row["alloc_in"], "output": row["alloc_out"], "known_for": row["alloc_known"],
                          "uncached_input_known_for": row["alloc_in_known"], "output_known_for": row["alloc_out_known"]}
            if row["alloc_known"] else None,
            "output_bytes": row["output_bytes"] if row["bytes_known"] else None, "truncated_calls": row["truncated"]}


def tool_token_rows(view: SessionView) -> dict[str, dict[str, Any]]:
    """Outil -> appels, tokens ajoutes au contexte et relus (mesure), parts calculees a l'import, octets bruts."""
    return {k: _publish_row(r) for k, r in _tool_rows_all(view, attribute_added(view))["tool"].items()}


def allocation_counts(view: SessionView) -> dict[str, int]:
    """Appels dont la part calculee a l'import est sommee dans les ventilations : au moins une part (`any`), part
    d'entree (`input`), part de sortie (`output`)."""
    rows = _tool_rows_all(view, attribute_added(view))["tool"].values()
    return {"any": sum(r["alloc_known"] for r in rows), "input": sum(r["alloc_in_known"] for r in rows),
            "output": sum(r["alloc_out_known"] for r in rows)}


def _family_kind(key: str) -> str:
    return "mcp" if key.startswith("mcp:") else ("shell" if key.startswith("shell:") else "tool")


def _families(view: SessionView, attr: dict[str, Any], defs: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Familles d'outils, definitions et messages. Aucune coupe ici : le rendu choisit ce qu'il montre."""
    rows = [{"family": k, "kind": _family_kind(k), **_publish_row(r)}
            for k, r in _tool_rows_all(view, attr)["family"].items()]
    if defs:
        tot = {k: sum(o[k] for o in defs["owners"].values()) for k in ("tokens_added_est", "tokens_reread_est", "bytes")}
        rows.append({"family": "definitions", "kind": "definitions", "estimate": True,
                     "method": f"octets des definitions / {BYTES_PER_TOKEN} (estimation)", "basis": defs["basis"],
                     "calls": 0, "measured_calls": 0, "tokens_added": tot["tokens_added_est"],
                     "tokens_reread": tot["tokens_reread_est"], "allocated": None, "output_bytes": None,
                     "definition_bytes": tot["bytes"]})
    for name, mixed, basis in (("messages", True, "croissance du contexte sans sortie d'outil consommee, un message est entre"),
                               ("unattributed", False, "croissance du contexte sans sortie d'outil ni message observe "
                                                       "(rappel du client, piece jointe, resume), ou au-dela du plafond de "
                                                       "taille des sorties consommees")):
        part = [u for u in attr.get("unassigned") or [] if u["mixed"] is mixed]
        if part:
            rows.append({"family": name, "kind": name, "responses": len(part), "basis": basis, "calls": 0,
                         "measured_calls": 0, "tokens_added": round(sum(u["added"] for u in part)),
                         "tokens_reread": round(sum(u["added"] * u["resid"] for u in part)), "allocated": None,
                         "output_bytes": None})
    rows.sort(key=lambda r: (-(r["tokens_added"] + r["tokens_reread"]), -r["calls"], r["family"]))
    return rows


def _mcp_servers(view: SessionView, attr: dict[str, Any], defs: dict[str, Any] | None) -> list[dict[str, Any]]:
    rows = {k: _publish_row(r) for k, r in _tool_rows_all(view, attr)["server"].items() if k}
    tools: dict[str, set[str]] = defaultdict(set)
    for c in view.calls:
        if c.mcp_server:
            tools[c.mcp_server].add(str(c.mcp_tool))
    owners = (defs or {}).get("owners") or {}
    out = []
    for server in sorted(set(rows) | {o for o in owners if o}):
        r = rows.get(server) or {"calls": 0, "measured_calls": 0, "tokens_added": 0, "tokens_reread": 0, "allocated": None,
                                 "output_bytes": None, "truncated_calls": 0}
        d = owners.get(server)
        out.append({"server": server, "tools_called": len(tools.get(server, ())), **r,
                    "definitions": ({"tools": d["tools"], "bytes": d["bytes"], "contexts": d["contexts"],
                                     "tokens_est": d["tokens_est"], "tokens_added_est": d["tokens_added_est"],
                                     "tokens_reread_est": d["tokens_reread_est"], "deferred": d.get("deferred", False),
                                     "estimate": True} if d else None)})
    out.sort(key=lambda r: -(r["tokens_added"] + r["tokens_reread"] + ((r["definitions"] or {}).get("tokens_reread_est") or 0)))
    return out


def _top_outputs(view: SessionView, attr: dict[str, Any], top: int) -> list[dict[str, Any]]:
    added, resid = attr["added"], attr["resid"]
    measured = [c for c in view.calls if c.key in added]
    measured.sort(key=lambda c: -(added[c.key] * resid.get(c.key, 0)))
    return [{"key": c.key, "seq": c.seq, "agent": c.agent_key, "tool": c.tool_name, "family": family_key(c), "label": c.label,
             "tokens_added": round(added[c.key]), "later_requests": resid.get(c.key, 0),
             "tokens_reread": round(added[c.key] * resid.get(c.key, 0)), "output_bytes": c.output_size_bytes,
             "truncated": c.output_truncated} for c in measured[:top]]


# ---------------------------------------------------------------------------------------------- cache
# * Prefixe minimal qu'un fournisseur met en cache (OpenAI : 1 024 tokens) : sous ce seuil, une entree sans lecture en
#   cache n'est pas une reconstruction.
MIN_CACHED_PREFIX = 1024
REBUILD_WRITE, REBUILD_READ_DROP = "write", "read_drop"


def _request_rates(entry: dict[str, Any], prompt: Any) -> dict[str, float]:
    """Tarifs d'UNE requete, comme `cost_of` : tarif long contexte au-dela de `long_above` tokens d'entree."""
    if entry.get("long_above") and (prompt or 0) > entry["long_above"]:
        return entry["long"]
    return entry["rates"]


def _rebuild_of(r: dict[str, Any], prev: dict[str, Any] | None, first: bool, writes_reported: bool) -> tuple[str, int] | None:
    """(sorte, tokens reecrits) si la requete reconstruit le cache, sinon None.

    # * Client qui rapporte ses ecritures (Claude) : ecriture > 50 % de l'entree, hors premiere requete de la fenetre.
    # * Client qui n'en rapporte aucune (Codex : `cache_write_input_tokens` a 0 ou absent sur chaque reponse) : la lecture
    #   en cache tombe sous 50 % de l'entree de la requete precedente de la MEME fenetre ; le prefixe renvoye hors cache
    #   (entree precedente, ou entree courante si plus petite, moins la lecture) est paye au tarif d'entree puis remis en
    #   cache par le fournisseur : il compte comme reecrit.
    """
    prompt = r.get("prompt")
    if first or prev is None or not prompt:
        return None
    if writes_reported:
        write = r.get("cache_write")
        return (REBUILD_WRITE, write) if write and write > REBUILD_SHARE * prompt else None
    before, cached = prev.get("prompt"), r.get("cached_input")
    if prev["window"] != r["window"] or cached is None or not before or before < MIN_CACHED_PREFIX:
        return None
    resent = min(before, prompt) - cached
    return (REBUILD_READ_DROP, resent) if cached < REBUILD_SHARE * before and resent > 0 else None


def _rebuild_extra(kind: str, r: dict[str, Any], tokens: int, rates: dict[str, float]) -> tuple[float, float]:
    """Surcout (bas, haut) en $ d'une reconstruction par rapport a une lecture en cache des memes tokens.

    # * Ecriture dont la requete donne la repartition 5 min / 1 h : chaque part a son tarif (cout exact, comme
    #   `cost_of`) ; repartition inconnue : tarif court (bas) a tarif long (haut). Chute de lecture : tarif d'entree.
    """
    read = rates["read"]
    if kind == REBUILD_READ_DROP:
        v = tokens * (rates["input"] - read) / _MTOK
        return v, v
    w5, w1 = r.get("cache_write_5m"), r.get("cache_write_1h")
    if w5 is not None and w1 is not None and w5 + w1 == tokens:
        v = (w5 * (rates["write_short"] - read) + w1 * (rates["write_long"] - read)) / _MTOK
        return v, v
    return tokens * (rates["write_short"] - read) / _MTOK, tokens * (rates["write_long"] - read) / _MTOK


def _cache(records: dict[str, list[dict[str, Any]]], totals: dict[str, Any], model_of: Any, cap: int) -> dict[str, Any]:
    """Taux de lecture en cache et reconstructions (`_rebuild_of`). L'ecart avant une reconstruction (moins sa latence
    quand elle est connue) dit souvent pourquoi : cache expire apres une pause."""
    recs = [r for L in records.values() for r in L]
    cached = sum(r["cached_input"] or 0 for r in recs) if recs else totals.get("cached_input") or 0
    uncached = sum(r["uncached_input"] or 0 for r in recs) if recs else totals.get("uncached_input") or 0
    rebuilds = []
    for agent, L in records.items():
        writes_reported = any(r.get("cache_write") for r in L)
        seen_windows: set[int] = set()
        prev = None
        for r in L:
            if r["window"] is None:
                # ! Requete hors fenetre (demande de compaction, model_call) : comptee dans le taux de lecture, les
                #   requetes, les totaux et les couts, mais ni premiere requete d'une fenetre ni requete precedente.
                #   Constate le 2026-12-12 (3cf06b60, 064311fe) : classee avant la requete 0, elle prenait la place de
                #   premiere de la fenetre 0 et l'ecriture initiale du cache devenait une reconstruction (0,41 $ a 0,82 $).
                continue
            first = r["window"] not in seen_windows
            seen_windows.add(r["window"])
            hit = _rebuild_of(r, prev, first, writes_reported)
            if hit is not None:
                kind, tokens = hit
                prompt = r["prompt"]
                gap_ms = (r["ns"] - prev["ns"]) / 1e6 if r["ns"] and prev["ns"] else None
                if gap_ms is not None and r.get("latency_ms") is not None:
                    gap_ms -= r["latency_ms"]
                model = r["model"] or model_of(agent)
                _key, entry = price_for(model)
                low, high = _rebuild_extra(kind, r, tokens, _request_rates(entry, prompt)) if entry else (None, None)
                rebuilds.append({"agent_id": agent, "index": r["index"], "window": r["window"], "ns": r["ns"], "time": r["time"],
                                 "kind": kind, "input_tokens": prompt, "cache_write_tokens": tokens,
                                 "cached_input_tokens": r.get("cached_input"),
                                 "previous_input_tokens": prev.get("prompt") if kind == REBUILD_READ_DROP else None,
                                 "share": round(tokens / prompt, 3),
                                 "idle_gap_ms": None if gap_ms is None else max(0, round(gap_ms)), "model": model,
                                 "extra_cost_usd_est": None if low is None else round((low + high) / 2, 6),
                                 "extra_cost_usd_low": None if low is None else round(low, 6),
                                 "extra_cost_usd_high": None if high is None else round(high, 6)})
            prev = r
    rebuilds.sort(key=lambda x: -x["cache_write_tokens"])
    known = sum(1 for r in recs if r.get("cache_write") is not None)
    priced = [x for x in rebuilds if x["extra_cost_usd_low"] is not None]
    return {"hit_ratio": round(cached / (cached + uncached), 4) if cached + uncached else None,
            "basis": ("entree lue en cache / entree totale, sur les releves par requete" if recs
                      else "entree lue en cache / entree totale, sur les totaux"),
            "requests": len(recs), "cache_write_known_for": known, "threshold_share": REBUILD_SHARE,
            "rebuilds_total": len(rebuilds), "rebuild_write_tokens": sum(x["cache_write_tokens"] for x in rebuilds),
            "rebuilds_by_kind": {k: n for k in (REBUILD_WRITE, REBUILD_READ_DROP)
                                 if (n := sum(1 for x in rebuilds if x["kind"] == k))},
            "rebuild_extra_cost_usd_est": round(sum(x["extra_cost_usd_est"] for x in priced), 6) if priced else None,
            "rebuild_extra_cost_usd_low": round(sum(x["extra_cost_usd_low"] for x in priced), 6) if priced else None,
            "rebuild_extra_cost_usd_high": round(sum(x["extra_cost_usd_high"] for x in priced), 6) if priced else None,
            "rebuilds": rebuilds[:cap],
            "note": ("reconstruction : ecriture en cache > 50 % de l'entree apres la premiere requete de la fenetre ; client "
                     "qui ne rapporte aucune ecriture en cache (Codex) : lecture en cache < 50 % de l'entree de la requete "
                     "precedente de la meme fenetre, le prefixe renvoye hors cache comptant comme reecrit ; surcout estime "
                     "= tokens reecrits x (tarif d'ecriture 5 min ou 1 h selon la repartition donnee par la requete, "
                     "sinon fourchette tarif court - tarif long ; tarif d'entree pour une chute de lecture) - tarif de "
                     "lecture" if recs else "aucun releve par requete")}


# ---------------------------------------------------------------------------------------------- assemblage
def _settings(cfg: dict[str, Any] | None) -> dict[str, int]:
    user = ((cfg or {}).get("report") or {}).get("tokens") or {}
    return {k: int(user.get(k, v)) for k, v in DEFAULTS.items()}


def token_breakdown(view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Ventilation des tokens de la session (contrat A1). Fonction pure de la vue, serialisable en JSON ; ne leve pas
    sur une donnee absente : `measured` False et champs None. Calcule une fois par vue et par reglage (lecture seule)."""
    st = _settings(cfg)
    cache_key = f"tokens.breakdown:{st['top_outputs']}:{st['max_rebuilds']}"
    cached = view.cache.get(cache_key)
    if cached is not None:
        return cached
    result = _breakdown(view, st)
    view.cache[cache_key] = result
    return result


def session_totals(view: SessionView) -> dict[str, Any] | None:
    """Totaux de la session, fil principal et sous-agents compris, selon les regles de `token_breakdown` (source la
    plus complete de chaque agent) ; None si aucun agent n'a de tokens mesures. Cles : requests, uncached_input,
    cached_input, cache_write, output, reasoning, total (unite), all_tokens (avec l'entree lue en cache), cout estime."""
    agents = _agent_totals(view)
    return _finish(agents["totals_acc"]) if agents["by_agent"] else None


def _agent_totals(view: SessionView) -> dict[str, Any]:
    """Tokens de chaque agent (source la plus complete), sommes de la session et par modele ; calcule une fois par vue."""
    cached = view.cache.get("tokens.agents")
    if cached is None:
        cached = view.cache["tokens.agents"] = _agents(view)
    return cached


def _agents(view: SessionView) -> dict[str, Any]:
    records = _records(view)
    known = _known_models(view)
    infos = {a.agent_id: a for a in view.agent_infos}
    labels = agent_labels(view.agents, [{"agent_id": a.agent_id, "nickname": a.nickname} for a in view.agent_infos])
    cands = _candidates(view, records)
    totals_acc, split = _blank(), {"main": _blank(), "subagents": _blank()}
    by_model: dict[str, dict[str, Any]] = defaultdict(lambda: {"acc": _blank(), "bases": set()})
    by_agent, last_request_only, without = [], [], []
    requests_of: dict[str, int] = {}
    for agent in sorted(set(cands) | set(infos) | {"main"}, key=lambda a: (a != "main", a)):
        chosen = _choose(cands.get(agent, []))
        info = infos.get(agent)
        if chosen is None:
            u = info.usage if info else None
            if isinstance(u, dict) and u.get("scope") == "agent" and info.usage_basis == AGENT_USAGE_LAST_REQUEST:
                parts = usage_parts(u) or {}
                last_request_only.append({"agent_id": agent, "label": labels.get(agent, agent), "basis": AGENT_USAGE_LAST_REQUEST,
                                          **{k: parts.get(k) for k in _SUM_KEYS}})
            elif agent != "main" or view.calls:
                if info is None or info.classification != "stop_only":
                    without.append(agent)
            continue
        acc = _blank()
        entry_model = chosen.get("model")
        fallback_model, fallback_basis = known.get(agent) or (entry_model, "transcript" if entry_model else None)
        models_seen = set()
        if chosen["source"] == "responses":
            for r in records[agent]:
                model, basis = (r["model"], "observe sur la requete") if r["model"] else (fallback_model, fallback_basis)
                cost = cost_of(r, model)
                _add(acc, r, cost, 1, model)
                bm = by_model[str(model or "inconnu")]
                _add(bm["acc"], r, cost, 1, model)
                bm["bases"].add(basis or "inconnu")
                models_seen.add(model or "inconnu")
        else:
            model = fallback_model
            cost = cost_of(chosen["parts"], model, per_request=False)
            _add(acc, chosen["parts"], cost, chosen["requests"], model)
            bm = by_model[str(model or "inconnu")]
            _add(bm["acc"], chosen["parts"], cost, chosen["requests"], model)
            bm["bases"].add(fallback_basis or "inconnu")
            models_seen.add(model or "inconnu")
        requests_of[agent] = chosen["requests"]
        for target in (totals_acc, split["main" if agent == "main" else "subagents"]):
            _merge(target, acc)
        row = _finish(acc)
        by_agent.append({"agent_id": agent, "label": labels.get(agent, agent), "agent_type": info.agent_type if info else None,
                         "parent_agent_id": (info.parent_agent_id if info else None),
                         "model": next(iter(models_seen)) if len(models_seen) == 1 else None, "models": sorted(models_seen),
                         "source": chosen["source"], "basis": chosen["basis"], **row})
    return {"records": records, "known": known, "totals_acc": totals_acc, "split": split, "by_model": by_model,
            "by_agent": by_agent, "last_request_only": last_request_only, "without": without, "requests_of": requests_of}


def _breakdown(view: SessionView, st: dict[str, int]) -> dict[str, Any]:
    agents = _agent_totals(view)
    records, known, by_agent = agents["records"], agents["known"], agents["by_agent"]
    totals_acc, split, by_model = agents["totals_acc"], agents["split"], agents["by_model"]
    last_request_only, without, requests_of = agents["last_request_only"], agents["without"], agents["requests_of"]

    def model_of(agent: str) -> str | None:
        return (known.get(agent) or (None, None))[0]

    measured = bool(by_agent)
    attr = attribute_added(view)
    defs = _definitions(view, records, requests_of)
    totals = _finish(totals_acc)
    cost_note = (f"estimation : tarifs publics au {PRICING['as_of']} (USD par million de tokens), ecriture en cache de "
                 "duree inconnue entre tarif court et tarif long ; aucune donnee de facturation lue")
    totals |= {"split": {k: _finish(v) for k, v in split.items()},
               "cost": {"kind": "estimate", "method": cost_note, "prices_as_of": PRICING["as_of"],
                        "low": totals["cost_usd_low"], "high": totals["cost_usd_high"],
                        "unpriced_tokens": totals["unpriced_tokens"], "unpriced_models": totals["unpriced_models"]},
               "last_request_only": last_request_only, "agents_without_tokens": without}
    models = []
    for name, d in by_model.items():
        row = _finish(d["acc"])
        key, entry = price_for(None if name == "inconnu" else name)
        models.append({"model": name, "bases": sorted(d["bases"]), "price_key": key if entry else None, **row})
    models.sort(key=lambda r: -r["total"])
    tools = [{"tool": k, **r} for k, r in tool_token_rows(view).items()]
    tools.sort(key=lambda r: (-(r["tokens_added"] + r["tokens_reread"]), -r["calls"], r["tool"]))
    return {
        "measured": measured, "unit": UNIT, "totals": totals, "by_agent": by_agent, "by_model": models,
        "by_family": _families(view, attr, defs), "by_mcp_server": _mcp_servers(view, attr, defs), "by_tool": tools,
        "top_outputs": _top_outputs(view, attr, st["top_outputs"]),
        "cache": _cache(records, totals, model_of, st["max_rebuilds"]),
        "pricing": {"as_of": PRICING["as_of"], "sources": PRICING["sources"], "kind": "estimate"},
        "provenance": _provenance(by_agent, last_request_only, attr, defs, cost_note),
    }


def _merge(target: dict[str, Any], acc: dict[str, Any]) -> None:
    for k in ("requests", *_SUM_KEYS, "cache_write_known", "cost_low", "cost_high", "priced_requests", "unpriced_tokens"):
        target[k] += acc[k]
    target["unpriced_models"] |= acc["unpriced_models"]


def _provenance(by_agent: list[dict[str, Any]], last_request_only: list[dict[str, Any]], attr: dict[str, Any],
                defs: dict[str, Any] | None, cost_note: str) -> str:
    sources = defaultdict(int)
    for r in by_agent:
        sources[r["source"]] += 1
    names = {"responses": "releves par requete", "thread": "totaux de fil (rollout)", "transcript": "transcript principal",
             "agent_transcript": "transcripts de sous-agents", "imported_session": "total de session importe"}
    parts = ["unite : entree non mise en cache + sortie (l'entree lue en cache est donnee a part)"]
    parts.append("tokens par agent : " + (", ".join(f"{names.get(k, k)} ({n} agent(s))" for k, n in sorted(sources.items()))
                                          if sources else "aucun releve"))
    if last_request_only:
        parts.append(f"{len(last_request_only)} sous-agent(s) avec la seule reponse de l'outil Agent : derniere requete "
                     "seulement, hors totaux")
    parts.append("familles : tokens ajoutes = croissance mesuree de l'entree de la requete qui consomme la sortie, partagee "
                 "au prorata des parts calculees a l'import, plafonnee par la taille de chaque sortie (excedent : "
                 f"{round((attr.get('capped') or {}).get('unassigned_tokens') or 0)} tokens non attribues) ; relus = ajoutes "
                 f"x requetes suivantes de la fenetre ({len(attr.get('added') or {})} sortie(s) mesuree(s))")
    if defs:
        parts.append(f"definitions d'outils : ESTIMATION, octets / {BYTES_PER_TOKEN} ({defs['basis']})")
    parts.append("cout : " + cost_note)
    return " ; ".join(parts)
