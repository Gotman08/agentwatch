"""Ou part le temps d'une session : modele, outils, attentes, echecs, avant execution et inactivite, par agent (contrat
A1). Fonction pure de la vue, serialisable en JSON ; ne leve pas sur une donnee absente (`measured` False, champs None).

# * Un balayage par couloir (un couloir = un agent) : chaque instant entre la premiere et la derniere activite de
#   l'agent compte UNE fois, dans la premiere categorie active selon la priorite echec > attente > outil > avant
#   execution > modele ; le reste est inactif. Les six parts somment exactement l'etendue du couloir. Le budget de la
#   session fait de meme sur tous les couloirs a la fois : il somme l'etendue de la session (temps mural).
# * Outil : duree murale d'un appel. Attente : outils d'attente, de pause ou de sondage (nom), pause shell (`sleep`,
#   `Start-Sleep`) et appel qui lance un sous-agent (le parent attend). Echec : duree d'un appel en erreur, expire,
#   refuse ou interrompu. Avant execution : debut (hook Pre) -> fin (hook Post) moins la duree ecrite par le client,
#   place au debut de l'appel (permission, traitement du hook).
# * Modele : une requete par releve par reponse (contrat C1).
#   - Codex : le releve est ecrit a la FIN de la reponse ; debut = derniere activite qui la precede (fin du dernier
#     resultat qu'elle consomme, fin de la reponse precedente, debut du tour, message entrant).
#   - Claude : le releve est date de la PREMIERE ligne de la requete ; fin = derniere ligne connue (debut du dernier
#     appel emis, sinon premiere ligne) ; debut = fin - latence de la requete quand le client l'ecrit (requete API ->
#     derniere ligne), sinon la derniere activite qui la precede. Verifie sur 1 276 requetes reelles : debut ainsi
#     calcule = fin du dernier resultat consomme + 33 ms (mediane), jamais avant.
#   - Sans releve par reponse (hooks seuls) : le temps d'un tour (UserPromptSubmit -> Stop, SubagentStart -> Stop) hors
#     appel est attribue au modele, dit DEDUIT.
# * Chaque requete garde sa base : `latency` (duree ecrite par le client), `inferred` (debut deduit de l'activite
#   precedente), `turn` (tour sans releve), `unplaced` (aucun debut connu : non comptee).
# ! Agents aux horodatages non fiables (rollout reecrit d'un bloc) : couloir liste, budget None, exclus de la session.
# * Agent vu un instant (moins d'une seconde, sans appel ni requete, ex. agent de workflow sans travail) : compte dans
#   `instant_agents`, sans couloir.
# * Reglages `report.timing` : idle_gap_s (60 : pauses listees au-dela), max_idle_gaps (20), longest_calls (10),
#   top_tools (10). Une valeur illisible garde le defaut.
"""

from __future__ import annotations

import bisect
import heapq
from collections import defaultdict
from statistics import median
from typing import Any

from agentwatch.core import schema as S
from agentwatch.core.correlate import STATUS_OPEN, Call, SessionView
from agentwatch.core.usage import as_int, usage_parts
from agentwatch.detectors import repeated_calls as G
from agentwatch.detectors.base import merge_intervals, tokens_of
from agentwatch.reports.context import family_key
from agentwatch.reports.labels import agent_labels
from agentwatch.reports.tokens import _known_models

DEFAULTS = {"idle_gap_s": 60, "max_idle_gaps": 20, "longest_calls": 10, "top_tools": 10}
NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000
FAILED_STATUSES = frozenset({S.STATUS_ERROR, S.STATUS_TIMEOUT, S.STATUS_DENIED, S.STATUS_INTERRUPTED})
# * Categories internes du balayage, dans l'ordre de priorite ; IDLE n'est jamais active.
FAILED, WAIT_AGENT, WAIT_TOOL, WAIT_SLEEP, TOOL, PRE_EXEC, MODEL, IDLE = range(8)
_ACTIVE = IDLE
WAIT_KINDS = {WAIT_AGENT: "subagent", WAIT_TOOL: "tool", WAIT_SLEEP: "sleep"}
BUDGET_KEYS = ("model_ms", "tool_ms", "wait_ms", "failed_ms", "pre_exec_ms", "idle_ms")
_BUDGET_OF = {FAILED: "failed_ms", WAIT_AGENT: "wait_ms", WAIT_TOOL: "wait_ms", WAIT_SLEEP: "wait_ms", TOOL: "tool_ms",
              PRE_EXEC: "pre_exec_ms", MODEL: "model_ms", IDLE: "idle_ms"}
BUCKET_OF_CAT = {FAILED: "failed", WAIT_AGENT: "wait", WAIT_TOOL: "wait", WAIT_SLEEP: "wait", TOOL: "tool"}
_CLIENT_DURATIONS = ("client", "client_durationMs")
_SLEEP_HEADS = {"sleep", "start-sleep"}
# * Ce qui precede une reponse du modele dans son couloir : debut de tour ou de fil, message entrant, fin de compaction.
_PRIOR_PHASES = {S.PHASE_TURN_START, S.PHASE_SESSION_START, S.PHASE_SUBAGENT_START, S.PHASE_COMPACT_END}
_INCOMING_ROLES = {"user", "agent", "agent_instruction"}
_CLAUDE_FORMATS = ("claude_message",)
_CLAUDE_SOURCES = ("claude:transcript",)
# * Tranches de sortie (tokens) pour la latence du modele : [min, max) ; None = sans borne haute.
OUTPUT_BUCKETS = ((0, 100), (100, 500), (500, 1000), (1000, 2000), (2000, 5000), (5000, None))
_CACHE_BASE = "timing.base"
BASIS_FR = {"latency": "duree de la requete ecrite par le client", "inferred": "debut deduit de l'activite precedente",
            "turn": "tour sans releve par reponse (deduit)", "unplaced": "aucun debut connu"}
PRIORITY_FR = "echec > attente > outil > avant execution > modele > inactif"


def _settings(cfg: dict[str, Any] | None) -> dict[str, int]:
    user = ((cfg or {}).get("report") or {}).get("timing")
    user = user if isinstance(user, dict) else {}
    out = {}
    for k, v in DEFAULTS.items():
        try:
            out[k] = max(0, int(user.get(k, v)))
        except (TypeError, ValueError):
            out[k] = v
    return out


def _agent(agent_id: Any) -> str:
    return str(agent_id) if agent_id else "main"


def _ms(ns: int | float | None) -> int | None:
    return None if ns is None else round(ns / NS_PER_MS)


# ---------------------------------------------------------------------------------------------- appels
def wait_kind(c: Call) -> str | None:
    """Nature d'attente d'un appel : `subagent` (lance un sous-agent), `tool` (outil d'attente, de pause, de sondage),
    `sleep` (pause shell), sinon None."""
    if c.category == S.CAT_AGENT:
        return "subagent"
    if G._WAIT_NAME.search(c.mcp_tool or c.tool_name or ""):
        return "tool"
    if c.category == S.CAT_SHELL:
        heads = c.params.get("shell_heads")
        if isinstance(heads, list) and heads and all(str(h).strip().lower() in _SLEEP_HEADS for h in heads):
            return "sleep"
    return None


_WAIT_CAT = {"subagent": WAIT_AGENT, "tool": WAIT_TOOL, "sleep": WAIT_SLEEP}


def category_of(status: str, kind: str | None) -> int:
    """Categorie du balayage : echec, attente (nature donnee par `wait_kind`) ou outil."""
    return FAILED if status in FAILED_STATUSES else _WAIT_CAT.get(kind, TOOL)


def call_span(c: Call) -> tuple[int, int, int] | None:
    """(debut, fin, avant execution) en ns, ou None si l'appel ne se place pas dans le temps. Avant execution : debut ->
    fin moins la duree ecrite par le client, quand les deux existent ; une duree seule reconstruit la borne manquante."""
    s, e = c.start_ns or None, c.end_ns or None
    d = c.duration_ms if isinstance(c.duration_ms, int) and not isinstance(c.duration_ms, bool) and c.duration_ms >= 0 else None
    if s and e:
        if e < s:
            return None
        pre = max(0, (e - s) - d * NS_PER_MS) if d is not None and c.duration_source in _CLIENT_DURATIONS else 0
        return s, e, pre
    if e and d is not None:
        return e - d * NS_PER_MS, e, 0
    if s and d is not None and c.status != STATUS_OPEN:
        return s, s + d * NS_PER_MS, 0
    return None


# ---------------------------------------------------------------------------------------------- requetes du modele
def _response_records(view: SessionView) -> dict[str, list[dict[str, Any]]]:
    """Releves par reponse de chaque agent, dedoublonnes (fil, identifiant de reponse ou rang)."""
    per: dict[str, dict[Any, dict[str, Any]]] = defaultdict(dict)
    for m in view.markers:
        u = m.meta.get("usage") if m.phase == S.PHASE_USAGE else None
        if not isinstance(u, dict) or u.get("scope") != "response" or not m.timed or not m.ns:
            continue
        agent = _agent(m.agent_id or u.get("agent_id"))
        rid = u.get("response_id") if isinstance(u.get("response_id"), str) and u["response_id"] else None
        idx = as_int(u.get("index"))
        parts = usage_parts(u) or {}
        claude = u.get("format") in _CLAUDE_FORMATS or u.get("source") in _CLAUDE_SOURCES
        lat = as_int(u.get("latency_ms"))
        ident = rid if rid else (idx if idx is not None else m.ns)
        per[agent][(str(u.get("thread_id")), str(ident))] = {
            "agent": agent, "response_id": rid, "index": idx, "ns": m.ns, "model": m.model,
            "latency_ms": lat if lat is not None and lat >= 0 else None, "anchor": "first_line" if claude else "end",
            "input": parts.get("prompt"), "uncached_input": parts.get("uncached_input"),
            "cached_input": parts.get("cached_input"), "output": parts.get("output")}
    return {a: sorted(d.values(), key=lambda r: (r["ns"], r["index"] if r["index"] is not None else -1)) for a, d in per.items()}


def _prior_points(view: SessionView) -> dict[str, list[int]]:
    """Instants qui precedent une reponse, par couloir : debut de tour ou de fil, message entrant, fin de compaction."""
    out: dict[str, list[int]] = defaultdict(list)
    for m in view.markers:
        if not m.timed or not m.ns:
            continue
        if m.phase in _PRIOR_PHASES or (m.phase == S.PHASE_MESSAGE and m.meta.get("role") in _INCOMING_ROLES):
            out[_agent(m.agent_id)].append(m.ns)
    for pts in out.values():
        pts.sort()
    return out


def _place_requests(view: SessionView, records: dict[str, list[dict[str, Any]]], calls: list[Call]) -> None:
    """Debut et fin de chaque requete (voir l'en-tete du module), ranges dans le releve : start_ns, end_ns, basis."""
    emitted: dict[tuple[str, str], int] = {}
    consumed: dict[tuple[str, str], int] = {}
    for c in calls:
        u = c.usage if isinstance(c.usage, dict) else {}
        rid = u.get("emitter_request_id")
        if isinstance(rid, str) and rid and c.start_ns:
            key = (c.agent_key, rid)
            emitted[key] = max(emitted.get(key, c.start_ns), c.start_ns)
        rid = u.get("consumer_request_id")
        if isinstance(rid, str) and rid and c.end_ns:
            key = (c.agent_key, rid)
            consumed[key] = max(consumed.get(key, c.end_ns), c.end_ns)
    priors = _prior_points(view)
    for agent, recs in records.items():
        pts = priors.get(agent, [])
        for r in recs:
            key = (agent, r["response_id"]) if r["response_id"] else None
            r["end_proxy"] = max(r["ns"], emitted.get(key, 0)) if r["anchor"] == "first_line" and key else r["ns"]
            r["consumed_end"] = consumed.get(key) if key else None
        recs.sort(key=lambda r: (r["end_proxy"], r["index"] if r["index"] is not None else -1))
        prev_end = None
        for r in recs:
            endp = r["end_proxy"]
            i = bisect.bisect_right(pts, endp) - 1
            cands = [x for x in (prev_end, r["consumed_end"], pts[i] if i >= 0 else None) if x is not None and x <= endp]
            prior = max(cands) if cands else None
            lat = r["latency_ms"]
            if lat is not None:
                start = endp - lat * NS_PER_MS
                if prior is not None and start < prior:
                    start = prior
                end, basis = start + lat * NS_PER_MS, "latency"
            elif prior is not None:
                start, end, basis = prior, endp, "inferred"
            else:
                start, end, basis = endp, endp, "unplaced"
            r["start_ns"], r["end_ns"], r["basis"] = start, end, basis
            prev_end = end if prev_end is None else max(prev_end, end)


def _turn_marks(view: SessionView) -> dict[str, list[tuple[int, int]]]:
    """Debuts (0) et fins (1) de tour de chaque couloir, en une passe : debut de tour -> fin de tour du meme agent ; pour
    un sous-agent, aussi SubagentStart -> SubagentStop (l'arret Codex est ecrit dans le fil parent, l'agent concerne
    dans les metadonnees)."""
    marks: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for m in view.markers:
        if not m.timed or not m.ns:
            continue
        if m.phase in (S.PHASE_TURN_START, S.PHASE_TURN_END):
            marks[_agent(m.agent_id)].append((m.ns, 0 if m.phase == S.PHASE_TURN_START else 1))
        elif m.phase in (S.PHASE_SUBAGENT_START, S.PHASE_SUBAGENT_STOP):
            aid = (m.meta.get("agent_id") or m.agent_id) if m.phase == S.PHASE_SUBAGENT_STOP else m.agent_id
            if aid:
                marks[str(aid)].append((m.ns, 0 if m.phase == S.PHASE_SUBAGENT_START else 1))
    return marks


def _turn_intervals(marks: list[tuple[int, int]], last_ns: int | None) -> list[tuple[int, int]]:
    """Tours d'un couloir : debut -> premiere fin qui suit ; un tour sans fin va jusqu'a la derniere activite."""
    out, open_at = [], None
    for ns, kind in sorted(marks):
        if kind == 0 and open_at is None:
            open_at = ns
        elif kind == 1 and open_at is not None:
            out.append((open_at, ns))
            open_at = None
    if open_at is not None and last_ns is not None and last_ns > open_at:
        out.append((open_at, last_ns))
    return out


# ---------------------------------------------------------------------------------------------- balayage
def sweep(items: list[tuple[int, int, int, int]], lo: int, hi: int,
          min_gap: int | None = None) -> tuple[list[int], list[tuple[int, int, int, int]]]:
    """Temps par categorie (ns, indices FAILED..IDLE) sur [lo, hi] : chaque instant compte une fois, dans la premiere
    categorie active ; et les trous (aucune categorie active) d'au moins `min_gap` ns : (debut, fin, reference de ce
    qui finit juste avant, reference de ce qui commence juste apres)."""
    ev: list[tuple[int, int, int, int]] = []
    for s, e, cat, ref in items:
        s, e = max(s, lo), min(e, hi)
        if e > s:
            ev.append((s, 1, cat, ref))
            ev.append((e, -1, cat, ref))
    ev.sort()      # * a instant egal, les fins (-1) avant les debuts (+1)
    active = [0] * _ACTIVE
    out = [0] * (IDLE + 1)
    gaps: list[tuple[int, int, int, int]] = []
    at, last_ref, mask = lo, -1, 0
    for t, d, cat, ref in ev:
        if t > at:
            # * Categorie active la plus prioritaire : bit le plus faible du masque des categories ouvertes.
            top = (mask & -mask).bit_length() - 1 if mask else IDLE
            out[top] += t - at
            if top == IDLE and min_gap is not None and t - at >= min_gap:
                gaps.append((at, t, last_ref, ref))
            at = t
        active[cat] += d
        if active[cat]:
            mask |= 1 << cat
        else:
            mask &= ~(1 << cat)
        if d < 0:
            last_ref = ref
    if hi > at:
        out[IDLE] += hi - at
    return out, gaps


def max_overlap(spans: list[tuple[int, int]]) -> tuple[int, int | None]:
    """Nombre maximal d'intervalles ouverts en meme temps et premier instant ou il est atteint."""
    ev = sorted([(s, 1) for s, e in spans if e > s] + [(e, -1) for s, e in spans if e > s])
    best, at, cur = 0, None, 0
    for t, d in ev:
        cur += d
        if cur > best:
            best, at = cur, t
    return best, at


_merge = merge_intervals


def _budget_ms(parts: list[int], span_ns: int) -> dict[str, int]:
    """Parts en ms dont la somme vaut exactement l'etendue arrondie (plus forts restes)."""
    by_key: dict[str, int] = defaultdict(int)
    for cat, ns in enumerate(parts):
        by_key[_BUDGET_OF[cat]] += ns
    total = round(span_ns / NS_PER_MS)
    floors = {k: by_key[k] // NS_PER_MS for k in BUDGET_KEYS}
    rest = total - sum(floors.values())
    for k in sorted(BUDGET_KEYS, key=lambda k: -(by_key[k] % NS_PER_MS))[:max(0, rest)]:
        floors[k] += 1
    return {k: floors[k] for k in BUDGET_KEYS}


# ---------------------------------------------------------------------------------------------- base partagee
def _clipper(view: SessionView) -> Any:
    """Coupe un intervalle aux bornes de la tranche de la vue (`view.window`) ; None s'il tombe entierement dehors."""
    w_lo, w_hi = view.window or (None, None)

    def clip(s: int, e: int) -> tuple[int, int] | None:
        if w_lo is not None:
            if e < w_lo:
                return None
            s = max(s, w_lo)
        if w_hi is not None:
            if s > w_hi:
                return None
            e = min(e, w_hi)
        return s, e
    return clip


def _base(view: SessionView) -> dict[str, Any]:
    """Intervalles de chaque couloir (appels, requetes), bornes et references, calcules une fois par vue. Vue
    restreinte a une tranche : chaque intervalle et chaque borne est coupe a la tranche, pour que le budget somme la
    duree de la tranche et non celle des appels qui en debordent."""
    cached = view.cache.get(_CACHE_BASE)
    if cached is not None:
        return cached
    unreliable = set(view.timing_unreliable_agents)
    records = _response_records(view)
    _place_requests(view, records, view.calls)
    clip = _clipper(view)
    if view.window:
        for recs in records.values():
            for r in recs:
                r["start_ns"], r["end_ns"] = clip(r["start_ns"], r["end_ns"]) or (r["ns"], r["ns"])
    refs: list[tuple[str, str]] = []
    items: dict[str, list[tuple[int, int, int, int]]] = defaultdict(list)
    calls_by_lane: dict[str, list[Call]] = defaultdict(list)
    spans: dict[str, tuple[int, int, int]] = {}
    cats: dict[str, int] = {}
    waits: dict[str, str | None] = {}
    bounds: dict[str, list[int]] = {}

    def bound(agent: str, lo: int, hi: int) -> None:
        b = bounds.get(agent)
        if b is None:
            bounds[agent] = [lo, hi]
        else:
            if lo < b[0]:
                b[0] = lo
            if hi > b[1]:
                b[1] = hi

    for c in view.calls:
        calls_by_lane[c.agent_key].append(c)
        waits[c.key] = wk = wait_kind(c)
        cats[c.key] = cat = category_of(c.status, wk)
        sp = call_span(c)
        if sp is None:
            continue
        if view.window:
            cut = clip(sp[0], sp[1])
            if cut is None:
                continue
            pre_end = clip(sp[0], sp[0] + sp[2])
            sp = (cut[0], cut[1], (pre_end[1] - pre_end[0]) if pre_end else 0)
        spans[c.key] = sp
        s, e, pre = sp
        refs.append((c.agent_key, f"{c.tool_name or '?'} #{c.seq}"))
        ref = len(refs) - 1
        if pre:
            items[c.agent_key].append((s, s + pre, PRE_EXEC, ref))
        items[c.agent_key].append((s + pre, e, cat, ref))
        bound(c.agent_key, s, e)
    for agent, recs in records.items():
        for r in recs:
            bound(agent, r["ns"], r["ns"])
            if r["end_ns"] > r["start_ns"]:
                refs.append((agent, "reponse du modele"))
                items[agent].append((r["start_ns"], r["end_ns"], MODEL, len(refs) - 1))
                bound(agent, r["start_ns"], r["end_ns"])
    for m in view.markers:
        # * Reglages de fil appliques apres coup (`S.dates_activity`) : ni debut ni fin d'un couloir.
        if m.timed and m.ns and m.phase != S.PHASE_USAGE and S.dates_activity(m.phase, m.meta) and clip(m.ns, m.ns):
            bound(_agent(m.agent_id), m.ns, m.ns)
    turns: dict[str, list[tuple[int, int]]] = {}
    marks = _turn_marks(view)
    for agent, b in bounds.items():
        turns[agent] = _turn_intervals(marks.get(agent, []), b[1])
        if agent not in records:
            # * Hooks seuls : le temps d'un tour hors appel est celui du modele, deduit.
            for s, e in turns[agent]:
                refs.append((agent, "tour (modele, deduit)"))
                items[agent].append((s, e, MODEL, len(refs) - 1))
    out = {"records": records, "items": dict(items), "bounds": bounds, "refs": refs, "spans": spans, "cats": cats,
           "waits": waits, "calls_by_lane": dict(calls_by_lane), "turns": turns, "unreliable": unreliable}
    view.cache[_CACHE_BASE] = out
    return out


# ---------------------------------------------------------------------------------------------- session_timing
def session_timing(view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Budget de temps de la session et de chaque agent (contrat A1). Calcule une fois par vue et par reglage."""
    st = _settings(cfg)
    key = "timing.session:" + ":".join(str(st[k]) for k in sorted(st))
    cached = view.cache.get(key)
    if cached is None:
        cached = view.cache[key] = _timing(view, st)
    return cached


def _timing(view: SessionView, st: dict[str, int]) -> dict[str, Any]:
    base = _base(view)
    infos = {a.agent_id: a for a in view.agent_infos}
    labels = agent_labels(view.agents, [{"agent_id": a.agent_id, "nickname": a.nickname} for a in view.agent_infos])
    known = _known_models(view)
    min_gap = st["idle_gap_s"] * 1_000_000_000
    lanes, all_items, busy, call_spans = [], [], [], []
    instants = 0
    for agent in sorted(base["bounds"], key=lambda a: (a != "main", base["bounds"][a][0], a)):
        lo, hi = base["bounds"][agent]
        if agent != "main" and hi - lo < NS_PER_S and agent not in base["records"] and not base["calls_by_lane"].get(agent):
            instants += 1      # * agent vu un instant (debut, messages), sans appel ni requete : pas un couloir
            continue
        lane, lane_items = _lane(view, base, agent, infos.get(agent), labels, known, min_gap)
        lanes.append(lane)
        if lane["timing_reliable"]:
            all_items += lane_items
            busy += [(agent, s, e) for s, e in _merge([(s, e) for s, e, _, _ in lane_items])]
            call_spans += [base["spans"][c.key][:2] for c in base["calls_by_lane"].get(agent, []) if c.key in base["spans"]]
    reliable = [lane for lane in lanes if lane["timing_reliable"]]
    if not reliable:
        return _empty(view, lanes) | {"instant_agents": instants}
    lo, hi = min(lane["first_ns"] for lane in reliable), max(lane["last_ns"] for lane in reliable)
    parts, gaps = sweep(all_items, lo, hi, min_gap)
    calls_max, calls_at = max_overlap(call_spans)
    agents_max, agents_at = max_overlap([(s, e) for _, s, e in busy])
    return {
        "measured": True, "first_ns": lo, "last_ns": hi, "span_ms": _ms(hi - lo), "budget": _budget_ms(parts, hi - lo),
        "wait_detail_ms": {name: _ms(parts[cat]) for cat, name in WAIT_KINDS.items()},
        "agent_time_ms": sum(lane["busy_ms"] for lane in reliable),
        "lanes": lanes, "max_concurrency": calls_max,
        "concurrency": {"calls": calls_max, "calls_at_ns": calls_at, "agents": agents_max, "agents_at_ns": agents_at},
        "longest_calls": _longest(view, base, st["longest_calls"]),
        "top_tools": _top_tools(view, base, st["top_tools"]),
        "idle_gaps": _gaps(base, gaps, st["max_idle_gaps"]),
        "idle_gaps_total": {"count": len(gaps), "ms": _ms(sum(e - s for s, e, _, _ in gaps)), "threshold_s": st["idle_gap_s"]},
        "model": _model_summary(view, base),
        "model_latency_by_output_tokens": _latency_buckets(base),
        "unreliable_agents": sorted(base["unreliable"]), "instant_agents": instants,
        "method": _method(st),
    }


def _empty(view: SessionView, lanes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"measured": False, "first_ns": None, "last_ns": None, "span_ms": None,
            "budget": {k: None for k in BUDGET_KEYS}, "wait_detail_ms": None, "agent_time_ms": None, "lanes": lanes,
            "max_concurrency": None, "concurrency": None, "longest_calls": [], "top_tools": [], "idle_gaps": [],
            "idle_gaps_total": None, "model": None, "model_latency_by_output_tokens": [],
            "unreliable_agents": sorted(view.timing_unreliable_agents), "instant_agents": 0,
            "method": "aucune activite horodatee fiable dans la session"}


def _lane(view: SessionView, base: dict[str, Any], agent: str, info: Any, labels: dict[str, str],
          known: dict[str, tuple[str, str]], min_gap: int) -> tuple[dict[str, Any], list[tuple[int, int, int, int]]]:
    lo, hi = base["bounds"][agent]
    items = base["items"].get(agent, [])
    calls = base["calls_by_lane"].get(agent, [])
    recs = base["records"].get(agent, [])
    reliable = agent not in base["unreliable"]
    lane: dict[str, Any] = {
        "agent_id": agent, "label": labels.get(agent, agent), "parent_agent_id": info.parent_agent_id if info else None,
        "agent_type": info.agent_type if info else None, "model": (known.get(agent) or (None, None))[0],
        "first_ns": lo, "last_ns": hi, "span_ms": _ms(hi - lo), "calls": len(calls),
        "timed_calls": sum(1 for c in calls if c.key in base["spans"]),
        "open_calls": sum(1 for c in calls if c.status == STATUS_OPEN), "requests": len(recs),
        "model_basis": _lane_basis(recs, agent in base["records"], bool(base["turns"].get(agent))),
        "timing_reliable": reliable}
    if not reliable:
        return lane | {"busy_ms": None, "budget": None, "wait_detail_ms": None, "max_concurrency": None,
                       "idle_gaps": None}, []
    parts, gaps = sweep(items, lo, hi, min_gap)
    budget = _budget_ms(parts, hi - lo)
    lane |= {"busy_ms": lane["span_ms"] - budget["idle_ms"], "budget": budget,
             "wait_detail_ms": {name: _ms(parts[cat]) for cat, name in WAIT_KINDS.items()},
             "max_concurrency": max_overlap([base["spans"][c.key][:2] for c in calls if c.key in base["spans"]])[0],
             "idle_gaps": len(gaps)}
    return lane, items


def _lane_basis(recs: list[dict[str, Any]], has_records: bool, has_turns: bool) -> str:
    if has_records:
        counts: dict[str, int] = defaultdict(int)
        for r in recs:
            counts[r["basis"]] += 1
        return "requetes : " + ", ".join(f"{BASIS_FR[b]} {n}" for b, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    if has_turns:
        return "aucun releve par reponse : temps des tours hors appel attribue au modele (deduit)"
    return "aucun releve par reponse ni tour : temps du modele inconnu (compte inactif)"


def _longest(view: SessionView, base: dict[str, Any], top: int) -> list[dict[str, Any]]:
    spans = base["spans"]
    timed = [c for c in view.calls if c.key in spans and c.agent_key not in base["unreliable"]]
    out = []
    for c in heapq.nlargest(top, timed, key=lambda c: spans[c.key][1] - spans[c.key][0]):
        s, e, pre = spans[c.key]
        out.append({"key": c.key, "seq": c.seq, "agent_id": c.agent_key, "tool": c.tool_name, "family": family_key(c),
                    "label": c.label, "status": c.status, "bucket": BUCKET_OF_CAT[base["cats"][c.key]],
                    "wait_kind": base["waits"][c.key],
                    "start_ns": s, "end_ns": e, "wall_ms": _ms(e - s), "pre_exec_ms": _ms(pre),
                    "duration_ms": c.duration_ms, "duration_source": c.duration_source})
    return out


def _top_tools(view: SessionView, base: dict[str, Any], top: int) -> list[dict[str, Any]]:
    """Familles d'outils par duree murale cumulee (les appels paralleles se recouvrent : somme, pas temps exclusif)."""
    spans = base["spans"]
    rows: dict[str, dict[str, Any]] = {}
    for c in view.calls:
        sp = spans.get(c.key)
        if sp is None or c.agent_key in base["unreliable"]:
            continue
        fam = family_key(c)
        r = rows.get(fam)
        if r is None:
            r = rows[fam] = {"family": fam, "calls": 0, "sum_ns": 0, "max_ns": 0, "failed": 0, "wait": False}
        d = sp[1] - sp[0]
        r["calls"] += 1
        r["sum_ns"] += d
        r["max_ns"] = max(r["max_ns"], d)
        r["failed"] += c.status in FAILED_STATUSES
        r["wait"] = r["wait"] or base["waits"][c.key] is not None
    ranked = sorted(rows.values(), key=lambda r: (-r["sum_ns"], r["family"]))[:top]
    return [{"family": r["family"], "calls": r["calls"], "sum_ms": _ms(r["sum_ns"]), "max_ms": _ms(r["max_ns"]),
             "failed_calls": r["failed"], "wait": r["wait"]} for r in ranked]


def _gaps(base: dict[str, Any], gaps: list[tuple[int, int, int, int]], top: int) -> list[dict[str, Any]]:
    refs = base["refs"]
    main_turns = base["turns"].get("main") or []
    starts = [s for s, _ in main_turns]
    out = []
    for s, e, before, after in sorted(gaps, key=lambda g: g[0] - g[1])[:top]:
        i = bisect.bisect_right(starts, s) - 1
        inside = i >= 0 and main_turns[i][1] >= e
        kind = "inside_turn" if inside else ("between_turns" if main_turns else "unknown")
        out.append({"start_ns": s, "end_ns": e, "ms": _ms(e - s), "kind": kind,
                    "before": {"agent_id": refs[before][0], "what": refs[before][1]} if before >= 0 else None,
                    "after": {"agent_id": refs[after][0], "what": refs[after][1]} if after >= 0 else None})
    return out


def _quantiles(values: list[float]) -> tuple[int | None, int | None]:
    if not values:
        return None, None
    v = sorted(values)
    return round(median(v)), round(v[min(len(v) - 1, int(0.9 * len(v)))])


def _model_summary(view: SessionView, base: dict[str, Any]) -> dict[str, Any]:
    recs = [r for a, L in base["records"].items() if a not in base["unreliable"] for r in L]
    counts: dict[str, int] = defaultdict(int)
    for r in recs:
        counts[r["basis"]] += 1
    placed = [(r["end_ns"] - r["start_ns"]) / NS_PER_MS for r in recs if r["basis"] in ("latency", "inferred")]
    med, p90 = _quantiles(placed)
    ttft = [float(m.meta["time_to_first_token_ms"]) for m in view.markers
            if m.phase == S.PHASE_TURN_END and isinstance(m.meta.get("time_to_first_token_ms"), (int, float))
            and not isinstance(m.meta.get("time_to_first_token_ms"), bool) and m.meta["time_to_first_token_ms"] >= 0]
    t_med, t_p90 = _quantiles(ttft)
    turn_lanes = sum(1 for a, t in base["turns"].items() if t and a not in base["records"] and a not in base["unreliable"])
    return {"responses": len(recs), "by_basis": dict(counts), "median_ms": med, "p90_ms": p90,
            "ttft": {"samples": len(ttft), "median_ms": t_med, "p90_ms": t_p90,
                     "basis": "time_to_first_token_ms ecrit par Codex a la fin de chaque tour (premiere reponse du tour)"}
            if ttft else None,
            "turn_inferred_lanes": turn_lanes}


def _latency_buckets(base: dict[str, Any]) -> list[dict[str, Any]]:
    by: dict[int, dict[str, Any]] = {}
    for agent, recs in base["records"].items():
        if agent in base["unreliable"]:
            continue
        for r in recs:
            out_tok = r["output"]
            if out_tok is None or out_tok < 0 or r["basis"] not in ("latency", "inferred"):
                continue      # * sortie illisible ou negative (releve abime) : hors tranches
            i = next(k for k, (lo, hi) in enumerate(OUTPUT_BUCKETS) if out_tok >= lo and (hi is None or out_tok < hi))
            b = by.setdefault(i, {"ms": [], "latency": 0, "inferred": 0})
            b["ms"].append((r["end_ns"] - r["start_ns"]) / NS_PER_MS)
            b[r["basis"]] += 1
    rows = []
    for i in sorted(by):
        lo, hi = OUTPUT_BUCKETS[i]
        med, p90 = _quantiles(by[i]["ms"])
        rows.append({"bucket": f"{lo}+" if hi is None else f"{lo}-{hi - 1}", "min_tokens": lo, "max_tokens": hi,
                     "responses": len(by[i]["ms"]), "median_ms": med, "p90_ms": p90,
                     "basis": {"latency": by[i]["latency"], "inferred": by[i]["inferred"]}})
    return rows


def _method(st: dict[str, int]) -> str:
    return ("balayage par couloir : chaque instant entre la premiere et la derniere activite d'un agent compte une fois, "
            f"priorite {PRIORITY_FR} ; budget de la session : meme balayage sur tous les agents (temps mural) ; "
            "attente = outils d'attente / pause / sondage (nom), pause shell, appel qui lance un sous-agent ; "
            "avant execution = debut -> fin moins la duree ecrite par le client ; modele : Codex, releve ecrit en fin de "
            "reponse, debut = derniere activite qui precede (resultat consomme, reponse precedente, debut de tour, message) ; "
            "Claude, debut = derniere ligne connue de la requete - latence ecrite par le client, sinon derniere activite "
            "qui precede ; sans releve par reponse, tours hors appel (deduit) ; "
            f"pauses listees : aucun agent actif pendant au moins {st['idle_gap_s']} s")


# ---------------------------------------------------------------------------------------------- lane_intervals
def lane_intervals(view: SessionView, since_ns: int | None = None, until_ns: int | None = None,
                   limit: int | None = None) -> list[dict[str, Any]]:
    """Intervalles du Gantt (contrat A1) : un par appel, un par requete du modele, tries par debut. Bornes en ns entiers
    (precision des horodatages sources : la milliseconde). Un intervalle est garde s'il chevauche [since_ns, until_ns] ;
    `limit` garde les premiers dans l'ordre. Un appel encore ouvert a `end_ns` None."""
    base = _base(view)
    items = view.cache.get("timing.lanes")
    if items is None:
        items = view.cache["timing.lanes"] = _call_items(view, base) + _request_items(base)
        items.sort(key=lambda i: (i["start_ns"], 0 if i["kind"] == "request" else 1, i.get("seq") or 0))
    out = []
    for i in items:
        end = i["end_ns"]
        if since_ns is not None and end is not None and end < since_ns:
            continue
        if until_ns is not None and i["start_ns"] > until_ns:
            break                   # * tries par debut : aucun intervalle suivant ne commence avant `until_ns`
        out.append(dict(i))
        if limit is not None and len(out) >= limit:
            break
    return out


def _call_items(view: SessionView, base: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for c in view.calls:
        sp = base["spans"].get(c.key)
        start = sp[0] if sp else (c.start_ns or c.end_ns)
        if not start:
            continue
        out.append({"kind": "call", "key": c.key, "seq": c.seq, "agent_id": c.agent_key, "start_ns": start,
                    "end_ns": sp[1] if sp else (c.end_ns or None), "category": c.category,
                    "bucket": BUCKET_OF_CAT[base["cats"][c.key]], "wait_kind": base["waits"][c.key],
                    "pre_exec_ms": _ms(sp[2]) if sp else None, "tool": c.tool_name, "mcp_server": c.mcp_server,
                    "mcp_tool": c.mcp_tool, "status": c.status, "model": c.model_observed or c.model,
                    "output_bytes": c.output_size_bytes, "tokens": tokens_of(c), "duration_ms": c.duration_ms,
                    "duration_source": c.duration_source, "timing_reliable": c.agent_key not in base["unreliable"]})
    return out


def _request_items(base: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"kind": "request", "agent_id": agent, "start_ns": r["start_ns"], "end_ns": r["end_ns"], "model": r["model"],
             "input": r["input"], "output": r["output"], "uncached_input": r["uncached_input"],
             "cached_input": r["cached_input"], "response_id": r["response_id"], "index": r["index"],
             "latency_ms": r["latency_ms"], "basis": r["basis"], "start_known": r["basis"] != "unplaced",
             "timing_reliable": agent not in base["unreliable"]}
            for agent, recs in base["records"].items() for r in recs]
