"""Textes courts des sections de synthese du rapport ("Gains possibles", "Ou part le temps", "Agents").

Partages par les vues Markdown et Rich : des lignes en francais, sans mise en forme propre a l'une des deux, lues
dans le rapport JSON (sections `timing`, `agent_tree`, `findings`, `mcp`, `finding_cost_union`). Rien n'est recalcule
ici et rien n'est deduit : une valeur absente reste "inconnu".
"""
from __future__ import annotations

from typing import Any

from agentwatch.detectors.repeated_calls import fmt_duration
from agentwatch.reports.savings import _range, token_range

BUDGET_FR = (("model_ms", "modele"), ("tool_ms", "outils"), ("wait_ms", "attente"), ("failed_ms", "appels en echec"),
             ("pre_exec_ms", "avant execution"), ("idle_ms", "inactif"))
WAIT_FR = {"subagent": "sous-agents lances", "tool": "outils d'attente ou de sondage", "sleep": "pauses shell"}
GAP_FR = {"inside_turn": "pendant un tour", "between_turns": "entre deux tours", "unknown": "tour inconnu"}
BUCKET_FR = {"model": "modele", "tool": "outil", "wait": "attente", "failed": "echec", "pre_exec": "avant execution"}
ADVICE_FR = {"polling": "sondage", "slow_calls": "appels lents", "large_outputs": "grosses sorties",
             "failures": "echecs", "unused_server": "serveur inutilise", "heavy_definitions": "definitions lourdes"}


def duration(ms: Any) -> str:
    return "inconnu" if ms is None else fmt_duration(ms / 1000)


def share(part: Any, whole: Any) -> str:
    return f"{100 * part / whole:.0f} %" if part is not None and whole else "-"


def gain_text(est: dict[str, Any] | None) -> str | None:
    """Gain en une ligne courte, par exemple "1 200 a 5 400 tokens, 12 s a 40 s (estimation)" ; None si rien n'est
    chiffre."""
    if not isinstance(est, dict):
        return None
    parts = []
    tok = token_range(est)
    if tok:
        parts.append(f"{tok} tokens")
    when = _range(est.get("time_ms_low"), est.get("time_ms_high"), duration)
    if when:
        parts.append(when)
    return f"{', '.join(parts)} (estimation)" if parts else None


def _gain_key(est: dict[str, Any] | None) -> tuple[float, float]:
    est = est if isinstance(est, dict) else {}
    return (-(est.get("uncached_high") or 0), -(est.get("time_ms_high") or 0))


# ---------------------------------------------------------------------------------------------- gains possibles
def gains_lines(report: dict[str, Any], top: int = 5) -> list[str]:
    """Gains estimes de la session : union des signalements actifs, plus gros signalements, conseils MCP chiffres."""
    out: list[str] = []
    union = report.get("finding_cost_union") or {}
    if gain_text(union.get("savings_estimate")):
        out.append(f"Ensemble des signalements actifs (tokens : entree non mise en cache + sortie) : "
                   f"{gain_text(union['savings_estimate'])} ; chaque appel et chaque reponse du modele comptes une fois.")
    active = [f for f in report.get("findings") or []
              if not ((f.get("feedback") or {}).get("mark") == "false-positive") and gain_text(f.get("savings"))]
    active.sort(key=lambda f: _gain_key(f.get("savings")))
    for f in active[:top]:
        out.append(f"- {_short(f.get('title'), 90)} ({f.get('rule_id')}, confiance {f.get('confidence')}) : "
                   f"{gain_text(f['savings'])}")
    if len(active) > top:
        out.append(f"- ... et {len(active) - top} autre(s) signalement(s) chiffre(s) (export JSON)")
    advice = [a for a in ((report.get("mcp") or {}).get("advice") or []) if gain_text(a.get("savings"))]
    advice.sort(key=lambda a: _gain_key(a.get("savings")))
    for a in advice[:3]:
        where = f"{a['server']}/{a['tool']}" if a.get("tool") else a.get("server")
        out.append(f"- MCP {where} ({ADVICE_FR.get(a.get('kind'), a.get('kind'))}) : {gain_text(a['savings'])}")
    if not out:
        return ["Aucun gain chiffre : aucun signalement ni conseil MCP ne retire de travail mesurable dans cette session."]
    if len(active) > 1:
        out.append("Les gains des signalements se recouvrent : seul l'ensemble se lit comme un total.")
    return out


# ---------------------------------------------------------------------------------------------- ou part le temps
def time_lines(timing: dict[str, Any] | None) -> list[str]:
    """Synthese du temps de la session : repartition exclusive, attente, concurrence, modele, pauses, appels longs."""
    if not isinstance(timing, dict):
        return ["Temps non calcule pour ce rapport."]
    if not timing.get("measured"):
        return [f"Temps non mesure : {timing.get('method') or 'aucune activite horodatee'}."]
    span, b = timing["span_ms"], timing["budget"]
    out = [f"Duree murale de la session : {duration(span)}, de la premiere a la derniere activite. Chaque instant compte "
           "une fois : echec > attente > outil > avant execution > modele > inactif.",
           "Repartition : " + " ; ".join(f"{label} {duration(b[k])} ({share(b[k], span)})" for k, label in BUDGET_FR
                                         if b.get(k))]
    wd = timing.get("wait_detail_ms") or {}
    if b.get("wait_ms"):
        out.append("Attente : " + " ; ".join(f"{WAIT_FR.get(k, k)} {duration(v)}" for k, v in wd.items() if v))
    conc = timing.get("concurrency") or {}
    out.append(f"Concurrence maximale : {conc.get('calls', 0)} appel(s) en meme temps, {conc.get('agents', 0)} agent(s) "
               f"actif(s) en meme temps ; temps actif cumule des agents : {duration(timing.get('agent_time_ms'))}.")
    model = timing.get("model") or {}
    if model.get("responses"):
        ttft = model.get("ttft")
        first = (f" ; premier token : mediane {duration(ttft['median_ms'])} ({ttft['samples']} reponses)"
                 if ttft and ttft.get("samples") else "")
        out.append(f"Modele : {model['responses']} reponse(s) placee(s), duree mediane {duration(model.get('median_ms'))}, "
                   f"p90 {duration(model.get('p90_ms'))}{first}.")
    elif model.get("turn_inferred_lanes"):
        out.append("Modele : aucun releve par reponse ; temps des tours hors appel attribue au modele (deduit).")
    gaps = timing.get("idle_gaps_total") or {}
    if gaps.get("count"):
        kinds = [f"{duration(g['ms'])} {GAP_FR.get(g.get('kind'), '')}".strip() for g in (timing.get("idle_gaps") or [])[:3]]
        out.append(f"Pauses de plus de {gaps['threshold_s']} s : {gaps['count']}, {duration(gaps['ms'])} au total"
                   + (f" (plus longues : {', '.join(kinds)})" if kinds else "") + ".")
    longest = timing.get("longest_calls") or []
    if longest:
        out.append("Appels les plus longs : " + " ; ".join(
            f"#{c['seq']} {c.get('tool')} {duration(c.get('wall_ms'))} ({BUCKET_FR.get(c.get('bucket'), c.get('bucket'))})"
            for c in longest[:5]))
    tools = timing.get("top_tools") or []
    if tools:
        out.append("Outils qui prennent le plus de temps (duree murale cumulee) : " + " ; ".join(
            f"{t['family']} {duration(t.get('sum_ms'))} sur {t['calls']} appel(s)" for t in tools[:5]))
    return out


LANE_HEADERS = ("Agent", "Etendue", "Actif", "Modele", "Outils", "Attente", "Echecs", "Avant exec.", "Inactif")


def lane_rows(timing: dict[str, Any] | None, cap: int = 12) -> tuple[list[list[str]], int]:
    """Lignes du tableau des couloirs (duree et part de l'etendue) et nombre de couloirs non affiches."""
    lanes = [lane for lane in (timing or {}).get("lanes") or [] if lane.get("budget")]
    rows = []
    for lane in lanes[:cap]:
        b, span = lane["budget"], lane["span_ms"]
        rows.append([str(lane.get("label") or lane["agent_id"]), duration(span), duration(lane.get("busy_ms")),
                     *(f"{duration(b[k])} ({share(b[k], span)})" if b.get(k) else "-" for k, _ in BUDGET_FR)])
    return rows, max(0, len(lanes) - cap)


# ---------------------------------------------------------------------------------------------- agents
def tree_lines(tree: dict[str, Any] | None, cap: int = 30) -> list[str]:
    """Arbre des agents, un agent par ligne, indente par profondeur ; au plus `cap` lignes."""
    if not isinstance(tree, dict) or not tree.get("id"):
        return []
    out: list[str] = []
    hidden = 0
    stack = [tree]
    while stack:
        n = stack.pop()
        if len(out) >= cap:
            hidden += 1
        else:
            out.append(f"{'  ' * int(n.get('depth') or 0)}- {_node_text(n)}")
        stack.extend(reversed(n.get("children") or []))
    if hidden:
        out.append(f"- ... et {hidden} autre(s) agent(s) (export JSON, section agent_tree)")
    return out


def _node_text(n: dict[str, Any]) -> str:
    what = ", ".join(x for x in (n.get("agent_type"), n.get("model")) if x)
    tok = (n.get("tokens") or {}).get("total")
    if tok is None and n.get("tokens_last_request_only"):
        tokens = "tokens : derniere requete seulement (non comptee)"
    else:
        tokens = f"{_n(tok)} tokens" if tok is not None else "tokens inconnus"
    text = (f"{n.get('label') or n['id']}{f' ({what})' if what else ''} : {n.get('calls', 0)} appel(s), {tokens}, "
            f"duree {duration(n.get('duration_ms'))}")
    if n.get("id") != "main":
        text += f" ; lien : {n.get('parent_basis') or 'inconnu'}"
    sub = n.get("subtree") or {}
    if n.get("children") and sub.get("agents"):
        text += f" ; sous-arbre : {sub['agents']} agent(s), {sub['calls']} appel(s), {_n(sub.get('tokens_total'))} tokens"
    return text


def _n(v: Any) -> str:
    return "inconnu" if v is None else f"{int(v):,}".replace(",", " ")


def _short(value: Any, limit: int) -> str:
    text = str(value or "").replace("\n", " ")
    return text if len(text) <= limit else text[:limit - 3] + "..."


# ---------------------------------------------------------------------------------------------- MCP
def mcp_lines(mcp: dict[str, Any] | None, servers_shown: int = 5, advice_shown: int = 3) -> list[str]:
    """Serveurs MCP de la session en quelques lignes : appels, echecs, duree cumulee, conseils."""
    if not isinstance(mcp, dict) or not mcp.get("measured"):
        return ["Aucun appel MCP dans cette session."]
    servers = mcp.get("servers") or []
    out = [f"{len(servers)} serveur(s) MCP : " + " ; ".join(
        f"{s['server']} {s['calls']} appel(s), {s['hard_errors'] + s['soft_errors'] + s['validation_errors']} echec(s), "
        f"duree cumulee {duration((s.get('durations') or {}).get('sum_ms'))}" for s in servers[:servers_shown])]
    if len(servers) > servers_shown:
        out[0] += f" ; et {len(servers) - servers_shown} autre(s)"
    for a in (mcp.get("advice") or [])[:advice_shown]:
        out.append(f"- Conseil ({ADVICE_FR.get(a.get('kind'), a.get('kind'))}) : {_short(a.get('text_fr'), 160)}")
    return out
