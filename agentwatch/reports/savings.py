"""Gains ESTIMES d'un signalement, d'un scenario de remplacement ou d'un ensemble de signalements (contrat A1) : tokens
(unite : entree non mise en cache + sortie ; le total avec l'entree lue en cache est donne a cote), temps et cout en
dollars, chacun en fourchette basse / haute, avec la methode. Fonction pure de la vue, serialisable en JSON ; ne leve
pas sur une donnee absente.

# * Deux mecanismes, jamais confondus :
#   - retrait (A relectures, B echecs repetes, G reprises, scenarios de reutilisation, de cadence, d'attente) : le
#     contenu des appels retires n'entre plus dans le contexte. Bas = ce qu'il y ajoutait (croissance mesuree de
#     l'entree, `context.attribute_added`) x (1 + requetes suivantes de la fenetre), la partie non mise en cache lue
#     requete par requete. Haut = l'appel entier : part de sortie de la requete emettrice + part d'entree de la requete
#     consommatrice + relectures ;
#   - fusion (C appels en serie, D etapes mecaniques, H pages une par une, scenario de regroupement) : le contenu reste
#     lu, seules les reponses intermediaires du modele disparaissent. Bas = 0 en entree non mise en cache ; haut = leur
#     sortie.
#   Dans les deux cas, une reponse du modele qui n'emettait QUE des appels retires ou fusionnes disparait : le contexte
#   qu'elle relisait (entree lue en cache) compte dans le total bas ; toute reponse emettrice concernee, dans le haut.
# * Deux cas a part (H, outils MCP) : sortie REDUITE (appel garde, la part retiree de sa sortie compte comme un retrait,
#   sans reponse evitee ni sortie emettrice) et appels LANCES ENSEMBLE (aucun token ; temps de 0 a l'etendue moins la
#   duree du plus long, la cause de l'enchainement restant inconnue).
# * Temps : duree murale des appels retires (bas : hors recouvrement avec les appels gardes du meme agent), plus les
#   allers-retours evites x latence mediane du modele dans la session, quand elle se mesure.
# * Cout : tarifs publics du module tokens (estimation datee), modele observe de chaque appel ou modele connu de l'agent.
# ! Jamais d'invention : une donnee absente laisse le champ a None et la methode dit pourquoi. Les estimations de
#   signalements qui se recouvrent ne s'additionnent pas : `estimate_union` compte chaque appel et chaque reponse une fois.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Iterable

from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, SessionView
from agentwatch.core.usage import BYTES_PER_TOKEN, as_int, usage_parts
from agentwatch.detectors import base as B
from agentwatch.reports.context import attribute_added
from agentwatch.reports.tokens import PRICING, UNIT, _known_models, cost_of

KIND = "estimate"
MIN_LATENCY_SAMPLES = 3
NUMERIC_FIELDS = ("uncached_low", "uncached_high", "cached_low", "cached_high", "total_low", "total_high",
                  "time_ms_low", "time_ms_high", "cost_usd_low", "cost_usd_high")
_CACHE_INDEX = "savings.index"
_CACHE_LATENCY = "savings.latency"
_SCENARIO_MODES = {"reuse": "remove", "cadence": "remove", "wait": "remove", "batch": "merge"}


@dataclass
class Plan:
    """Ce qu'un correctif retire (contenu plus acquis), fusionne (reponses intermediaires du modele evitees), reduit
    (`trimmed` : appel garde, sortie reduite de la fraction donnee) ou lance ensemble (`parallel_ms` : temps mural
    gagne, bas et haut, sans effet sur les tokens)."""
    removed: list[Call] = field(default_factory=list)
    merged: list[Call] = field(default_factory=list)
    trimmed: list[tuple[Call, float]] = field(default_factory=list)
    parallel_ms: tuple[float, float] | None = None
    scope: int = 0
    basis: str = ""
    reason: str | None = None


# ---------------------------------------------------------------------------------------------- index de la vue
def _agent_of(agent_id: Any) -> str:
    return str(agent_id) if agent_id else "main"


def _index(view: SessionView) -> dict[str, Any]:
    """Index calcules une fois par vue (lecture seule) : appels par cle, appels emis par reponse, releves par reponse,
    fractions non mises en cache cumulees par agent, intervalles des appels par agent, modeles connus des agents."""
    cached = view.cache.get(_CACHE_INDEX)
    if cached is not None:
        return cached
    emitted: dict[tuple[str, str], int] = defaultdict(int)
    for c in view.calls:
        e = B.emitter(c)
        if e:
            emitted[(c.agent_key, e)] += 1
    per_index: dict[str, dict[int, float]] = defaultdict(dict)
    responses: dict[tuple[str, str], dict[str, Any]] = {}
    for m in view.markers:
        u = m.meta.get("usage") if m.phase == S.PHASE_USAGE else None
        if not isinstance(u, dict) or u.get("scope") != "response":
            continue
        parts = usage_parts(u) or {}
        agent = _agent_of(m.agent_id)
        if isinstance(u.get("index"), int) and parts.get("prompt"):
            per_index[agent][u["index"]] = parts["uncached_input"] / parts["prompt"]
        if isinstance(u.get("response_id"), str) and u["response_id"]:
            responses[(agent, u["response_id"])] = {"cached": parts.get("cached_input"), "model": m.model}
    fractions = {}
    for agent, d in per_index.items():
        keys = sorted(d)
        prefix = [0.0]
        for k in keys:
            prefix.append(prefix[-1] + d[k])
        fractions[agent] = (keys, prefix)
    lanes: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    for c in view.calls:
        if _timed(c, view):
            lanes[c.agent_key].append((c.start_ns, c.end_ns, c.key))
    for lane in lanes.values():
        lane.sort()
    out = {"by_key": {c.key: c for c in view.calls}, "emitted": dict(emitted), "fractions": fractions,
           "responses": responses, "lanes": dict(lanes),
           "lane_starts": {a: [iv[0] for iv in lane] for a, lane in lanes.items()},
           "lane_max": {a: max((e - s for s, e, _ in lane), default=0) for a, lane in lanes.items()},
           "lane_reach": {a: _reach(lane) for a, lane in lanes.items()},
           "models": _known_models(view)}
    view.cache[_CACHE_INDEX] = out
    return out


def _reach(lane: list[tuple[int, int, str]]) -> tuple[list[int], list[str | None]]:
    """Fin maximale (et son appel) des appels du couloir avant chaque rang : reach[i] porte sur lane[:i]."""
    ends, keys = [_NO_END], [None]
    for _, e, key in lane:
        if e > ends[-1]:
            ends.append(e)
            keys.append(key)
        else:
            ends.append(ends[-1])
            keys.append(keys[-1])
    return ends, keys


def _timed(c: Call, view: SessionView) -> bool:
    return (c.start_ns is not None and c.end_ns is not None and c.end_ns >= c.start_ns and not c.ambiguous
            and c.agent_key not in view.timing_unreliable_agents)


def _model_of(idx: dict[str, Any], c: Call) -> str | None:
    """Modele observe sur l'appel, sinon le modele connu de son agent ; jamais celui d'un autre agent."""
    return c.model_observed or (idx["models"].get(c.agent_key) or (None, None))[0]


def _uncached_later(idx: dict[str, Any], c: Call, later: int) -> float:
    """Somme, sur les `later` requetes qui suivent la requete consommatrice dans la fenetre, de la part non mise en
    cache de leur entree (releve de chaque requete). Une requete sans releve compte comme lue en cache (borne basse)."""
    start = (c.usage or {}).get("consumer_index")
    keys, prefix = idx["fractions"].get(c.agent_key, ([], [0.0]))
    if not isinstance(start, int) or not keys or later <= 0:
        return 0.0
    lo, hi = bisect.bisect_right(keys, start), bisect.bisect_right(keys, start + later)
    return min(float(later), prefix[hi] - prefix[lo])


def _allocation(c: Call) -> tuple[int | None, int | None]:
    """Part par appel CALCULEE a l'import (contrats C1/C2) : (entree non mise en cache consommee, sortie emettrice)."""
    u = c.usage
    if not isinstance(u, dict) or u.get("source") not in B.MEASURED_SOURCES or u.get("scope") not in (None, "call"):
        return None, None
    return as_int(u.get("uncached_input_tokens")), as_int(u.get("output_tokens"))


_gap_ms = B.response_gap_ms


# ---------------------------------------------------------------------------------------------- latence du modele
def model_latency(view: SessionView) -> dict[str, Any] | None:
    """Latence mediane d'un aller-retour du modele dans la session, ou None si elle ne se mesure pas.

    # * Releves C1 portant `latency_ms` (duree de la requete ecrite par le client) d'abord ; sinon, pour chaque reponse
    #   qui consomme des resultats ET emet des appels : debut du premier appel emis - fin du dernier resultat consomme
    #   (meme agent, horodatages fiables). Au moins 3 echantillons, sinon None."""
    if _CACHE_LATENCY in view.cache:
        return view.cache[_CACHE_LATENCY]
    recorded = [v for m in view.markers if m.phase == S.PHASE_USAGE and isinstance(m.meta.get("usage"), dict)
                and m.meta["usage"].get("scope") == "response"
                for v in [as_int(m.meta["usage"].get("latency_ms"))] if v is not None and v > 0]
    result = None
    if len(recorded) >= MIN_LATENCY_SAMPLES:
        result = {"median_ms": round(median(recorded)), "samples": len(recorded),
                  "basis": "duree des requetes ecrite par le client (releves par requete)"}
    else:
        samples = _pair_latencies(view)
        if len(samples) >= MIN_LATENCY_SAMPLES:
            result = {"median_ms": round(median(samples)), "samples": len(samples),
                      "basis": ("fin du dernier resultat consomme par une reponse -> debut du premier appel qu'elle emet "
                                "(meme agent, horodatages fiables)")}
    view.cache[_CACHE_LATENCY] = result
    return result


def _pair_latencies(view: SessionView) -> list[float]:
    consumed: dict[tuple[str, str], int] = {}
    emitted: dict[tuple[str, str], int] = {}
    for c in view.calls:
        if not _timed(c, view):
            continue
        u = c.usage if isinstance(c.usage, dict) else {}
        rid = u.get("consumer_request_id")
        if isinstance(rid, str) and rid:
            key = (c.agent_key, rid)
            consumed[key] = max(consumed.get(key, c.end_ns), c.end_ns)
        e = B.emitter(c)
        if e:
            key = (c.agent_key, e)
            emitted[key] = min(emitted.get(key, c.start_ns), c.start_ns)
    return [(emitted[k] - consumed[k]) / 1e6 for k in consumed.keys() & emitted.keys() if emitted[k] > consumed[k]]


# ---------------------------------------------------------------------------------------------- plans par regle
def _after_first_response(calls: list[Call], gap_ms: int) -> list[Call]:
    """Appels emis APRES la premiere reponse du groupe : ceux dont la reponse disparait si tout part d'un coup.
    Requete emettrice connue : exacte ; sinon ecart entre deux appels sous le seuil (heuristique des detecteurs)."""
    calls = sorted(calls, key=lambda c: (c.order_ns, c.seq))
    if not calls:
        return []
    first = B.emitter(calls[0])
    if first and all(B.emitter(c) for c in calls):
        return [c for c in calls if B.emitter(c) != first]
    out: list[Call] = []
    in_first = True
    for prev, cur in zip(calls, calls[1:]):
        in_first = in_first and B.same_response(prev, cur, gap_ms)[0]
        if not in_first:
            out.append(cur)
    return out


def _plan_reads(f: B.Finding, members: list[Call], view: SessionView, cfg: dict[str, Any]) -> Plan:
    if f.kind == "repeated_read_batch":
        second = f.evidence.get("second_request")
        return Plan(removed=[c for c in members if second and B.emitter(c) == second],
                    basis="second lot de lectures (la reponse qui l'a refait)")
    return Plan(removed=members[1:], basis="repetitions apres la premiere acquisition")


def _plan_failures(f: B.Finding, members: list[Call], view: SessionView, cfg: dict[str, Any]) -> Plan:
    later = f.evidence.get("later_success_seq")
    failures = [c for c in members if c.seq != later]
    return Plan(removed=failures[1:], basis="echecs repetes apres le premier (le premier revele la cause)")


def _plan_series(f: B.Finding, members: list[Call], view: SessionView, cfg: dict[str, Any]) -> Plan:
    return Plan(merged=_after_first_response(members, _gap_ms(cfg)),
                basis="appels en serie emis d'un coup : reponses du modele apres la premiere")


def _plan_recipe(f: B.Finding, members: list[Call], view: SessionView, cfg: dict[str, Any]) -> Plan:
    ev = f.evidence or {}
    if not ev.get("saving_demonstrated") or not ev.get("avoidable_round_trips"):
        return Plan(reason="economie non demontree : une etape exige un jugement (le modele lit le resultat precedent)")
    by_seq = {c.seq: c for c in members}
    merged: list[Call] = []
    for seqs in ev.get("occurrence_seqs") or []:
        merged += _after_first_response([by_seq[s] for s in seqs if s in by_seq], _gap_ms(cfg))
    return Plan(merged=merged, basis="etapes mecaniques faites d'un bloc : reponses apres la premiere de chaque occurrence")


def _plan_tool_gap(f: B.Finding, members: list[Call], view: SessionView, cfg: dict[str, Any]) -> Plan:
    return Plan(reason=("remplacement par un outil structure : contenu et allers-retours restent ; gain non chiffrable "
                        "sans le contrat de l'outil"))


# * Remede de chaque sorte de constat G : cadence minimale simulee (cadence serree, reessais), sinon attente bloquante
#   (sondage lent, attente relancee, sondage alors qu'un outil d'attente existe).
_CADENCE_KINDS = frozenset({"polling_cadence", "retry_cadence"})
POLLING_REMEDY_BASIS = ("reprises qu'un remede retire vraiment (detecteur G) : sans apport (ni modification, consigne, "
                        "compaction ni etat change), hors premier appel de chaque episode et hors retours de l'attente "
                        "bloquante (changement de phase, delai maximal, fin d'episode) ou appels gardes par la cadence")


def _blocking_wait_kept(calls: list[Call], phases: list[str], useful: set[int], episodes: list[tuple[int, int]],
                        max_wait_s: float) -> set[int]:
    """Rangs des appels qu'une attente bloquante garde : premier appel de chaque episode, appel qui voit un changement
    de phase, reprise utile (l'agent relance apres une modification ou une consigne), retour au delai maximal (premier
    appel au-dela du delai depuis le dernier garde) et dernier appel de l'episode (l'attente rend la main a la fin)."""
    cap = max(1, int(max_wait_s * 1e9))
    kept: set[int] = set()
    for a, b in episodes:
        kept.add(a)
        t = calls[a].order_ns
        for k in range(a + 1, b + 1):
            change = phases[k] != phases[k - 1] and "unknown" not in (phases[k], phases[k - 1])
            if change or k == b or k in useful or calls[k].order_ns - t >= cap:
                kept.add(k)
                t = calls[k].order_ns
    return kept


def polling_removed(group: dict[str, Any], calls: list[Call], cfg: dict[str, Any] | None,
                    remedy: str | None = None) -> list[Call]:
    """Reprises d'un groupe du detecteur G (`analyse`) que le remede retire vraiment ; `calls` : les appels du groupe,
    dans l'ordre de `call_keys`. `remedy` : "wait" (attente bloquante) ou "cadence" ; None = celui de la sorte du groupe.

    # * Seules les reprises qui ont coute un aller-retour du modele et n'ont rien apporte sont candidates : une reprise
    #   apres une modification, une consigne ou une compaction, ou qui voit l'etat changer, est gardee par tout remede.
    # * Sondage : le remede de la sorte decide du reste, compte par episode (un episode des heures plus tard est un
    #   nouveau sondage, son premier appel reste du). Cadence : appels que la cadence simulee retire. Attente bloquante :
    #   appels hors retours de l'attente (`_blocking_wait_kept`), au plus les allers-retours qu'elle evite.
    # ! Retirer toutes les reprises du groupe donnait un gain plus grand que le remede propose par le signalement lui-meme
    #   (01a08b74 : 11 appels retires, contre 4 gardes sur 12 par l'attente bloquante).
    """
    from agentwatch.detectors import repeated_calls as G
    reps = group.get("repeats") or []
    if len(calls) != len(reps) + 1:
        return []
    useful = {k for k in range(1, len(calls)) if reps[k - 1].get("value") == "useful"}
    candidates = [k for k in range(1, len(calls)) if reps[k - 1].get("round_trip") and k not in useful]
    kind = group.get("kind")
    if remedy is None and kind not in G.POLLING_KINDS:
        return [calls[k] for k in candidates]          # * reprise sans apport : reutiliser le resultat obtenu
    cadence = group.get("cadence") or {}
    rec = cadence.get("recommended")
    if (remedy == "cadence" or (remedy is None and kind in _CADENCE_KINDS)) and rec:
        gone = set(rec.get("removed_indices") or ())
        return [calls[k] for k in candidates if k in gone]
    bw = cadence.get("blocking_wait")
    if not bw:
        return []
    d = ((cfg or {}).get("detectors") or {}).get("repeated_calls") or {}
    episodes = G._episodes(calls, float(d.get("episode_gap_s", 1200)))
    phases = [G.phase_of(calls[0])] + [str(r.get("phase") or "unknown") for r in reps]
    kept = _blocking_wait_kept(calls, phases, useful, episodes, float(bw.get("max_wait_s") or G.max_cooldown_s(d)))
    out = [k for k in candidates if k not in kept]
    return [calls[k] for k in out[:max(0, int(bw.get("avoided_round_trips") or 0))]]


def _plan_polling(f: B.Finding, members: list[Call], view: SessionView, cfg: dict[str, Any]) -> Plan:
    from agentwatch.detectors.repeated_calls import analyse
    selected = set(f.calls)
    by_key = _index(view)["by_key"]
    removed: list[Call] = []
    for g in analyse(view, cfg)["groups"]:
        if not g["call_keys"] or g["call_keys"][0] not in selected:
            continue
        calls = [by_key.get(k) for k in g["call_keys"]]
        if all(c is not None for c in calls):
            removed += polling_removed(g, calls, cfg)
    if not removed:
        return Plan(basis=POLLING_REMEDY_BASIS,
                    reason=("aucune reprise retirable : chaque reprise a vu l'etat changer, suit une modification, une "
                            "consigne ou une compaction, ou reste due avec le remede (debut d'episode, retour de l'attente)"))
    return Plan(removed=removed, basis=POLLING_REMEDY_BASIS)


def _plan_mcp(f: B.Finding, members: list[Call], view: SessionView, cfg: dict[str, Any]) -> Plan:
    ev = f.evidence or {}
    if f.kind == "pagination_loop":
        return Plan(merged=_after_first_response(members, _gap_ms(cfg)),
                    basis="pages demandees en une fois : reponses du modele apres la premiere")
    if f.kind == "serial_in_response":
        gain = ev.get("parallel_gain_ms_high")
        if not isinstance(gain, (int, float)) or isinstance(gain, bool):
            span, longest = ev.get("span_ms"), ev.get("max_ms")
            if not isinstance(span, (int, float)) or not isinstance(longest, (int, float)):
                return Plan(reason="etendue ou duree des appels inconnue")
            gain = span - longest
        return Plan(parallel_ms=(0.0, float(max(0, gain))),
                    basis=("appels de chaque reponse lances ensemble : etendue ramenee a la duree du plus long (haut) ; "
                           "bas 0, cause de l'enchainement inconnue (dependance possible)"))
    if f.kind == "oversized_output":
        cap = ev.get("cap_tokens")
        by_key = {c.key: c for c in members}
        trimmed = [(by_key[o["key"]], (o["tokens"] - cap) / o["tokens"]) for o in ev.get("outputs") or []
                   if isinstance(cap, int) and o.get("key") in by_key and isinstance(o.get("tokens"), int) and o["tokens"] > cap]
        return Plan(trimmed=trimmed, basis=f"sorties ramenees a {cap} tokens (seuil d'alerte) ; appels gardes")
    return Plan(reason=f"type {f.kind} sans methode d'estimation")


_PLANS = {"A": _plan_reads, "B": _plan_failures, "C": _plan_series, "D": _plan_recipe, "E": _plan_tool_gap,
          "G": _plan_polling, "H": _plan_mcp}


def plan_finding(finding: B.Finding, view: SessionView, cfg: dict[str, Any] | None = None) -> Plan:
    """Appels qu'un signalement retire ou fusionne, selon sa regle ; `reason` dit pourquoi rien n'est chiffrable."""
    letter = finding.rule_id.split(".", 1)[0]
    if letter == "F":
        return Plan(reason="consigne redonnee : aucun appel retire ; le gain depend de la regle ecrite (CLAUDE.md / AGENTS.md)")
    by_key = _index(view)["by_key"]
    members = sorted((by_key[k] for k in dict.fromkeys(finding.calls) if k in by_key), key=lambda c: c.seq)
    if not members:
        return Plan(reason="aucun appel du signalement dans la vue analysee")
    builder = _PLANS.get(letter)
    if builder is None:
        return Plan(scope=len(members), reason=f"regle {finding.rule_id} sans methode d'estimation")
    plan = builder(finding, members, view, cfg or {})
    plan.scope = len(members)
    return plan


# ---------------------------------------------------------------------------------------------- calcul
class _Acc:
    """Tokens par cote (bas, haut) et par modele : entree non mise en cache, entree lue en cache, sortie."""

    def __init__(self) -> None:
        self.sides: dict[str, dict[Any, dict[str, float]]] = {"low": {}, "high": {}}
        self.parts: dict[str, float] = defaultdict(float)

    def add(self, side: str, model: Any, *, label: str, uncached: float = 0.0, cached: float = 0.0, output: float = 0.0) -> None:
        row = self.sides[side].setdefault(model, {"input": 0.0, "cached": 0.0, "output": 0.0})
        row["input"] += uncached
        row["cached"] += cached
        row["output"] += output
        self.parts[f"{label}_{side}"] += uncached + cached + output

    def total(self, side: str, part: str) -> int:
        return round(sum(r[part] for r in self.sides[side].values()))

    def cost(self, side: str) -> tuple[float | None, int]:
        """Cout estime d'un cote (tarifs de base : une part d'appel n'est pas une requete) et tokens sans tarif."""
        total, priced, unpriced = 0.0, False, 0
        for model, r in self.sides[side].items():
            parts = {"uncached_input": round(r["input"]), "cached_input": round(r["cached"]), "output": round(r["output"]),
                     "cache_write": None, "complete": True}
            c = cost_of(parts, model, per_request=False)
            if c["priced"]:
                total += c[side]
                priced = True
            else:
                unpriced += parts["uncached_input"] + parts["cached_input"] + parts["output"]
        # ! Un cote sans aucun token (ou sans token hors tarif) coute 0 $, pas "inconnu" : None laissait le cout bas
        #   vide alors que les tokens bas valaient 0 (fusion sans contenu retire, par exemple).
        return (round(total, 6) if priced or unpriced == 0 else None), unpriced


def _content(idx: dict[str, Any], attr: dict[str, Any], items: list[tuple[Call, float]], acc: _Acc,
             label: str = "content", emitter: bool = True) -> tuple[int, int]:
    """Contenu retire : (appels mesures par la croissance du contexte, appels a part calculee, appels dont la part
    mesuree a ete plafonnee par la taille de leur sortie). Chaque appel compte pour la fraction donnee de sa sortie
    (1 : appel retire ; moins : sortie reduite, appel garde, `emitter` False : la sortie de la requete emettrice reste
    due). Bas : part plafonnee ; haut : part au prorata avant plafond (croissance que la sortie n'explique pas)."""
    added, resid, uncapped = attr["added"], attr["resid"], attr.get("uncapped") or {}
    measured = allocated = capped = 0
    for c, frac in items:
        a = added.get(c.key)
        alloc_in, alloc_out = _allocation(c)
        alloc_out = alloc_out if emitter else None
        if a is None and alloc_in is None and alloc_out is None:
            continue
        model = _model_of(idx, c)
        later = resid.get(c.key, 0) if a is not None else 0
        u = _uncached_later(idx, c, later) if a is not None else 0.0
        if a is not None:
            measured += 1
            acc.add("low", model, label=label, uncached=a * frac * (1 + u), cached=a * frac * (later - u))
        a_high = max(a or 0, uncapped.get(c.key, 0.0))
        capped += int(a_high > (a or 0))
        allocated += int(alloc_in is not None or alloc_out is not None)
        acc.add("high", model, label=label, uncached=(max(alloc_in or 0, a_high) + a_high * u) * frac,
                cached=a_high * frac * (later - u))
        if emitter:
            acc.add("high", model, label="emitter_output", output=alloc_out or 0)
    return measured, allocated, capped


def _round_trips(idx: dict[str, Any], removed: list[Call], merged: list[Call], acc: _Acc, gap_ms: int) -> dict[str, Any]:
    """Reponses du modele evitees : bas = celles qui n'emettaient QUE des appels retires ou fusionnes (requete
    emettrice connue) ; haut = toute reponse emettrice concernee, plus, sans requete connue, les reponses deduites des
    ecarts. Le contexte relu par chacune (entree lue en cache) compte comme gain en cache."""
    by_emitter: dict[tuple[str, str], list[Call]] = defaultdict(list)
    unknown: dict[str, list[Call]] = defaultdict(list)
    for c in merged:
        acc.add("high", _model_of(idx, c), label="emitter_output", output=_allocation(c)[1] or 0)
    for c in removed + merged:
        e = B.emitter(c)
        (by_emitter[(c.agent_key, e)] if e else unknown[c.agent_key]).append(c)
    certain = context_known = 0
    for key, calls in by_emitter.items():
        whole = idx["emitted"].get(key, 0) <= len(calls)
        certain += int(whole)
        resp = idx["responses"].get(key) or {}
        ctx = resp.get("cached")
        if ctx is None:
            ctx = next((as_int((c.usage or {}).get("emitter_cached_input_tokens")) for c in calls
                        if as_int((c.usage or {}).get("emitter_cached_input_tokens")) is not None), None)
        if ctx is None:
            continue
        context_known += 1
        model = resp.get("model") or _model_of(idx, calls[0])
        acc.add("high", model, label="round_trip_context", cached=ctx)
        if whole:
            acc.add("low", model, label="round_trip_context", cached=ctx)
    guessed = sum(B.responses_of(sorted(cs, key=lambda c: (c.order_ns, c.seq)), gap_ms) for cs in unknown.values())
    return {"low": certain, "high": len(by_emitter) + guessed, "with_known_emitter": len(by_emitter),
            "inferred_from_gaps": guessed, "context_known_for": context_known}


_NO_END = -(1 << 63)


_merge_iv = B.merge_intervals


def _measure(ivs: list[tuple[int, int]]) -> int:
    return sum(e - s for s, e in ivs)


def _minus(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> int:
    """Mesure de a prive de b (listes fusionnees et triees)."""
    total, j = 0, 0
    for s, e in a:
        cur = s
        while j < len(b) and b[j][1] <= cur:
            j += 1
        k = j
        while k < len(b) and b[k][0] < e:
            if b[k][0] > cur:
                total += b[k][0] - cur
            cur = max(cur, b[k][1])
            k += 1
        if cur < e:
            total += e - cur
    return total


def _kept_overlap(idx: dict[str, Any], agent: str, ivs: list[tuple[int, int]], gone: set[str]) -> list[tuple[int, int]]:
    """Parties des intervalles retires (fusionnes, tries) couvertes par les appels GARDES du meme agent.

    # ! Recherche par intervalle retire, pas sur toute l'etendue [premier, dernier] : des appels retires epars sur une
    #   longue session faisaient relire tout le couloir. Les appels commences avant un intervalle et qui le debordent le
    #   couvrent tous depuis son debut : seule la plus longue fin compte (fin maximale par prefixe, `lane_reach`).
    #   Remonter de la duree du plus long appel du couloir parcourait tout le couloir des qu'un seul appel durait
    #   longtemps ; ce parcours ne revient que si l'appel a la plus longue fin est lui-meme retire ou fusionne.
    """
    lane, starts = idx["lanes"].get(agent, []), idx["lane_starts"].get(agent, [])
    ends, keys = idx["lane_reach"].get(agent) or ([_NO_END], [None])
    out: list[tuple[int, int]] = []
    for lo, hi in ivs:
        i = bisect.bisect_left(starts, lo)
        j = bisect.bisect_left(starts, hi)
        out += [(s, min(e, hi)) for s, e, key in lane[i:j] if key not in gone and e > lo]
        if i and ends[i] > lo:
            if keys[i] not in gone:
                reach = ends[i]
            else:
                k = bisect.bisect_left(starts, lo - idx["lane_max"].get(agent, 0))
                reach = max((e for _, e, key in lane[k:i] if key not in gone), default=_NO_END)
            if reach > lo:
                out.append((lo, min(reach, hi)))
    return _merge_iv(out)


def _durations(view: SessionView, idx: dict[str, Any], removed: list[Call], merged: list[Call]) -> dict[str, Any]:
    """Temps des appels : bas = duree murale des appels retires hors recouvrement avec les appels gardes du meme agent ;
    haut = leur duree murale + appels sans horodatage (duree seule) + appels fusionnes (s'ils partaient en parallele)."""
    gone = {c.key for c in removed} | {c.key for c in merged}
    per_agent: dict[str, list[tuple[int, int]]] = defaultdict(list)
    untimed = known = 0
    for c in removed:
        if _timed(c, view):
            per_agent[c.agent_key].append((c.start_ns, c.end_ns))
            known += 1
        elif isinstance(c.duration_ms, int) and c.agent_key not in view.timing_unreliable_agents:
            untimed += c.duration_ms
            known += 1
    low = high = 0
    for agent, ivs in per_agent.items():
        merged_ivs = _merge_iv(ivs)
        high += _measure(merged_ivs)
        low += _minus(merged_ivs, _kept_overlap(idx, agent, merged_ivs, gone))
    merged_timed = [c for c in merged if _timed(c, view)]
    by_agent: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for c in merged_timed:
        by_agent[c.agent_key].append((c.start_ns, c.end_ns))
    merged_ns = sum(_measure(_merge_iv(v)) for v in by_agent.values())
    return {"low_ms": low / 1e6, "high_ms": high / 1e6 + untimed + merged_ns / 1e6, "known_for": known + len(merged_timed)}


def _empty(reason: str, plan: Plan) -> dict[str, Any]:
    return {"kind": KIND, "unit": UNIT, "mode": "none", "method": f"non chiffrable : {reason}",
            **{k: None for k in NUMERIC_FIELDS},
            "basis": plan.basis or None,
            "coverage": {"scope_calls": plan.scope, "removed_calls": 0, "merged_calls": 0, "trimmed_calls": 0},
            "round_trips": None, "model_latency": None, "parts": None, "prices_as_of": PRICING["as_of"]}


def _dedupe(calls: Iterable[Call]) -> list[Call]:
    return list({c.key: c for c in calls}.values())


def estimate_plan(view: SessionView, plan: Plan, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Estimation d'un plan (appels retires, appels fusionnes) : champs du contrat A1, plus couverture et detail."""
    removed = _dedupe(plan.removed)
    gone = {c.key for c in removed}
    merged = [c for c in _dedupe(plan.merged) if c.key not in gone]
    trimmed = [(c, f) for c, f in {c.key: (c, f) for c, f in plan.trimmed}.values() if c.key not in gone and 0 < f <= 1]
    par = plan.parallel_ms
    if plan.reason or not (removed or merged or trimmed or par):
        return _empty(plan.reason or "aucun appel retire, fusionne, reduit ni lance en parallele", plan)
    idx = _index(view)
    acc = _Acc()
    attr = attribute_added(view)
    measured, allocated, capped = _content(idx, attr, [(c, 1.0) for c in removed], acc)
    t_measured, t_allocated, t_capped = _content(idx, attr, trimmed, acc, label="trimmed", emitter=False)
    rts = _round_trips(idx, removed, merged, acc, _gap_ms(cfg))
    merged_alloc = sum(1 for c in merged if _allocation(c)[1] is not None)
    # * Appels seulement lances ensemble : aucun token ne change, le gain en tokens est nul, pas inconnu.
    only_parallel = not (removed or merged or trimmed)
    tokens_known = bool(measured or allocated or merged_alloc or rts["context_known_for"] or t_measured or t_allocated
                        or only_parallel)
    low_known = tokens_known and (measured > 0 or not removed) and (t_measured > 0 or not trimmed)
    mechanisms = [name for name, present in (("remove", removed), ("merge", merged), ("trim", trimmed), ("parallel", par))
                  if present]
    out: dict[str, Any] = {"kind": KIND, "unit": UNIT, "mode": mechanisms[0] if len(mechanisms) == 1 else "mixed"}
    for side, known in (("low", low_known), ("high", tokens_known)):
        unc = acc.total(side, "input") + acc.total(side, "output")
        cac = acc.total(side, "cached")
        cost = acc.cost(side)[0] if not only_parallel else 0.0
        out |= {f"uncached_{side}": unc if known else None, f"cached_{side}": cac if known else None,
                f"total_{side}": unc + cac if known else None, f"cost_usd_{side}": cost if known else None}
    unpriced = acc.cost("high")[1]
    lat = model_latency(view)
    dur = _durations(view, idx, removed, merged)
    time_low = time_high = None
    if (removed or merged) and (dur["known_for"] or lat):
        per_rt = lat["median_ms"] if lat else 0
        time_low, time_high = dur["low_ms"] + rts["low"] * per_rt, dur["high_ms"] + rts["high"] * per_rt
    if par:
        time_low, time_high = (time_low or 0) + par[0], (time_high or 0) + par[1]
    out["time_ms_low"] = None if time_low is None else round(time_low)
    out["time_ms_high"] = None if time_high is None else round(time_high)
    out |= {"method": _method(plan, removed, merged, measured, allocated, rts, dur, lat, tokens_known,
                              (trimmed, t_measured, t_allocated), capped + t_capped),
            "basis": plan.basis or None,
            "coverage": {"scope_calls": plan.scope or len(removed) + len(merged) + len(trimmed), "removed_calls": len(removed),
                         "merged_calls": len(merged), "trimmed_calls": len(trimmed), "content_measured": measured + t_measured,
                         "allocated": allocated + t_allocated, "capped": capped + t_capped,
                         "durations_known": dur["known_for"], "unpriced_tokens_high": unpriced},
            "round_trips": rts, "model_latency": lat,
            "parts": {k: round(v) for k, v in sorted(acc.parts.items())} if tokens_known else None,
            "prices_as_of": PRICING["as_of"]}
    return out


def _method(plan: Plan, removed: list[Call], merged: list[Call], measured: int, allocated: int, rts: dict[str, Any],
            dur: dict[str, Any], lat: dict[str, Any] | None, tokens_known: bool,
            trim: tuple[list[tuple[Call, float]], int, int] = ([], 0, 0), capped: int = 0) -> str:
    trimmed, t_measured, t_allocated = trim
    parts = ["estimation, pas une mesure"]
    if plan.basis:
        parts.append(f"perimetre : {plan.basis}")
    if removed:
        parts.append(f"{len(removed)} appel(s) retire(s) : bas = tokens que leurs sorties ajoutaient au contexte (croissance "
                     f"mesuree de l'entree, {measured}/{len(removed)} appel(s)) x (1 + requetes suivantes de la fenetre), "
                     "partie non mise en cache lue requete par requete ; haut = part de sortie de la requete emettrice + "
                     f"part d'entree de la requete consommatrice ({allocated}/{len(removed)} appel(s)) + relectures")
    if merged:
        parts.append(f"{len(merged)} appel(s) fusionne(s) dans une reponse anterieure : leur contenu reste lu (bas = 0 en "
                     "entree non mise en cache), haut = sortie des reponses evitees")
    if trimmed:
        parts.append(f"{len(trimmed)} sortie(s) reduite(s), appels gardes : la part retiree de chaque sortie s'applique a ce "
                     f"qu'elle ajoutait au contexte et a ses relectures (bas : croissance mesuree, {t_measured}/{len(trimmed)} "
                     f"appel(s) ; haut : part d'entree calculee a l'import, {t_allocated}/{len(trimmed)} appel(s)) ; aucune "
                     "reponse du modele evitee")
    if capped:
        parts.append(f"{capped} sortie(s) plafonnee(s) par leur taille : la croissance mesuree depassait ce qu'elles "
                     "peuvent porter (rappel du client, piece jointe) ; l'excedent ne compte que dans le haut")
    if plan.parallel_ms:
        parts.append("appels lances ensemble : aucun token ne change ; temps : de 0 (dependance possible) a l'etendue moins "
                     "la duree du plus long")
    if removed or merged:
        parts.append(f"reponses du modele evitees : {rts['low']} certaine(s) (n'emettaient que ces appels) a {rts['high']}"
                     + (f" (dont {rts['inferred_from_gaps']} deduite(s) des ecarts)" if rts["inferred_from_gaps"] else "")
                     + " ; le contexte qu'elles relisaient compte en entree lue en cache")
    if not tokens_known:
        parts.append("tokens non chiffrables : aucun releve par reponse ni part par appel pour ces appels "
                     "(importer les rollouts Codex ou les transcripts Claude)")
    elif (removed and not measured) or (trimmed and not t_measured):
        parts.append("bas inconnu : croissance du contexte non mesurable pour ces appels (rang de la requete consommatrice absent)")
    if removed or merged:
        time = [f"duree murale de {dur['known_for']} appel(s) (bas : hors recouvrement avec les appels gardes du meme agent)"
                ] if dur["known_for"] else ["durees des appels inconnues"]
        time.append(f"reponses evitees x latence mediane du modele ({lat['median_ms']} ms sur {lat['samples']} mesures : "
                    f"{lat['basis']})" if lat else
                    "latence du modele non mesurable dans la session : reponses evitees non converties en temps")
        parts.append("temps : " + " + ".join(time))
    elif trimmed and not plan.parallel_ms:
        parts.append("temps : non estime (une sortie plus petite ne retire aucun appel)")
    parts.append(f"cout : tarifs publics au {PRICING['as_of']}, tarif de base, modele observe de chaque appel ; aucune "
                 "donnee de facturation lue")
    return " ; ".join(parts)


# ---------------------------------------------------------------------------------------------- API publique
def estimate_finding(finding: B.Finding, view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Gain estime d'un signalement (contrat A1) : {kind, method, uncached_low, uncached_high, cached_low, cached_high,
    total_low, total_high, time_ms_low, time_ms_high, cost_usd_low, cost_usd_high} et le detail (couverture, reponses
    evitees, latence, parts). Ne leve jamais : une donnee absente donne des champs None et la methode dit pourquoi."""
    try:
        return estimate_plan(view, plan_finding(finding, view, cfg), cfg)
    except Exception as exc:  # ! une estimation ne doit jamais casser un rapport
        return _empty(f"erreur interne ({type(exc).__name__})", Plan(scope=len(finding.calls)))


def estimate_calls(view: SessionView, calls: Iterable[Call], mode: str = "remove", cfg: dict[str, Any] | None = None,
                   basis: str = "") -> dict[str, Any]:
    """Gain estime si ces appels etaient retires (`remove`) ou emis d'un coup avec le premier (`merge`)."""
    calls = list(calls)
    if mode == "merge":
        return estimate_plan(view, Plan(merged=_after_first_response(calls, _gap_ms(cfg)), scope=len(calls), basis=basis), cfg)
    return estimate_plan(view, Plan(removed=calls, scope=len(calls), basis=basis), cfg)


def estimate_runs(view: SessionView, runs: Iterable[list[Call]], cfg: dict[str, Any] | None = None,
                  basis: str = "") -> dict[str, Any]:
    """Gain estime si chaque suite d'appels etait emise d'un coup avec SON premier appel (suites disjointes)."""
    runs = [list(r) for r in runs]
    merged = [c for r in runs for c in _after_first_response(r, _gap_ms(cfg))]
    return estimate_plan(view, Plan(merged=merged, scope=sum(len(r) for r in runs), basis=basis), cfg)


def estimate_trimmed(view: SessionView, items: Iterable[tuple[Call, float]], cfg: dict[str, Any] | None = None,
                     basis: str = "") -> dict[str, Any]:
    """Gain estime si la sortie de chaque appel etait reduite de la fraction donnee (appels gardes)."""
    items = list(items)
    return estimate_plan(view, Plan(trimmed=items, scope=len(items), basis=basis), cfg)


def estimate_composition(view: SessionView, items: Iterable[tuple[Call, int | None]], basis: str = "") -> dict[str, Any]:
    """Gain estime si le texte que le modele ecrit pour chaque appel (commande, consigne de delegation) n'etait plus a
    ecrire : sortie seulement, aucun appel ni reponse evites (temps non estime). `items` : (appel, tokens du texte
    estimes par l'appelant, None si inconnus). Bas = ces tokens ; haut = la part de sortie de la requete emettrice
    calculee a l'import, si elle est plus grande."""
    items = list(items)
    plan = Plan(scope=len(items), basis=basis)
    try:
        idx = _index(view)
        acc = _Acc()
        low_known = high_known = 0
        for c, text in items:
            out = _allocation(c)[1]
            model = _model_of(idx, c)
            if text is not None:
                low_known += 1
                acc.add("low", model, label="composition", output=text)
            if text is not None or out is not None:
                high_known += 1
                acc.add("high", model, label="composition", output=max(text or 0, out or 0))
        if not high_known:
            return _empty("ni longueur du texte ni part de sortie de la requete emettrice pour ces appels", plan)
        out_est: dict[str, Any] = {"kind": KIND, "unit": UNIT, "mode": "compose"}
        for side, known in (("low", low_known == len(items)), ("high", True)):
            unc = acc.total(side, "output")
            out_est |= {f"uncached_{side}": unc if known else None, f"cached_{side}": 0 if known else None,
                        f"total_{side}": unc if known else None, f"cost_usd_{side}": acc.cost(side)[0] if known else None}
        out_est |= {"time_ms_low": None, "time_ms_high": None,
                    "method": ("estimation, pas une mesure" + (f" ; perimetre : {basis}" if basis else "")
                               + f" ; sortie du modele pour ecrire le texte de {len(items)} appel(s) : bas = longueur du "
                               f"texte / {BYTES_PER_TOKEN} moins l'appel court qui le remplace ({low_known}/{len(items)} "
                               "connu(s)) ; haut = part de sortie de la requete emettrice calculee a l'import, si plus grande ; "
                               "temps : non estime (aucun appel ni reponse evites) ; cout : tarifs publics au "
                               f"{PRICING['as_of']}, tarif de base"),
                    "basis": basis or None,
                    "coverage": {"scope_calls": len(items), "removed_calls": 0, "merged_calls": 0, "trimmed_calls": 0,
                                 "text_known": low_known, "allocated": high_known},
                    "round_trips": None, "model_latency": None,
                    "parts": {k: round(v) for k, v in sorted(acc.parts.items())}, "prices_as_of": PRICING["as_of"]}
        return out_est
    except Exception as exc:  # ! jamais bloquant pour le rapport
        return _empty(f"erreur interne ({type(exc).__name__})", plan)


def estimate_scenario(scenario: dict[str, Any], view: SessionView, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Gain estime d'un scenario de remplacement (`replacements`), None si sa strategie ne retire ni ne fusionne rien."""
    mode = _SCENARIO_MODES.get(str(scenario.get("strategy")))
    by_key = _index(view)["by_key"]
    keys = list(scenario.get("removed_calls") or [])
    if scenario.get("strategy") == "wait" and keys and (scenario.get("affected_calls") or [None])[0] in keys:
        keys = keys[1:]      # * une attente remplace les autres : la premiere reste acquise
    calls = [by_key[k] for k in keys if k in by_key]
    if mode is None or not calls:
        return None
    return estimate_calls(view, calls, mode, cfg, basis=f"appels retires par le scenario ({scenario.get('strategy')})")


def estimate_union(view: SessionView, findings: Iterable[B.Finding], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Gain estime de l'ensemble des signalements d'une session, chaque appel et chaque reponse comptes une fois."""
    findings = list(findings)
    removed: dict[str, Call] = {}
    merged: dict[str, Call] = {}
    trimmed: dict[str, tuple[Call, float]] = {}
    parallel: list[tuple[set[str], tuple[float, float]]] = []
    plan = Plan(scope=len({k for f in findings for k in f.calls}),
                basis=f"union des appels retires ou fusionnes par {len(findings)} signalement(s)")
    try:
        for f in findings:
            p = plan_finding(f, view, cfg)
            removed.update((c.key, c) for c in p.removed)
            merged.update((c.key, c) for c in p.merged)
            for c, frac in p.trimmed:
                if frac > trimmed.get(c.key, (c, 0.0))[1]:
                    trimmed[c.key] = (c, frac)        # * une sortie reduite par deux signalements : la plus forte reduction
            if p.parallel_ms:
                parallel.append((set(f.calls), p.parallel_ms))
        plan.removed, plan.merged = list(removed.values()), [c for k, c in merged.items() if k not in removed]
        plan.trimmed = [v for k, v in trimmed.items() if k not in removed]
        # * Appels lances ensemble : un groupe dont un appel est retire ailleurs ne compte pas (son temps l'est deja).
        kept = [ms for keys, ms in parallel if not keys & removed.keys()]
        plan.parallel_ms = (sum(lo for lo, _ in kept), sum(hi for _, hi in kept)) if kept else None
        return estimate_plan(view, plan, cfg)
    except Exception as exc:  # ! jamais bloquant pour le rapport
        return _empty(f"erreur interne ({type(exc).__name__})", plan)


def attach_savings(view: SessionView, findings: Iterable[B.Finding], cfg: dict[str, Any] | None = None) -> None:
    """Range l'estimation de chaque signalement dans `finding.savings` (serialisee sous `savings` dans les rapports)."""
    for f in findings:
        f.savings = estimate_finding(f, view, cfg)


def sum_estimates(estimates: Iterable[dict[str, Any] | None], basis: str) -> dict[str, Any]:
    """Somme d'estimations portant sur des appels DISJOINTS (sessions differentes, signalements d'un meme motif) : un
    champ reste None si aucune estimation ne le chiffre ; `known_for` dit combien l'ont chiffre."""
    rows = [e for e in estimates if isinstance(e, dict)]
    out: dict[str, Any] = {"kind": KIND, "unit": UNIT, "estimates": len(rows)}
    for k in NUMERIC_FIELDS:
        vals = [e[k] for e in rows if isinstance(e.get(k), (int, float)) and not isinstance(e.get(k), bool)]
        out[k] = (round(sum(vals), 6) if k.startswith("cost") else round(sum(vals))) if vals else None
    out["known_for"] = sum(1 for e in rows if e.get("uncached_high") is not None)
    out["method"] = (f"somme de {len(rows)} estimation(s) ({out['known_for']} chiffree(s) en tokens) : {basis} ; chaque "
                     "estimation garde sa methode ; motifs differents non additionnables")
    return out


# ---------------------------------------------------------------------------------------------- rendu
def _n(v: Any) -> str:
    return f"{int(round(v)):,}".replace(",", " ")


def _duration(ms: Any) -> str:
    from agentwatch.detectors.repeated_calls import fmt_duration
    return fmt_duration(ms / 1000)


def _range(lo: Any, hi: Any, fmt: Any) -> str | None:
    if lo is None and hi is None:
        return None
    if lo is None:
        return f"jusqu'a {fmt(hi)}"
    if hi is None:
        return f"au moins {fmt(lo)}"
    a, b = fmt(lo), fmt(hi)
    return a if a == b else f"{a} a {b}"


def token_range(est: dict[str, Any] | None) -> str | None:
    """Fourchette des tokens (entree non mise en cache + sortie) : "1 200 a 5 400", "jusqu'a 40", ou None."""
    if not isinstance(est, dict):
        return None
    return _range(est.get("uncached_low"), est.get("uncached_high"), _n)


def short_range(est: dict[str, Any] | None) -> str:
    """Fourchette courte pour un tableau : "1 200 a 5 400 tokens (estimation)", ou "-" si rien n'est chiffre."""
    tok = token_range(est)
    return f"{tok} tokens (estimation)" if tok else "-"


def range_text(est: dict[str, Any] | None) -> str:
    """Gain estime en une ligne : fourchette, unite et le mot "estimation" ; pour Markdown et le terminal enrichi."""
    if not isinstance(est, dict):
        return "Gain estime : non calcule"
    if est.get("uncached_high") is None and est.get("time_ms_high") is None:
        reason = str(est.get("method") or "").removeprefix("non chiffrable : ")
        return f"Gain estime (estimation) : non chiffrable ({reason.split(' ; ')[0] or 'donnees absentes'})"
    parts = []
    tok = _range(est.get("uncached_low"), est.get("uncached_high"), _n)
    parts.append(f"{tok} tokens (entree non mise en cache + sortie)" if tok else "tokens non chiffrables")
    total = _range(est.get("total_low"), est.get("total_high"), _n)
    if total:
        parts.append(f"{total} tokens avec l'entree lue en cache")
    when = _range(est.get("time_ms_low"), est.get("time_ms_high"), _duration)
    if when:
        parts.append(f"{when} de temps")
    usd = _range(est.get("cost_usd_low"), est.get("cost_usd_high"), lambda v: f"{v:.2f} $")
    if usd:
        parts.append(f"{usd} (tarifs publics au {est.get('prices_as_of') or PRICING['as_of']})")
    return "Gain estime (estimation, fourchette basse a haute) : " + " ; ".join(parts)
