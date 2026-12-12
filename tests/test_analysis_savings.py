"""Gains estimes (reports/savings.py) : bornes basse et haute en entree non mise en cache + sortie, entree lue en cache
a part, temps, cout et methode ; plans par regle ; union sans double compte ; classement `recoverable` ; rendu.

Donnees synthetiques uniquement (releves par requete du contrat C1, parts par appel du contrat C2).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import build_session
from agentwatch.detectors.base import Finding, rank_findings
from agentwatch.reports import savings as SV
from agentwatch.reports.json_report import build_report, ranking_of
from agentwatch.reports.markdown import render_markdown
from agentwatch.reports.stats import compute_stats, coverage_matrix
from agentwatch.reports.tokens import cost_of
from tests.test_analysis_tokens import SEC, T0, _alloc, _call, _ev, _resp

MODEL = "claude-opus-5-5"


def s(x: float) -> int:
    return T0 + int(x * SEC)


def _responses(latency: bool = True) -> list[dict[str, Any]]:
    """Fil principal, 4 requetes : croissance mesuree 1 900 (rang 1), 900 (rang 2), 900 (rang 3) ; part non mise en
    cache de l'entree : 1000/13000 au rang 2, 1400/14000 au rang 3. Latence ecrite par le client : mediane 5 000 ms."""
    rows = [(0, 1, 10000, 0, 2000), (1, 3, 12000, 9000, 4000), (2, 5, 13000, 12000, 6000), (3, 7, 14000, 12600, 8000)]
    return [_resp(None, i, s(t), inp, cached, None, 100, MODEL, **({"latency_ms": lat} if latency else {}))
            for i, t, inp, cached, lat in rows]


def _session(*extra: list[dict[str, Any]], latency: bool = True) -> list[dict[str, Any]]:
    """c1 (emis par r0, consomme au rang 1) puis c2 (emis par r1, consomme au rang 2) : deux lectures de a.py."""
    ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL}), *_responses(latency)]
    ev += _call("c1", s(1.2), s(1.5), usage=_alloc(1900, 60, 1, "main-r0", 10000), params={"file_path": "a.py"})
    ev += _call("c2", s(3.2), s(3.6), usage=_alloc(900, 50, 2, "main-r1", 12000), params={"file_path": "a.py"})
    for e in extra:
        ev += e
    return ev


def _finding(keys: list[str], rule: str = "A.redundant_reads", kind: str = "fixture", confidence: str = "high",
             evidence: dict[str, Any] | None = None) -> Finding:
    return Finding(rule_id=rule, rule_version="fixture", kind=kind, title="fixture", confidence=confidence,
                   confidence_rationale="fixture", calls=keys, call_refs=[], evidence=evidence or {}, explanation="fixture",
                   counter_indications=[], missing_data=[], observed_cost={}, proposal={}, validation_protocol=[])


def _cost(uncached: int, cached: int, output: int) -> float:
    parts = {"uncached_input": uncached, "cached_input": cached, "output": output, "cache_write": None, "complete": True}
    return round(cost_of(parts, MODEL, per_request=False)["low"], 6)


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def view(self, *extra: list[dict[str, Any]], latency: bool = True):
        v = build_session(_session(*extra, latency=latency), self.cfg)
        self.k = {c.call_id: c for c in v.calls}
        return v


class RemoveTests(_Case):
    def test_low_and_high_bounds_of_a_removed_call(self) -> None:
        v = self.view()
        est = SV.estimate_calls(v, [self.k["c2"]])
        # * bas : 900 ajoutes x (1 + 1 requete suivante), dont 10 % non mis en cache au rang 3 ; la reponse r1 n'emettait
        #   que c2 : son contexte (9 000 lus en cache) disparait aussi. Haut : + sortie de r1 attribuee a c2 (50).
        self.assertEqual((est["kind"], est["unit"], est["mode"]), ("estimate", "uncached_input+output", "remove"))
        self.assertEqual((est["uncached_low"], est["cached_low"], est["total_low"]), (990, 9810, 10800))
        self.assertEqual((est["uncached_high"], est["cached_high"], est["total_high"]), (1040, 9810, 10850))
        self.assertEqual(est["parts"], {"content_high": 1800, "content_low": 1800, "emitter_output_high": 50,
                                        "round_trip_context_high": 9000, "round_trip_context_low": 9000})
        self.assertEqual((est["round_trips"]["low"], est["round_trips"]["high"]), (1, 1))
        self.assertEqual((est["coverage"]["content_measured"], est["coverage"]["allocated"]), (1, 1))
        self.assertAlmostEqual(est["cost_usd_low"], _cost(990, 9810, 0), places=6)
        self.assertAlmostEqual(est["cost_usd_high"], _cost(990, 9810, 50), places=6)
        # * temps : 400 ms d'appel + 1 reponse evitee x 5 000 ms (mediane des latences ecrites par le client)
        self.assertEqual((est["time_ms_low"], est["time_ms_high"]), (5400, 5400))
        self.assertEqual(est["model_latency"]["median_ms"], 5000)
        self.assertTrue(est["method"].startswith("estimation, pas une mesure"))
        self.assertEqual(est["prices_as_of"], "2026-12-07")
        json.dumps(est)

    def test_uncached_share_is_read_request_by_request(self) -> None:
        v = self.view()
        est = SV.estimate_calls(v, [self.k["c1"]])
        u = 1000 / 13000 + 1400 / 14000          # deux requetes suivent la consommatrice dans la fenetre
        self.assertEqual(est["uncached_low"], round(1900 * (1 + u)))
        self.assertEqual(est["cached_low"], round(1900 * (2 - u)))    # r0 relisait 0 token en cache
        self.assertEqual(est["uncached_high"], round(1900 + 1900 * u) + 60)

    def test_response_emitting_kept_calls_is_only_in_the_high_bound(self) -> None:
        extra = _call("c3", s(3.3), s(3.5), usage=_alloc(300, 10, 2, "main-r1", 12000), params={"file_path": "b.py"})
        v = self.view(extra)
        est = SV.estimate_calls(v, [self.k["c2"]])
        self.assertEqual((est["round_trips"]["low"], est["round_trips"]["high"]), (0, 1))
        self.assertAlmostEqual(est["cached_high"] - est["cached_low"], 9000, delta=1)   # arrondis par cote
        # * c3, garde, recouvre c2 de 3.3 a 3.5 s ; aucune reponse n'est evitee a coup sur
        self.assertEqual((est["time_ms_low"], est["time_ms_high"]), (200, 400 + 5000))
        self.assertLessEqual(est["uncached_low"], est["uncached_high"])

    def test_time_low_excludes_overlap_with_kept_calls(self) -> None:
        kept = _call("k", s(3.4), s(3.9), tool="Bash", category=S.CAT_SHELL, params={"command": "sleep 1"})
        v = self.view(kept)
        est = SV.estimate_calls(v, [self.k["c2"]])
        self.assertEqual((est["time_ms_low"], est["time_ms_high"]), (200 + 5000, 400 + 5000))
        self.assertEqual(SV._minus([[0, 10], [20, 30]], [[2, 4], [6, 12], [25, 40]]), 9)

    def test_missing_consumer_rank_leaves_the_low_bound_unknown(self) -> None:
        usage = {**_alloc(700, 40, 0, "main-r2", 13000), "consumer_index": None}
        v = self.view(_call("c4", s(5.2), s(5.3), usage=usage, params={"file_path": "c.py"}))
        est = SV.estimate_calls(v, [self.k["c4"]])
        self.assertIsNone(est["uncached_low"])
        self.assertIsNone(est["cost_usd_low"])
        self.assertEqual(est["uncached_high"], 740)
        self.assertEqual(est["cached_high"], 12000)                      # r2 n'emettait que c4
        self.assertIn("bas inconnu", est["method"])

    def test_hook_only_session_gives_time_and_no_tokens(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0))]
        for i in range(3):
            ev += _call(f"h{i}", s(10 * i), s(10 * i + 2), params={"file_path": "a.py"})
        v = build_session(ev, self.cfg)
        est = SV.estimate_calls(v, v.calls[1:])
        for key in ("uncached_low", "uncached_high", "cached_low", "total_high", "cost_usd_low", "cost_usd_high"):
            self.assertIsNone(est[key], key)
        self.assertEqual((est["time_ms_low"], est["time_ms_high"]), (4000, 4000))
        self.assertIn("tokens non chiffrables", est["method"])
        self.assertIn("latence du modele non mesurable", est["method"])
        self.assertIsNone(est["parts"])


class MergeTests(_Case):
    def test_merge_keeps_content_and_counts_the_avoided_response(self) -> None:
        v = self.view()
        est = SV.estimate_calls(v, [self.k["c1"], self.k["c2"]], "merge")
        self.assertEqual(est["mode"], "merge")
        self.assertEqual((est["uncached_low"], est["cached_low"]), (0, 9000))
        self.assertEqual((est["uncached_high"], est["cached_high"]), (50, 9000))
        self.assertEqual(est["coverage"]["merged_calls"], 1)
        # * bas : seule la reponse evitee ; haut : + duree de c2 s'il partait en parallele de c1
        self.assertEqual((est["time_ms_low"], est["time_ms_high"]), (5000, 5400))
        self.assertIn("fusionne", est["method"])


class LatencyTests(_Case):
    def test_client_recorded_latency_first(self) -> None:
        lat = SV.model_latency(self.view())
        self.assertEqual((lat["median_ms"], lat["samples"]), (5000, 4))
        self.assertIn("releves par requete", lat["basis"])

    def test_pairs_of_consumed_result_and_next_emitted_call(self) -> None:
        def alloc(consumer: int, emitter: int) -> dict[str, Any]:
            return {**_alloc(100, 10, consumer, f"main-r{emitter}", 10000), "consumer_request_id": f"main-r{consumer}"}
        ev = [_ev(S.PHASE_SESSION_START, s(0)), *_responses(latency=False)]
        for i, (t0, t1) in enumerate([(1.2, 1.5), (3.2, 3.6), (5.0, 5.1), (7.5, 7.6)], 1):
            ev += _call(f"p{i}", s(t0), s(t1), usage=alloc(i, i - 1), params={"file_path": f"{i}.py"})
        lat = SV.model_latency(build_session(ev, self.cfg))
        # * r1 : 1.5 -> 3.2 s ; r2 : 3.6 -> 5.0 s ; r3 : 5.1 -> 7.5 s
        self.assertEqual((lat["median_ms"], lat["samples"]), (1700, 3))
        self.assertIn("premier appel", lat["basis"])

    def test_too_few_samples_is_none(self) -> None:
        v = self.view(latency=False)
        self.assertIsNone(SV.model_latency(v))
        est = SV.estimate_calls(v, [self.k["c2"]])
        self.assertEqual((est["time_ms_low"], est["time_ms_high"]), (400, 400))
        self.assertIn("latence du modele non mesurable", est["method"])


class PlanTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.v = self.view(_call("c3", s(5.2), s(5.3), usage=_alloc(200, 20, 3, "main-r2", 13000),
                                 params={"file_path": "a.py"}))
        self.keys = [self.k[c].key for c in ("c1", "c2", "c3")]

    def removed(self, f: Finding) -> list[str]:
        return [c.call_id for c in SV.plan_finding(f, self.v, self.cfg).removed]

    def merged(self, f: Finding) -> list[str]:
        return [c.call_id for c in SV.plan_finding(f, self.v, self.cfg).merged]

    def test_reads_failures_and_batches(self) -> None:
        self.assertEqual(self.removed(_finding(self.keys)), ["c2", "c3"])
        batch = _finding(self.keys, kind="repeated_read_batch", evidence={"second_request": "main-r1"})
        self.assertEqual(self.removed(batch), ["c2"])
        # * B : le premier echec revele la cause, le succes final reste
        fail = _finding(self.keys, rule="B.error_loops", evidence={"later_success_seq": self.k["c3"].seq})
        self.assertEqual(self.removed(fail), ["c2"])
        self.assertEqual(self.merged(_finding(self.keys, rule="C.batchable")), ["c2", "c3"])

    def test_recipe_needs_a_demonstrated_saving(self) -> None:
        judged = _finding(self.keys, rule="D.automation_candidates", evidence={"saving_demonstrated": False})
        est = SV.estimate_finding(judged, self.v, self.cfg)
        self.assertEqual(est["mode"], "none")
        self.assertTrue(all(est[k] is None for k in SV.NUMERIC_FIELDS))
        self.assertTrue(est["method"].startswith("non chiffrable : economie non demontree"))
        mech = _finding(self.keys, rule="D.automation_candidates",
                        evidence={"saving_demonstrated": True, "avoidable_round_trips": 1,
                                  "occurrence_seqs": [[self.k["c1"].seq, self.k["c2"].seq]]})
        self.assertEqual(self.merged(mech), ["c2"])

    def test_rules_without_removed_calls_are_not_priced(self) -> None:
        for rule, reason in (("E.tool_gap", "outil structure"), ("F.repeated_guidance", "consigne redonnee"),
                             ("Z.unknown", "sans methode d'estimation")):
            est = SV.estimate_finding(_finding(self.keys, rule=rule), self.v, self.cfg)
            self.assertIsNone(est["uncached_high"], rule)
            self.assertIn(reason, est["method"], rule)
        est = SV.estimate_finding(_finding(["main|absent"]), self.v, self.cfg)
        self.assertIn("aucun appel du signalement", est["method"])

    def test_polling_removes_repeats_that_cost_a_round_trip(self) -> None:
        groups = {"groups": [{"call_keys": self.keys, "repeats": [{"round_trip": True}, {"round_trip": False}]},
                             {"call_keys": ["main|other", self.keys[2]], "repeats": [{"round_trip": True}]}]}
        with mock.patch("agentwatch.detectors.repeated_calls.analyse", return_value=groups):
            self.assertEqual(self.removed(_finding(self.keys, rule="G.repeated_calls")), ["c2"])

    def test_polling_removes_only_what_the_remedy_removes(self) -> None:
        # * Scenario de 01a08b74 (36e68cda, slow_polling sur get_deployment_status) : 12 appels, intervalles de 45 a
        #   115 s, 3 reprises apres un nouveau deploiement (utiles), puis un 12e appel 16 h plus tard (nouvel episode).
        #   Avant : les 11 reprises etaient retirees ; l'attente bloquante du signalement en garde 4 sur 12.
        gaps = [62, 45, 62, 51, 61, 72, 100, 115, 72, 64, 58053]
        times = [10.0]
        for g in gaps:
            times.append(times[-1] + g)
        events: list[dict[str, Any]] = []
        for i, t in enumerate(times):
            events += _call(f"p{i}", s(t), s(t + 0.5), tool="mcp__sites__get_deployment_status", category=S.CAT_MCP,
                            mcp_server="sites", mcp_tool="get_deployment_status", params={"id": "d1"})
        v = self.view(*[[e] for e in events])
        keys = [self.k[f"p{i}"].key for i in range(12)]
        useful = {2, 7, 8}
        reps = [{"round_trip": True, "value": "useful" if k in useful else "explained_no_gain", "phase": "done",
                 "reason": "after_change" if k in useful else "possible_change"} for k in range(1, 12)]
        group = {"call_keys": keys, "kind": "slow_polling", "repeats": reps,
                 "cadence": {"recommended": {"cooldown_s": 30.0, "avoided": 0, "removed_indices": []},
                             "blocking_wait": {"max_wait_s": 600.0, "calls": 4, "avoided": 8, "avoided_round_trips": 8}}}
        f = _finding(keys, rule="G.repeated_calls", kind="slow_polling")
        with mock.patch("agentwatch.detectors.repeated_calls.analyse", return_value={"groups": [group]}):
            got = [c.call_id for c in SV.plan_finding(f, v, self.cfg).removed]
            # * gardes : premier appel, reprises utiles, retour au delai maximal, fin d'episode, debut d'episode (16 h)
            self.assertEqual(got, ["p1", "p3", "p4", "p5", "p6", "p9"])
            # * plafond : jamais plus que les allers-retours evites par l'attente bloquante
            capped = {**group, "cadence": {**group["cadence"], "blocking_wait": {**group["cadence"]["blocking_wait"],
                                                                                  "avoided_round_trips": 2}}}
            self.assertEqual([c.call_id for c in SV.polling_removed(capped, [self.k[f"p{i}"] for i in range(12)],
                                                                    self.cfg)], ["p1", "p3"])
        # * Cadence serree : les appels que la cadence simulee retire, moins les reprises utiles.
        cad = {**group, "kind": "polling_cadence",
               "cadence": {**group["cadence"], "recommended": {"cooldown_s": 120.0, "avoided": 4,
                                                               "removed_indices": [1, 2, 3, 4]}}}
        with mock.patch("agentwatch.detectors.repeated_calls.analyse", return_value={"groups": [cad]}):
            got = [c.call_id for c in SV.plan_finding(_finding(keys, rule="G.repeated_calls", kind="polling_cadence"),
                                                       v, self.cfg).removed]
        self.assertEqual(got, ["p1", "p3", "p4"])
        # * Attente relancee (936d2a48) : les deux attentes qui ont vu l'etat change restent dues.
        wt = {"call_keys": keys[:4], "kind": "wait_timeout",
              "repeats": [{"round_trip": True, "value": v_, "phase": ph} for v_, ph in
                          (("useful", "done"), ("useful", "in_progress"), ("explained_no_gain", "in_progress"))],
              "cadence": {"blocking_wait": {"max_wait_s": 600.0, "avoided_round_trips": 2}}}
        self.assertEqual(SV.polling_removed(wt, [self.k[f"p{i}"] for i in range(4)], self.cfg), [])

    def test_estimate_never_raises(self) -> None:
        with mock.patch.object(SV, "plan_finding", side_effect=RuntimeError("boom")):
            est = SV.estimate_finding(_finding(self.keys), self.v, self.cfg)
            union = SV.estimate_union(self.v, [_finding(self.keys)], self.cfg)
        self.assertEqual(est["method"], "non chiffrable : erreur interne (RuntimeError)")
        self.assertEqual(union["method"], "non chiffrable : erreur interne (RuntimeError)")
        self.assertEqual(union["coverage"]["scope_calls"], 3)


class UnionAndSumTests(_Case):
    def test_union_counts_each_call_and_response_once(self) -> None:
        v = self.view()
        keys = [self.k["c1"].key, self.k["c2"].key]
        a, b = _finding(keys), _finding(keys, rule="B.error_loops")
        single = SV.estimate_finding(a, v, self.cfg)
        union = SV.estimate_union(v, [a, b], self.cfg)
        for k in SV.NUMERIC_FIELDS:
            self.assertEqual(union[k], single[k], k)
        self.assertIn("2 signalement(s)", union["basis"])
        summed = SV.sum_estimates([single, SV.estimate_finding(b, v, self.cfg)], "test")
        self.assertEqual(summed["uncached_high"], 2 * single["uncached_high"])    # une somme double, l'union non

    def test_sum_keeps_unknown_fields_unknown(self) -> None:
        v = self.view()
        priced = SV.estimate_calls(v, [self.k["c2"]])
        unknown = SV.estimate_finding(_finding([self.k["c1"].key], rule="E.tool_gap"), v, self.cfg)
        total = SV.sum_estimates([priced, unknown, None], "motif")
        self.assertEqual((total["estimates"], total["known_for"]), (2, 1))
        self.assertEqual((total["uncached_low"], total["uncached_high"]), (990, 1040))
        self.assertIsNone(SV.sum_estimates([unknown], "motif")["uncached_high"])
        self.assertIn("motif", total["method"])


class RankingTests(unittest.TestCase):
    def test_recoverable_ranks_by_estimated_gain_then_confidence(self) -> None:
        big = _finding(["k1"], confidence="low")
        big.savings = {"uncached_low": 50, "uncached_high": 60}
        wide = _finding(["k2"], confidence="medium")
        wide.savings = {"uncached_low": 10, "uncached_high": 100}
        sure = _finding(["k3", "k4"], confidence="high")
        unknown = _finding(["k5"], confidence="high")
        unknown.savings = {"uncached_low": None, "uncached_high": None}
        order = rank_findings([sure, wide, unknown, big], by="recoverable")
        self.assertEqual(order, [big, wide, sure, unknown])
        self.assertEqual(rank_findings([big, wide, sure], by="confidence"), [sure, wide, big])
        self.assertEqual(rank_findings([big, wide, sure], by="bogus"), [sure, wide, big])

    def test_ranking_option(self) -> None:
        self.assertEqual(ranking_of({}), "recoverable")
        self.assertEqual(ranking_of({"report": {"ranking": "confidence"}}), "confidence")
        self.assertEqual(ranking_of({"report": {"ranking": "bogus"}}), "recoverable")


class RenderTests(unittest.TestCase):
    def test_range_texts(self) -> None:
        est = {"uncached_low": 990, "uncached_high": 1040, "total_low": 10800, "total_high": 10850,
               "time_ms_low": 5400, "time_ms_high": 5400, "cost_usd_low": 0.0059, "cost_usd_high": 0.0069,
               "prices_as_of": "2026-12-07", "method": "estimation"}
        text = SV.range_text(est)
        self.assertTrue(text.startswith("Gain estime (estimation, fourchette basse a haute) : "))
        self.assertIn("990 a 1 040 tokens (entree non mise en cache + sortie)", text)
        self.assertIn("10 800 a 10 850 tokens avec l'entree lue en cache", text)
        self.assertIn("(tarifs publics au 2026-12-07)", text)
        self.assertEqual(SV.short_range(est), "990 a 1 040 tokens (estimation)")
        self.assertEqual(SV.short_range({**est, "uncached_low": None}), "jusqu'a 1 040 tokens (estimation)")
        self.assertEqual(SV.short_range(None), "-")
        empty = SV._empty("raison testee ; detail", SV.Plan())
        self.assertEqual(SV.range_text(empty), "Gain estime (estimation) : non chiffrable (raison testee)")
        self.assertEqual(SV.range_text(None), "Gain estime : non calcule")


class ReportIntegrationTests(_Case):
    def _report(self, cfg: dict[str, Any]) -> dict[str, Any]:
        v = self.view()
        keys = [self.k["c1"].key, self.k["c2"].key]
        findings = [_finding(keys, confidence="medium"), _finding(keys[:1], rule="E.tool_gap", confidence="high")]
        return build_report(v, compute_stats(v, cfg), coverage_matrix(v), findings, cfg, {}, None)

    def test_report_carries_estimates_ranked_by_recoverable_gain(self) -> None:
        report = self._report(self.cfg)
        self.assertEqual(report["ranking"], "recoverable")
        self.assertEqual([f["rule_id"] for f in report["findings"]], ["A.redundant_reads", "E.tool_gap"])
        first = report["findings"][0]["savings"]
        self.assertEqual((first["kind"], first["uncached_low"], first["uncached_high"]), ("estimate", 990, 1040))
        self.assertIsNone(report["findings"][1]["savings"]["uncached_high"])
        union = report["finding_cost_union"]["savings_estimate"]
        self.assertEqual((union["uncached_low"], union["uncached_high"]), (990, 1040))
        json.dumps(report)
        md = render_markdown(report)
        self.assertIn("Gain estime (estimation, fourchette basse a haute) : 990 a 1 040 tokens "
                      "(entree non mise en cache + sortie)", md)
        self.assertIn("non chiffrable (remplacement par un outil structure", md)
        by_conf = self._report({**self.cfg, "report": {**self.cfg.get("report", {}), "ranking": "confidence"}})
        self.assertEqual([f["rule_id"] for f in by_conf["findings"]], ["E.tool_gap", "A.redundant_reads"])

    def test_rich_view_shows_the_range(self) -> None:
        try:
            from agentwatch.reports.rich_view import export, rich_available
        except ImportError:                                  # pragma: no cover - rendu optionnel
            self.skipTest("rich_view indisponible")
        if not rich_available():
            self.skipTest("rich non installe")
        text = export(self._report(self.cfg), "text", width=200)
        self.assertIn("estimation", text)
        self.assertIn("990 a 1 040 tokens", text)


class TrendsTests(unittest.TestCase):
    def test_patterns_and_unions_carry_summed_estimates(self) -> None:
        from agentwatch.collector.store import EventStore
        from agentwatch.reports.trends import build_trends, render_trends_markdown
        from agentwatch.selftest import Synth
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config.json").write_text(json.dumps({"rollouts": {"auto_import": False}}), encoding="utf-8")
            cfg = load_config(home)
            for i, sid in enumerate(("t1", "t2"), 1):
                syn = Synth(home, session_id=sid, cwd=r"C:\proj")
                syn.n = i * 100
                syn.session_start(); syn.user_prompt()
                syn.read("a.py", "x"); syn.read("a.py", "x")
                syn.stop()
            report = build_trends(EventStore(home, cfg), cfg, {}, days=0)
        row = next(r for r in report["recurring"] if r["rule_id"] == "A.redundant_reads")
        # * sessions de hooks seuls : tokens non chiffrables, temps des appels retires connu
        self.assertEqual((row["savings"]["kind"], row["savings"]["estimates"]), ("estimate", 2))
        self.assertIsNone(row["savings"]["uncached_high"])
        self.assertIsNotNone(row["savings"]["time_ms_high"])
        union = report["finding_cost_union"]
        self.assertEqual(union["savings_estimate"]["estimates"], 2)
        self.assertTrue(all(u["savings_estimate"]["kind"] == "estimate" for u in union["by_session"]))
        md = render_trends_markdown(report)
        self.assertIn("Gain estime (tokens, estimation)", md)
        self.assertIn("Gain estime (estimation, fourchette basse a haute)", md)


class ScenarioTests(_Case):
    def test_wait_keeps_the_first_call_and_unknown_strategies_are_none(self) -> None:
        v = self.view()
        k1, k2 = self.k["c1"].key, self.k["c2"].key
        wait = SV.estimate_scenario({"strategy": "wait", "removed_calls": [k1, k2], "affected_calls": [k1]}, v, self.cfg)
        self.assertEqual(wait["coverage"]["removed_calls"], 1)
        self.assertEqual(wait["uncached_high"], SV.estimate_calls(v, [self.k["c2"]])["uncached_high"])
        batch = SV.estimate_scenario({"strategy": "batch", "removed_calls": [k1, k2]}, v, self.cfg)
        self.assertEqual(batch["mode"], "merge")
        self.assertIsNone(SV.estimate_scenario({"strategy": "observe", "removed_calls": [k1]}, v, self.cfg))
        self.assertIsNone(SV.estimate_scenario({"strategy": "reuse", "removed_calls": []}, v, self.cfg))


if __name__ == "__main__":
    unittest.main()
