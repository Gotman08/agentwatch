"""Tranche de temps d'une session : ce qui s'est passe entre deux instants, pour un rapport ou une comparaison.

# * Un fil Codex vit plusieurs jours (le 15, repris le 19) : un rapport de session melange les jours. Une tranche
#   garde les appels et marqueurs dont l'instant tombe dans [debut, fin[, et recalcule les totaux de tokens a partir
#   des releves PAR REPONSE de la tranche (les releves de fil couvrent tout le fil, ils seraient faux ici).
# * Les heures sans fuseau sont des heures locales ; une date seule designe le debut du jour local.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, Marker, SessionView
from agentwatch.core.usage import as_count

_ROLLOUT = "codex:rollout"
# * Champs additionnes des releves par reponse (contrat C1) ; une valeur absente compte 0 dans la somme.
_SUM_KEYS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")


def parse_when(text: str) -> int:
    """'2026-09-19', '2026-09-19T11:45', '2026-09-19 11:45:10', '...Z' ou '...+02:00' -> nanosecondes UTC."""
    s = text.strip().replace(" ", "T", 1)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"instant illisible : {text!r} (attendu : AAAA-MM-JJ ou AAAA-MM-JJTHH:MM, heure locale par defaut)") from exc
    if dt.tzinfo is None:
        return int(time.mktime(dt.timetuple()) * 1_000_000_000) + dt.microsecond * 1000
    return int(dt.timestamp() * 1_000_000_000)


def day_bounds(day: str) -> tuple[int, int]:
    """[debut, fin[ d'un jour local."""
    try:
        d = datetime.fromisoformat(day.strip()[:10])
    except ValueError:
        raise ValueError(f"jour illisible : {day!r} (attendu : AAAA-MM-JJ, jour local)") from None
    return parse_when(d.strftime("%Y-%m-%d")), parse_when((d + timedelta(days=1)).strftime("%Y-%m-%d"))


def _inside(ns: int | None, since: int | None, until: int | None) -> bool:
    if not ns:
        return False
    return (since is None or ns >= since) and (until is None or ns < until)


def _overlaps(c: Call, since: int | None, until: int | None) -> bool:
    """L'appel occupe-t-il une partie de [since, until[ ? Debut avant la fin de la tranche ET fin apres son debut ; un
    appel instantane ou sans fin connue compte a son instant."""
    lo = c.start_ns or c.end_ns
    hi = c.end_ns or c.start_ns
    if not lo or not hi:
        return False
    return (until is None or lo < until) and (since is None or hi > since or lo >= since)


def _totals_key(u: dict[str, Any]) -> tuple[str, str, str]:
    return str(u.get("source")), str(u.get("thread_id")), str(u.get("agent_id"))


def _sliced_usage(view: SessionView, since: int | None, until: int | None) -> tuple[list[Marker], list[Marker], list[str]]:
    """(marqueurs gardes, totaux recalcules, notes). Les totaux de fil ou de session couvrent toute la periode : ils sont
    remplaces par la somme des releves PAR REPONSE de la tranche quand la source en fournit ; sinon exclus (ils ne se
    decoupent pas). Une tranche qui couvre toute la session garde tous les marqueurs tels quels."""
    whole = ((since is None or (view.first_ns is not None and since <= view.first_ns))
             and (until is None or (view.last_ns is not None and until > view.last_ns))
             # * reglages appliques apres coup : hors des bornes de la vue, mais un marqueur hors tranche reste dehors
             and all(_inside(m.ns, since, until) for m in view.markers
                     if m.timed and m.ns and not S.dates_activity(m.phase, m.meta)))
    if whole:
        return list(view.markers), [], []
    with_responses = {str(m.meta["usage"].get("source")) for m in view.markers
                      if m.phase == S.PHASE_USAGE and isinstance(m.meta.get("usage"), dict)
                      and m.meta["usage"].get("scope") == "response"}
    kept: list[Marker] = []
    sums: dict[tuple[str, str, str], dict[str, Any]] = {}
    dropped = 0
    for m in view.markers:
        u = m.meta.get("usage") if m.phase == S.PHASE_USAGE else None
        if isinstance(u, dict) and u.get("scope") not in ("response", "call"):
            if str(u.get("source")) not in with_responses:
                dropped += 1
            continue          # * total de tout le fil : remplace plus bas par la somme des reponses de la tranche
        # * Placement par l'heure de l'activite : un marqueur date seulement de son import ne se place pas.
        if not m.timed or not _inside(m.ns, since, until):
            continue
        kept.append(m)
        if isinstance(u, dict) and u.get("scope") == "response":
            t = sums.setdefault(_totals_key(u), {
                "scope": "thread" if u.get("source") == _ROLLOUT else "session", "source": u.get("source"),
                "thread_id": u.get("thread_id"), "agent_id": u.get("agent_id"),
                "requests": 0, **{k: 0 for k in _SUM_KEYS}, "sliced": True, "last_ns": m.ns})
            t["requests"] += 1
            for k in _SUM_KEYS:
                t[k] += as_count(u.get(k))
            t["last_ns"] = max(t["last_ns"], m.ns)
    totals: list[Marker] = []
    for t in _merge_session_sums(sums):
        t["total_tokens"] = t["input_tokens"] + t["output_tokens"]
        totals.append(Marker(phase=S.PHASE_USAGE, ns=t.pop("last_ns"), time=None, agent_id=t.get("agent_id"), meta={"usage": t}))
    notes = ([f"{dropped} total(aux) d'usage importe(s) sans releve par reponse : non decoupable(s), exclu(s) de la tranche"]
             if dropped else [])
    return kept, totals, notes


def _merge_session_sums(sums: dict[tuple[str, str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    """Rollout Codex : un total par fil (agent). Autres sources (transcript Claude) : un total de session par source,
    au sens du contrat C3 : le FIL PRINCIPAL seulement, chaque sous-agent sous `agents` (requetes et `totals`). Sommer
    les sous-agents dans le total de session donnait a une demi-session plus de tokens que la session entiere."""
    out: list[dict[str, Any]] = []
    by_source: dict[str, dict[str, Any]] = {}
    for t in sums.values():
        if t["scope"] == "thread":
            out.append(t)
            continue
        acc = by_source.get(str(t["source"]))
        if acc is None:
            acc = by_source[str(t["source"])] = dict(t, agent_id=None, requests=0, agents={}, **{k: 0 for k in _SUM_KEYS})
        acc["last_ns"] = max(acc["last_ns"], t["last_ns"])
        agent = t.get("agent_id")
        if agent and agent != "main":
            acc["agents"][str(agent)] = {"requests": t["requests"], "totals": {k: t[k] for k in _SUM_KEYS}, "sliced": True}
            continue
        for k in ("requests", *_SUM_KEYS):
            acc[k] += t[k]
    return out + list(by_source.values())


def slice_view(view: SessionView, since: int | None, until: int | None) -> SessionView:
    """Vue restreinte a [since, until[ : appels qui chevauchent la tranche, marqueurs dont l'activite y tombe, tokens
    de la tranche.

    # * Les objets Call sont partages avec la vue d'origine et ne sont jamais modifies (la console tire deux tranches
    #   d'une meme vue) : chaque appel garde son `seq` de session ; les detecteurs lisent les appels intercales par
    #   leur position dans la liste (detectors.base.CallIndex), jamais par `seq`.
    """
    from agentwatch.core.correlate import _build_agents
    calls = [c for c in view.calls if _overlaps(c, since, until)]
    kept, totals, notes = _sliced_usage(view, since, until)
    markers = sorted(kept + totals, key=lambda m: m.ns)
    stamps = [c.order_ns for c in calls if c.order_ns] + [m.ns for m in markers if m.ns and m.timed and m.time is not None
                                                          and S.dates_activity(m.phase, m.meta)]
    first, last = (min(stamps), max(stamps)) if stamps else (None, None)
    by_ns = {c.order_ns: (c.start_time or c.end_time) for c in calls}
    by_ns.update({m.ns: m.time for m in markers if m.time})
    first_time = by_ns.get(first) if first else None
    if first is not None and since is not None and first < since:
        first, first_time = since, S.now_iso(since / 1e9)     # * appel commence avant la tranche : la tranche commence a since
    note = ("tranche " + (S.now_iso(since / 1e9) if since else "debut") + " a " + (S.now_iso(until / 1e9) if until else "fin")
            + f" : {len(calls)} appel(s) sur {len(view.calls)}")
    main_turns = sum(1 for m in markers if m.phase == S.PHASE_TURN_START and not m.agent_id)
    prev_lo, prev_hi = view.window or (None, None)        # * tranche d'une tranche : intersection des deux
    window = (max((x for x in (since, prev_lo) if x is not None), default=None),
              min((x for x in (until, prev_hi) if x is not None), default=None))
    # * Evenements de la tranche : ceux de ses appels et de ses marqueurs (les totaux recalcules ne sont pas des
    #   evenements). Les autres compteurs de correlation restent ceux de la session.
    counts = {**view.counts, "events": sum(len(c.event_ids) for c in calls) + len(kept)}
    out = replace(view, calls=calls, markers=markers, cache={}, warnings=[*view.warnings, note, *notes], window=window,
                  counts=counts,
                  first_ns=first, last_ns=last, first_time=first_time,
                  last_time=by_ns.get(last) if last else None,
                  turns=main_turns or len({c.turn_id for c in calls if c.turn_id and not c.agent_id}),
                  epochs=1 + sum(1 for m in markers if m.phase == S.PHASE_COMPACT_END and not m.agent_id),
                  agents=sorted({c.agent_key for c in calls}))
    out.agent_infos = _build_agents(out)
    return out
