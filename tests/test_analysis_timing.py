"""Ou part le temps (reports/timing.py), arbre des agents (reports/agents_tree.py), rapport 1.2 et ses sections
Markdown et Rich ("Gains possibles", "Ou part le temps", "Agents", "Tokens", "MCP").

Donnees synthetiques uniquement (releves par requete du contrat C1, parts par appel du contrat C2).
"""

from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from agentwatch import CLIENT_CODEX
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import build_session
from agentwatch.reports import overview as OV
from agentwatch.reports.agents_tree import agent_tree
from agentwatch.reports.json_report import REPORT_VERSION, build_report
from agentwatch.reports.markdown import render_markdown
from agentwatch.reports.replacements import _attach_savings
from agentwatch.reports.shared_json import compact_report, expand_report
from agentwatch.reports.stats import compute_stats, coverage_matrix
from agentwatch.reports.timing import BUDGET_KEYS, lane_intervals, session_timing
from agentwatch.reports.tokens import token_breakdown
from tests.test_analysis_tokens import SEC, T0, _alloc, _call, _ev, _resp

MODEL = "claude-opus-5-5"


def s(x: float) -> int:
    return T0 + int(x * SEC)


def _end(events: list[dict[str, Any]], **fields: Any) -> list[dict[str, Any]]:
    events[1].update(fields)
    return events


def claude_session() -> list[dict[str, Any]]:
    """Fil principal (3 requetes, latence ecrite par le client) et sous-agent a1 lance par l'appel Agent.

    principal : modele [0.5, 2.5] (r0 emet c1 a 2.5, latence 2 s) ; c1 Read [2.5, 4.5], duree client 1.5 s -> avant
    execution [2.5, 3.0], outil [3.0, 4.5] ; c2 Bash en erreur [4, 6] ; c3 outil d'attente [7, 10] ; r1 [9.5, 10.5] ;
    Agent [11, 20] ; pause de 79.5 s ; r2 [99.5, 100]. a1 : r0 [11.6, 12] puis s_c1 Read [12, 13]."""
    ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL}),
          _resp(None, 0, s(2), 1000, 0, None, 50, MODEL, latency_ms=2000),
          _resp(None, 1, s(10.5), 1200, 900, None, 600, MODEL, latency_ms=1000),
          _resp(None, 2, s(100), 1500, 1100, None, 2500, MODEL, latency_ms=500),
          _resp("a1", 0, s(11.5), 500, 0, None, 40, "claude-haiku-5-5", latency_ms=400)]
    ev += _end(_call("c1", s(2.5), s(4.5), usage=_alloc(100, 10, 1, "main-r0", 1000)), duration_ms=1500)
    ev += _end(_call("c2", s(4), s(6), tool="Bash", category=S.CAT_SHELL), status=S.STATUS_ERROR)
    ev += _call("c3", s(7), s(10), tool="mcp__jobs__wait_for_job", category=S.CAT_MCP, mcp_server="jobs",
                mcp_tool="wait_for_job")
    ev += _call("ag", s(11), s(20), tool="Agent", category=S.CAT_AGENT, evidence_end={"spawned_agent_id": "a1"})
    ev += _call("s_c1", s(12), s(13), usage=_alloc(50, 5, 1, "a1-r0", 500), agent_id="a1", agent_type="Explore")
    return ev


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def view(self, events: list[dict[str, Any]] | None = None):
        return build_session(claude_session() if events is None else events, self.cfg)

    def lane(self, timing: dict[str, Any], agent: str) -> dict[str, Any]:
        return next(lane for lane in timing["lanes"] if lane["agent_id"] == agent)


class BudgetTests(_Case):
    def test_parts_are_exclusive_and_sum_to_the_span(self) -> None:
        t = session_timing(self.view(), self.cfg)
        main = self.lane(t, "main")
        expected = {"model_ms": 3000, "tool_ms": 1000, "wait_ms": 12000, "failed_ms": 2000, "pre_exec_ms": 500,
                    "idle_ms": 81500}
        self.assertEqual(main["budget"], expected)
        self.assertEqual((main["span_ms"], main["busy_ms"]), (100000, 18500))
        a1 = self.lane(t, "a1")
        self.assertEqual(a1["budget"], {"model_ms": 400, "tool_ms": 1000, "wait_ms": 0, "failed_ms": 0, "pre_exec_ms": 0,
                                        "idle_ms": 100})
        for budget, span in [(lane["budget"], lane["span_ms"]) for lane in t["lanes"]] + [(t["budget"], t["span_ms"])]:
            self.assertEqual(sum(budget[k] for k in BUDGET_KEYS), span)
        # * Session : chaque instant une fois ; le travail de a1 tombe pendant l'attente du principal (Agent).
        self.assertEqual(t["budget"], expected)
        self.assertEqual(t["agent_time_ms"], 18500 + 1400)

    def test_wait_kinds_and_priority(self) -> None:
        t = session_timing(self.view(), self.cfg)
        self.assertEqual(t["wait_detail_ms"], {"subagent": 9000, "tool": 3000, "sleep": 0})
        items = {i.get("tool"): i for i in lane_intervals(self.view()) if i["kind"] == "call" and i["agent_id"] == "main"}
        self.assertEqual((items["Bash"]["bucket"], items["Agent"]["wait_kind"]), ("failed", "subagent"))
        self.assertEqual(items["mcp__jobs__wait_for_job"]["wait_kind"], "tool")

    def test_shell_sleep_is_a_wait(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0))]
        ev += _call("z", s(1), s(4), tool="Bash", category=S.CAT_SHELL, params={"shell_heads": ["Start-Sleep"]})
        t = session_timing(self.view(ev), self.cfg)
        self.assertEqual((t["wait_detail_ms"]["sleep"], t["budget"]["wait_ms"]), (3000, 3000))

    def test_pre_execution_needs_a_client_duration(self) -> None:
        items = {i["key"]: i for i in lane_intervals(self.view()) if i["kind"] == "call"}
        self.assertEqual(items["main|c1"]["pre_exec_ms"], 500)
        self.assertEqual(items["main|c3"]["pre_exec_ms"], 0)      # * duree reconstruite : aucun avant-execution

    def test_concurrency_longest_calls_and_tools(self) -> None:
        t = session_timing(self.view(), self.cfg)
        self.assertEqual(t["max_concurrency"], 2)
        self.assertEqual(t["concurrency"], {"calls": 2, "calls_at_ns": s(4), "agents": 2, "agents_at_ns": s(11.6)})
        self.assertEqual([(c["tool"], c["wall_ms"], c["bucket"]) for c in t["longest_calls"][:3]],
                         [("Agent", 9000, "wait"), ("mcp__jobs__wait_for_job", 3000, "wait"), ("Read", 2000, "tool")])
        self.assertEqual((t["top_tools"][0]["family"], t["top_tools"][0]["wait"]), ("Agent", True))

    def test_idle_gaps_follow_the_threshold(self) -> None:
        v = self.view()
        t = session_timing(v, self.cfg)
        self.assertEqual(t["idle_gaps_total"], {"count": 1, "ms": 79500, "threshold_s": 60})
        gap = t["idle_gaps"][0]
        self.assertEqual((gap["kind"], gap["before"]["what"], gap["after"]["what"]), ("unknown", "Agent #3", "reponse du modele"))
        wide = session_timing(v, {"report": {"timing": {"idle_gap_s": 100}}})
        self.assertEqual(wide["idle_gaps_total"]["count"], 0)
        self.assertEqual(session_timing(v, self.cfg)["idle_gaps_total"]["count"], 1)     # * un cache par reglage

    def test_model_latency_summary_and_output_buckets(self) -> None:
        t = session_timing(self.view(), self.cfg)
        self.assertEqual((t["model"]["responses"], t["model"]["by_basis"], t["model"]["median_ms"]), (4, {"latency": 4}, 750))
        self.assertIsNone(t["model"]["ttft"])
        rows = {r["bucket"]: (r["responses"], r["median_ms"]) for r in t["model_latency_by_output_tokens"]}
        self.assertEqual(rows, {"0-99": (2, 1200), "500-999": (1, 1000), "2000-4999": (1, 500)})

    def test_unreliable_agent_is_left_out_of_the_budget(self) -> None:
        v = self.view()
        v.timing_unreliable_agents = ["a1"]
        t = session_timing(v, self.cfg)
        a1 = self.lane(t, "a1")
        self.assertEqual((a1["timing_reliable"], a1["budget"]), (False, None))
        self.assertEqual((t["agent_time_ms"], t["unreliable_agents"]), (18500, ["a1"]))

    def test_instant_agent_is_counted_not_drawn(self) -> None:
        ev = claude_session() + [_ev(S.PHASE_SUBAGENT_START, s(50), agent_id="z9", session_meta={"agent_type": "x"})]
        t = session_timing(self.view(ev), self.cfg)
        self.assertEqual(t["instant_agents"], 1)
        self.assertNotIn("z9", [lane["agent_id"] for lane in t["lanes"]])

    def test_codex_response_end_turn_start_and_first_token(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0), client=CLIENT_CODEX),
              _ev(S.PHASE_TURN_START, s(1), client=CLIENT_CODEX),
              _resp(None, 0, s(3), 1000, 0, None, 50, "gpt-6.1-sol", source="codex:rollout", client=CLIENT_CODEX,
                    format="token_count"),
              _resp(None, 1, s(6), 1200, 900, None, 80, "gpt-6.1-sol", source="codex:rollout", client=CLIENT_CODEX,
                    format="token_count"),
              _ev(S.PHASE_TURN_END, s(6.5), client=CLIENT_CODEX,
                  session_meta={"duration_ms": 5500, "time_to_first_token_ms": 800})]
        ev += _call("k1", s(3.2), s(4), tool="shell", category=S.CAT_SHELL, client=CLIENT_CODEX)
        t = session_timing(self.view(ev), self.cfg)
        self.assertEqual(t["budget"], {"model_ms": 4200, "tool_ms": 800, "wait_ms": 0, "failed_ms": 0, "pre_exec_ms": 0,
                                       "idle_ms": 1500})
        self.assertEqual(t["model"]["by_basis"], {"inferred": 2})
        self.assertEqual((t["model"]["ttft"]["samples"], t["model"]["ttft"]["median_ms"]), (1, 800))

    def test_hooks_only_turns_give_deduced_model_time(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0)), _ev(S.PHASE_TURN_START, s(0)), _ev(S.PHASE_TURN_END, s(10))]
        ev += _call("h1", s(2), s(5))
        t = session_timing(self.view(ev), self.cfg)
        self.assertEqual((t["budget"]["model_ms"], t["budget"]["tool_ms"], t["budget"]["idle_ms"]), (7000, 3000, 0))
        self.assertEqual(t["model"]["turn_inferred_lanes"], 1)
        self.assertIn("deduit", self.lane(t, "main")["model_basis"])

    def test_empty_session_is_not_measured(self) -> None:
        t = session_timing(self.view([]), self.cfg)
        self.assertFalse(t["measured"])
        self.assertEqual(t["budget"], {k: None for k in BUDGET_KEYS})
        self.assertEqual(json.loads(json.dumps(t)), t)


class LaneIntervalTests(_Case):
    def test_sorted_typed_and_filtered(self) -> None:
        v = self.view()
        items = lane_intervals(v)
        self.assertEqual([i["start_ns"] for i in items], sorted(i["start_ns"] for i in items))
        self.assertEqual(sum(1 for i in items if i["kind"] == "request"), 4)
        r0 = items[0]
        self.assertEqual((r0["kind"], r0["start_ns"], r0["end_ns"], r0["basis"]), ("request", s(0.5), s(2.5), "latency"))
        window = lane_intervals(v, since_ns=s(9), until_ns=s(11.5))
        self.assertEqual([i.get("tool") or i["kind"] for i in window], ["mcp__jobs__wait_for_job", "request", "Agent"])
        self.assertEqual(len(lane_intervals(v, limit=2)), 2)
        window[0]["tool"] = "changed"
        self.assertEqual(lane_intervals(v, since_ns=s(9))[0]["tool"], "mcp__jobs__wait_for_job")
        self.assertEqual(json.loads(json.dumps(items)), items)


class AgentTreeTests(_Case):
    def test_subagent_nested_with_tokens_duration_calls_and_link(self) -> None:
        tree = agent_tree(self.view(), self.cfg)
        self.assertEqual((tree["id"], tree["depth"], tree["calls"], tree["tokens"]["total"]), ("main", 0, 4, 4850))
        (a1,) = tree["children"]
        self.assertEqual((a1["id"], a1["depth"], a1["calls"], a1["tokens"]["total"], a1["duration_ms"]), ("a1", 1, 1, 540, 1500))
        self.assertEqual((a1["parent_known"], a1["link_basis"], a1["model"]), (True, "exact:tool_response.agentId",
                                                                               "claude-haiku-5-5"))
        self.assertEqual(tree["subtree"], {"agents": 1, "calls": 5, "tokens_total": 5390, "tokens_known_for": 2})
        self.assertEqual(tree["summary"]["agents"], 1)
        self.assertEqual(json.loads(json.dumps(tree)), tree)

    def test_unknown_and_circular_parents_attach_to_main(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0))]
        for i, aid in enumerate(("b1", "b2", "b3")):
            ev += _call(f"x{i}", s(1 + i), s(1.5 + i), agent_id=aid, agent_type="Explore")
        v = self.view(ev)
        parents = {"b1": "b2", "b2": "b1", "b3": "ghost"}
        for info in v.agent_infos:
            info.parent_agent_id = parents.get(info.agent_id)
        tree = agent_tree(v, self.cfg)
        nodes, stack = {}, [tree]
        while stack:
            n = stack.pop()
            nodes[n["id"]] = n
            stack += n["children"]
        self.assertEqual(set(nodes), {"main", "b1", "b2", "b3"})
        self.assertEqual((nodes["b1"]["parent_agent_id"], nodes["b1"]["parent_known"]), ("main", False))
        self.assertEqual(nodes["b2"]["parent_agent_id"], "b1")
        self.assertEqual((nodes["b3"]["parent_agent_id"], nodes["b3"]["parent_known"]), ("main", False))
        self.assertEqual(tree["summary"]["max_depth"], 2)

    def test_agent_tool_usage_stays_apart(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, T0, session_meta={"model": MODEL}), _resp(None, 0, T0 + SEC, 1000, 0, 0, 10, MODEL)]
        ev += _call("ag", T0 + 2 * SEC, T0 + 9 * SEC, tool="Agent", category=S.CAT_AGENT,
                    usage={"scope": "agent", "source": "claude-code:Agent.tool_response", "agent_id": "a1",
                           "input_tokens": 50, "output_tokens": 40, "cache_read_tokens": 4000, "cache_creation_tokens": 10},
                    evidence_end={"spawned_agent_id": "a1"})
        ev += _call("s1", T0 + 3 * SEC, T0 + 4 * SEC, agent_id="a1", agent_type="Explore")
        tree = agent_tree(self.view(ev), self.cfg)
        a1 = tree["children"][0]
        self.assertIsNone(a1["tokens"])
        self.assertEqual((a1["tokens_last_request_only"]["uncached_input"], a1["tokens_last_request_only"]["output"]), (60, 40))
        self.assertEqual(tree["subtree"]["tokens_total"], 1010)
        self.assertIn("derniere requete seulement", OV.tree_lines(tree)[1])


class ReplacementTimeTests(_Case):
    def test_admissible_removal_carries_its_wall_time(self) -> None:
        v = self.view()
        scenario = {"strategy": "reuse", "removed_calls": ["main|c3"], "affected_calls": ["main|c3"], "validity": "admissible",
                    "sensitivity": {"all_unknowns_assumed_established": {"validity": "admissible"}},
                    "cost": {"tokens": {"reduction_estimate": None}, "wall_time_reduction_ms": None}}
        _attach_savings(v, scenario, self.cfg)
        wt = scenario["cost"]["wall_time_reduction_ms"]
        self.assertGreaterEqual(wt["low"], 3000)
        self.assertGreaterEqual(wt["high"], wt["low"])
        self.assertTrue(wt["method"])


class ReportTests(_Case):
    def report(self) -> dict[str, Any]:
        v = self.view()
        return build_report(v, compute_stats(v, self.cfg), coverage_matrix(v), [], self.cfg, {}, None)

    def test_version_sections_and_json_refs_round_trip(self) -> None:
        report = self.report()
        self.assertEqual((report["report_version"], REPORT_VERSION), ("1.2", "1.2"))
        for name in ("tokens", "timing", "agent_tree", "mcp"):
            self.assertIn(name, report)
        self.assertEqual(report["timing"]["budget"]["wait_ms"], 12000)
        self.assertEqual(report["agent_tree"]["children"][0]["id"], "a1")
        before = copy.deepcopy(report)
        self.assertEqual(json.loads(json.dumps(report)), report)
        compact = compact_report(report)
        self.assertEqual(compact["expanded_report_version"], "1.2")
        self.assertEqual(expand_report(json.loads(json.dumps(compact))), report)
        self.assertEqual(report, before)

    def test_markdown_sections(self) -> None:
        md = render_markdown(self.report())
        heads = [line for line in md.splitlines() if line.startswith("## ")]
        for h in ("## Gains possibles", "## Ou part le temps", "## Tokens : ou ils partent", "## Agents"):
            self.assertIn(h, heads)
        self.assertLess(heads.index("## Gains possibles"), heads.index("## Opportunites prioritaires"))
        self.assertIn("Repartition : modele 3.0 s (3 %) ; outils 1.0 s (1 %) ; attente 12 s (12 %)", md)
        self.assertIn("| principal | 1 min 40 s | 18 s |", md)
        self.assertIn("Arbre des agents", md)
        self.assertIn("  - `a1` (Explore, claude-haiku-5-5) : 1 appel(s), 540 tokens", md)
        self.assertIn("| Agent | Identifiant | Type | Statut |", md)
        self.assertIn("Aucun gain chiffre", md)

    def test_rich_sections(self) -> None:
        try:
            from agentwatch.reports.rich_view import export
            import rich  # noqa: F401
        except ImportError:
            self.skipTest("Rich absent")
        text = export(self.report(), "text", 140)
        for title in ("Gains possibles", "Ou part le temps", "Tokens", "MCP", "Agents"):
            self.assertIn(title, text)
        self.assertIn("a1 (Explore, claude-haiku-5-5)", text)

    def test_overview_lines_without_data(self) -> None:
        self.assertEqual(OV.time_lines(None), ["Temps non calcule pour ce rapport."])
        self.assertTrue(OV.time_lines({"measured": False, "method": "x"})[0].startswith("Temps non mesure"))
        self.assertEqual(OV.tree_lines(None), [])
        self.assertEqual(OV.mcp_lines({"measured": False}), ["Aucun appel MCP dans cette session."])
        est = {"uncached_low": 10, "uncached_high": 30, "time_ms_low": 1000, "time_ms_high": 2000}
        lines = OV.gains_lines({"findings": [{"title": "t", "rule_id": "r", "confidence": "high", "savings": est}],
                                "finding_cost_union": {"savings_estimate": est}})
        self.assertIn("10 a 30 tokens, 1.0 s a 2.0 s (estimation)", lines[0])
        self.assertEqual(lines[1], "- t (r, confiance high) : 10 a 30 tokens, 1.0 s a 2.0 s (estimation)")


class PerformanceTests(unittest.TestCase):
    def test_three_thousand_calls(self) -> None:
        events: list[dict[str, Any]] = [_ev(S.PHASE_SESSION_START, T0, client=CLIENT_CODEX, session_meta={"model": "gpt-6.1-sol"})]
        for i in range(3000):
            t = T0 + i * SEC
            agent = None if i % 4 else f"w{i % 40}"
            events.append(_resp(agent, i, t + 900_000_000, 20000, 19000, None, 100 + i % 900, "gpt-6.1-sol",
                                source="codex:rollout", client=CLIENT_CODEX, format="token_count"))
            events += _call(f"c{i}", t + 1000, t + 600_000_000, tool="shell", category=S.CAT_SHELL, client=CLIENT_CODEX,
                            output_size_bytes=1000, params={"shell_heads": ["rg"]},
                            **({"agent_id": agent, "agent_type": "worker"} if agent else {}))
        view = build_session(events, {})
        start = time.perf_counter()
        token_breakdown(view)
        timing = session_timing(view)
        tree = agent_tree(view)
        items = lane_intervals(view)
        elapsed = time.perf_counter() - start
        self.assertEqual((len(view.calls), len(items)), (3000, 6000))
        self.assertTrue(timing["measured"])
        self.assertEqual(tree["subtree"]["calls"], 3000)
        self.assertLess(elapsed, 2.0, f"{elapsed * 1000:.0f} ms")       # * cible 300 ms ; marge pour les machines lentes
        print(f"\n  tokens + timing + arbre + intervalles, 3000 appels : {elapsed * 1000:.0f} ms", end=" ")


if __name__ == "__main__":
    unittest.main()
