"""Corrections de la revue v1 (couloir ANALYSE) : plafond des parts de croissance du contexte, tranches de temps
coupees a la fenetre, totaux de session d'une tranche (contrat C3), causes d'echec, cout bas connu, cycles de parents,
lectures tolerantes (correlation, tokens, timing, motifs, MCP, tranches), attente bloquante simulee, intervalles du
Gantt, recouvrement des appels gardes, ventilation des outils en un passage, libelle des commandes.

Donnees synthetiques uniquement.
"""

from __future__ import annotations

import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agentwatch import CLIENT_CODEX
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import build_session
from agentwatch.core.timeslice import slice_view
from agentwatch.detectors import POLLING_KINDS as DETECTOR_POLLING_KINDS
from agentwatch.detectors import repeated_calls as G
from agentwatch.detectors.base import merge_intervals, response_gap_ms
from agentwatch.detectors.error_loops import cause_kind
from agentwatch.reports import agents_tree as AT
from agentwatch.reports import mcp_report as M
from agentwatch.reports import proposals as P
from agentwatch.reports import savings as SV
from agentwatch.reports import tokens as TK
from agentwatch.reports.context import CAP_OVERHEAD_TOKENS, CAP_TOKENS_PER_BYTE, _split, attribute_added, context_costs
from agentwatch.reports.stats import compute_stats
from agentwatch.reports.timing import lane_intervals, session_timing
from agentwatch.selftest import Synth
from tests.test_analysis_tokens import INVENTORY, SEC, T0, _alloc, _call, _ev, _resp, claude_session

MODEL = "claude-opus-5-5"


def s(x: float) -> int:
    return T0 + int(x * SEC)


def _key(view: Any, call_id: str) -> str:
    return next(c.key for c in view.calls if c.call_id == call_id)


# ---------------------------------------------------------------------------------------------- 1. plafond des parts
def _capped_session(out_bytes: int = 153) -> list[dict[str, Any]]:
    """Cas reel reduit (session 110b9991) : une sortie de 153 octets consommee par une reponse dont l'entree croit de
    11 469 tokens (61 102 + 664 -> 73 235) ; le reste de la croissance vient d'autre chose (rappel du client)."""
    ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL}),
          _resp(None, 0, s(1), 61102, 60000, None, 664, MODEL),
          _resp(None, 1, s(3), 73235, 61700, None, 50, MODEL),
          _resp(None, 2, s(5), 73400, 73200, None, 40, MODEL)]
    ev += _call("g1", s(1.2), s(1.4), tool="Glob", category=S.CAT_SEARCH, usage=_alloc(12000, 30, 1, "main-r0", 61102),
                output_size_bytes=out_bytes, params={"pattern": "**/*.md"})
    return ev


class OutputCapTests(unittest.TestCase):
    def test_small_output_keeps_a_share_near_its_size(self) -> None:
        view = build_session(_capped_session(), {})
        attr = attribute_added(view)
        k = _key(view, "g1")
        growth = 73235 - 61102 - 664
        cap = CAP_OVERHEAD_TOKENS + CAP_TOKENS_PER_BYTE * 153
        self.assertAlmostEqual(attr["added"][k], cap)
        self.assertAlmostEqual(attr["uncapped"][k], growth)
        rest = [u for u in attr["unassigned"] if u["capped"]]
        self.assertEqual(len(rest), 1)
        self.assertAlmostEqual(rest[0]["added"], growth - cap)
        self.assertEqual(attr["capped"]["calls"], 1)
        self.assertAlmostEqual(attr["capped"]["tokens"], growth - cap)
        # * Le plafond est publie par le rapport de contexte.
        self.assertEqual(context_costs(view)["capped"]["calls"], 1)

    def test_savings_low_uses_the_cap_and_high_keeps_the_growth(self) -> None:
        view = build_session(_capped_session(), {})
        est = SV.estimate_calls(view, [c for c in view.calls if c.call_id == "g1"])
        growth = 73235 - 61102 - 664
        self.assertLess(est["uncached_low"], 2 * (CAP_OVERHEAD_TOKENS + CAP_TOKENS_PER_BYTE * 153))
        self.assertGreaterEqual(est["uncached_high"], growth)
        self.assertEqual(est["coverage"]["capped"], 1)
        self.assertIn("plafonnee", est["method"])

    def test_large_output_is_not_capped(self) -> None:
        view = build_session(_capped_session(out_bytes=40000), {})
        attr = attribute_added(view)
        k = _key(view, "g1")
        self.assertAlmostEqual(attr["added"][k], 73235 - 61102 - 664)
        self.assertNotIn(k, attr["uncapped"])
        self.assertFalse([u for u in attr["unassigned"] if u["capped"]])

    def test_excess_goes_to_outputs_with_headroom_even_with_zero_weights(self) -> None:
        shares, raw, rest = _split(1000.0, [0, 0, 0], [100.0, 1000.0, None])
        self.assertEqual(raw, [1000 / 3] * 3)
        self.assertAlmostEqual(shares[0], 100.0)
        self.assertAlmostEqual(shares[2], 1000 / 3)        # * sans plafond : part au prorata, pas d'excedent
        self.assertAlmostEqual(sum(shares) + rest, 1000.0)
        self.assertAlmostEqual(rest, 0.0)
        shares, _raw, rest = _split(1000.0, [5, 5], [10.0, 20.0])
        self.assertEqual(shares, [10.0, 20.0])
        self.assertAlmostEqual(rest, 970.0)


# ---------------------------------------------------------------------------------------------- 2. tranche de temps
class TimingWindowTests(unittest.TestCase):
    def test_call_spanning_both_edges_is_clipped_to_the_window(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL}),
              _resp(None, 0, s(1), 1000, 0, None, 50, MODEL, latency_ms=500),
              _resp(None, 1, s(101), 1200, 1000, None, 50, MODEL, latency_ms=500)]
        ev += _call("long", s(2), s(100), tool="Bash", category=S.CAT_SHELL)
        view = build_session(ev, {})
        part = slice_view(view, s(40), s(60))
        t = session_timing(part)
        self.assertTrue(t["measured"])
        self.assertEqual((t["first_ns"], t["last_ns"]), (s(40), s(60)))
        self.assertEqual(t["span_ms"], 20000)
        self.assertEqual(sum(t["budget"].values()), t["span_ms"])
        tree = AT.agent_tree(part)
        self.assertGreaterEqual(tree["first_ns"], s(40))
        self.assertLessEqual(tree["last_ns"], s(60))
        # * Vue entiere inchangee : l'appel garde son etendue.
        whole = session_timing(view)
        self.assertLessEqual(whole["first_ns"], s(2))
        self.assertGreaterEqual(whole["last_ns"], s(100))

    def test_nested_slices_intersect_their_windows(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL})]
        ev += _call("long", s(2), s(100), tool="Bash", category=S.CAT_SHELL)
        view = build_session(ev, {})
        part = slice_view(slice_view(view, s(10), s(60)), s(30), s(90))
        self.assertEqual(part.window, (s(30), s(60)))


# ---------------------------------------------------------------------------------------------- 3. totaux d'une tranche
class SliceTotalsTests(unittest.TestCase):
    def test_slice_never_counts_more_than_the_whole_session(self) -> None:
        view = build_session(claude_session(), {})
        whole = TK.session_totals(view)
        self.assertIsNotNone(whole)
        for lo, hi in ((0, 4.7), (0, 6), (4.4, 5.2), (0, 500)):
            part = TK.session_totals(slice_view(view, s(lo), s(hi)))
            if part is None:
                continue
            self.assertLessEqual(part["total"], whole["total"], (lo, hi))
            self.assertLessEqual(part["all_tokens"], whole["all_tokens"], (lo, hi))

    def test_sliced_session_marker_is_main_thread_only(self) -> None:
        view = build_session(claude_session(), {})
        part = slice_view(view, s(0), s(500))
        sessions = [m.meta["usage"] for m in part.markers
                    if m.phase == S.PHASE_USAGE and (m.meta.get("usage") or {}).get("scope") == "session"]
        for u in sessions:
            if u.get("sliced"):
                self.assertNotIn("a1", json.dumps({k: v for k, v in u.items() if k != "agents"}))
                self.assertEqual(u["requests"], 4)          # * fil principal : 4 requetes ; a1 sous `agents`
                self.assertEqual(u["agents"]["a1"]["requests"], 2)


# ---------------------------------------------------------------------------------------------- 4. causes d'echec
class CauseKindTests(unittest.TestCase):
    CASES = (
        ("FAILED tests/test_validation.py::test_x - AssertionError", None),
        ("cache invalidation failed: connection refused", "connection"),
        ("fatal: not a valid object name main~3", None),
        ("HTTP 400 Bad Request", None),
        ("MCP error -32602: Invalid params: missing field `id`", "validation"),
        ("Invalid arguments: 'count' should be a valid integer", "validation"),
        ("connection refused; validation error: field required", "validation"),
        ("ECONNRESET while reading response", "connection"),
    )

    def test_cases(self) -> None:
        for text, expected in self.CASES:
            with self.subTest(text=text):
                self.assertEqual(cause_kind(text), expected)


# ---------------------------------------------------------------------------------------------- 5. cout bas connu
class LowCostTests(unittest.TestCase):
    def test_low_cost_is_zero_not_unknown_when_low_tokens_are_zero(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL}),
              _resp(None, 0, s(1), 10000, 0, None, 100, MODEL), _resp(None, 1, s(3), 12000, 9000, None, 100, MODEL),
              _resp(None, 2, s(5), 13000, 12000, None, 100, MODEL)]
        # * c2 et c3 emis par la meme reponse r1 : fusionner c2 seul n'evite pas cette reponse (bas = 0 token).
        ev += _call("c1", s(1.2), s(1.5), usage=_alloc(1900, 60, 1, "main-r0", 10000), params={"file_path": "a.py"})
        ev += _call("c2", s(3.2), s(3.6), usage=_alloc(500, 50, 2, "main-r1", 12000), params={"file_path": "b.py"})
        ev += _call("c3", s(3.3), s(3.7), usage=_alloc(400, 50, 2, "main-r1", 12000), params={"file_path": "c.py"})
        view = build_session(ev, {})
        est = SV.estimate_plan(view, SV.Plan(merged=[c for c in view.calls if c.call_id == "c2"], scope=1))
        self.assertEqual(est["total_low"], 0)
        self.assertEqual(est["cost_usd_low"], 0.0)
        self.assertIsNotNone(est["cost_usd_high"])

    def test_unpriced_tokens_keep_cost_unknown(self) -> None:
        acc = SV._Acc()
        acc.add("low", "modele-inconnu-x", label="content", uncached=100)
        self.assertEqual(acc.cost("low"), (None, 100))
        self.assertEqual(SV._Acc().cost("low"), (0.0, 0))


# ---------------------------------------------------------------------------------------------- 6. cycles de parents
class ParentCycleTests(unittest.TestCase):
    def _nodes(self, first: dict[str, int]) -> dict[str, dict[str, Any]]:
        return {a: {"first_ns": first.get(a)} for a in (AT.ROOT, "A", "B", "C")}

    def _infos(self, parents: dict[str, str]) -> dict[str, Any]:
        return {a: SimpleNamespace(parent_agent_id=p, parent_basis="fixture") for a, p in parents.items()}

    def test_tail_into_cycle_keeps_its_parent(self) -> None:
        nodes = self._nodes({"A": 10, "B": 20, "C": 30})
        parents = AT._parents(nodes, self._infos({"A": "B", "B": "A", "C": "A"}))
        self.assertEqual(parents["C"], "A")
        self.assertEqual(parents["A"], AT.ROOT)                 # * premier vu du cycle : coupe ici
        self.assertEqual(parents["B"], "A")
        self.assertIn("circulaire", nodes["A"]["parent_basis"])
        for a in ("A", "B", "C"):
            seen, cur = set(), a
            while cur != AT.ROOT:
                self.assertNotIn(cur, seen)
                seen.add(cur)
                cur = parents[cur]

    def test_cut_does_not_depend_on_walk_order(self) -> None:
        for order in (("C", "A", "B"), ("B", "C", "A"), ("A", "B", "C")):
            nodes = {AT.ROOT: {"first_ns": 0}, **{a: {"first_ns": {"A": 50, "B": 5, "C": 30}[a]} for a in order}}
            parents = AT._parents(nodes, self._infos({"A": "B", "B": "C", "C": "A"}))
            self.assertEqual(parents["B"], AT.ROOT, order)
            self.assertEqual((parents["A"], parents["C"]), ("B", "A"), order)


# ---------------------------------------------------------------------------------------------- 7-12. lectures tolerantes
class TolerantInputTests(unittest.TestCase):
    def test_correlate_session_and_thread_markers_with_unreadable_requests(self) -> None:
        ev = claude_session()
        ev.append(_ev(S.PHASE_USAGE, s(420), usage={
            "scope": "session", "source": "claude:transcript", "requests": "x", "input_tokens": 1,
            "agents": {"a1": {"requests": "x", "totals": {"input_tokens": 1}}, "a2": {"requests": [1]}}}))
        ev.append(_ev(S.PHASE_USAGE, s(421), usage={"scope": "thread", "agent_id": "a1", "requests": "x"}))
        view = build_session(ev, {})
        self.assertTrue(view.calls)
        self.assertIsInstance(TK.token_breakdown(view), dict)

    def test_token_breakdown_survives_malformed_usage_and_inventory(self) -> None:
        ev = claude_session()
        ev.append(_resp(None, 9, s(450), "12", [1], None, -5, MODEL, window="w"))
        ev.append(_ev(S.PHASE_USAGE, s(451), usage={"scope": "session", "requests": "x", "input_tokens": "abc",
                                                    "output_tokens": -3, "agents": "x"}))
        bad_inv = dict(INVENTORY, by_server=["x"], builtin={"tools": "x", "bytes": None}, total_bytes="big")
        ev.append(_ev(S.PHASE_CONTEXT_INVENTORY, s(452), session_meta={"inventory": bad_inv}))
        ev.append(_ev(S.PHASE_CONTEXT_INVENTORY, s(453), session_meta={"inventory": dict(INVENTORY, by_server={"s": "x"})}))
        view = build_session(ev, {})
        out = TK.token_breakdown(view)
        self.assertIsInstance(out, dict)
        json.dumps(out, default=str)
        self.assertIsInstance(compute_stats(view), dict)

    def test_session_timing_with_negative_output(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL}),
              _resp(None, 0, s(1), 1000, 0, None, -5, MODEL, latency_ms=500),
              _resp(None, 1, s(3), 1200, 1000, None, 40, MODEL, latency_ms=700)]
        ev += _call("c1", s(1.2), s(1.5))
        out = session_timing(build_session(ev, {}))
        self.assertTrue(out["measured"])

    def test_slice_with_string_tokens(self) -> None:
        ev = claude_session()
        ev.append(_resp(None, 9, s(5.5), "12", "x", None, "7", MODEL))
        view = build_session(ev, {})
        part = slice_view(view, s(0), s(6))
        self.assertIsInstance(TK.token_breakdown(part), dict)

    def test_mine_patterns_skips_malformed_shapes(self) -> None:
        good = {"version": P.SHAPES_VERSION, "client": CLIENT_CODEX, "session_id": "s", "project": "/p", "model": "m",
                "first_time": "2026-12-01T08:00:00Z", "last_time": "2026-12-01T09:00:00Z", "calls": 1, "shapes": ["a", 3],
                "tools": [], "sequences": [{"g": [0, "x", 9], "n": "x", "rt": None, "s": "x", "sv": "x"}, "bad"],
                "chains": [{"srv": 3, "g": "x"}, None], "commands": [{"h": None, "n": -1, "chars": True}],
                "paragraphs": "x", "delegations": [{"fp": 1}], "dropped": [], "error": None}
        shapes = [None, 1, "x", {}, {"version": "x"}, good, dict(good, session_id="t"), dict(good, session_id="u")]
        stats: dict[str, Any] = {}
        out = P.mine_patterns(shapes, stats=stats)
        self.assertIsInstance(out, list)
        self.assertGreater(stats.get("skipped_shapes", 0), 0)
        rng = random.Random(3)
        junk: list[Any] = [None, "x", -1, 1.5, [], {}, {"a": 1}, [None], True]
        for _ in range(200):
            sh = dict(good, session_id=str(rng.random()))
            for k in ("sequences", "chains", "commands", "paragraphs", "delegations", "shapes", "tools"):
                if rng.random() < 0.5:
                    sh[k] = rng.choice(junk)
            P.mine_patterns([sh, sh, sh])

    def test_merge_mcp_stats_skips_malformed_rows(self) -> None:
        good = {"server": "srv", "tool": "t", "session": "s1", "calls": 3, "errors": 1, "durations": None}
        rows: list[Any] = [None, "x", {}, {"server": 3}, {"server": "srv", "tool": None, "calls": "x"},
                           {"server": "srv", "tool": "t", "calls": -1, "durations": {"n": "x", "hist": "x"}},
                           {"server": "srv", "tool": "t", "calls": 2, "durations": {"n": 2, "sum": 10, "min": 1, "max": 9,
                                                                                    "hist": [[1, "x"], "y", [None]]}},
                           good, {"server": "srv", "tool": M.ROW_DEFINITIONS, "definitions": "x"}]
        out = M.merge_mcp_stats(rows)
        self.assertIsInstance(out, dict)
        json.dumps(out, default=str)


# ---------------------------------------------------------------------------------------------- 13. attente bloquante
def _old_blocking_kept(calls: list[Any], phases: list[str], episodes: list[tuple[int, int]], cap: int) -> int:
    """Boucle d'origine, attente par attente (reference pour l'equivalence)."""
    kept = 0
    for a, b in episodes:
        kept += 1
        changes = [calls[k].order_ns for k in range(a + 1, b + 1)
                   if phases[k] != phases[k - 1] and "unknown" not in (phases[k], phases[k - 1])]
        t, end, ci = calls[a].order_ns, calls[b].order_ns, 0
        while t < end:
            while ci < len(changes) and changes[ci] <= t:
                ci += 1
            t = min(changes[ci], t + cap) if ci < len(changes) else t + cap
            kept += 1
    return min(kept, len(calls))


class BlockingWaitTests(unittest.TestCase):
    def test_same_result_as_the_wait_by_wait_loop(self) -> None:
        rng = random.Random(11)
        for _ in range(300):
            n = rng.randint(2, 30)
            times = sorted(rng.randint(0, 10_000) * 1_000_000 for _ in range(n))
            calls = [SimpleNamespace(order_ns=t) for t in times]
            phases = [rng.choice(["a", "b", "unknown"]) for _ in range(n)]
            cut = rng.randint(0, n - 1)
            episodes = [(0, cut), (cut + 1, n - 1)] if cut + 1 <= n - 1 else [(0, n - 1)]
            cap_s = rng.choice([0.5, 1.0, 3.0, 60.0])
            got = G.simulate_blocking_wait(calls, phases, episodes, cap_s)["calls"]
            self.assertEqual(got, _old_blocking_kept(calls, phases, episodes, max(1, int(cap_s * 1e9))))

    def test_tiny_cap_on_a_long_episode_stays_fast(self) -> None:
        calls = [SimpleNamespace(order_ns=k * 3600 * SEC) for k in range(50)]
        start = time.perf_counter()
        sim = G.simulate_blocking_wait(calls, ["a"] * 50, [(0, 49)], 1e-9)
        self.assertLess(time.perf_counter() - start, 0.5)
        self.assertEqual(sim["calls"], 50)

    def test_max_cooldown_has_a_floor(self) -> None:
        self.assertEqual(G.max_cooldown_s({"max_cooldown_s": 0.001}), G.MIN_MAX_COOLDOWN_S)
        self.assertEqual(G.max_cooldown_s({"max_cooldown_s": 90}), 90.0)
        self.assertEqual(G.max_cooldown_s({"max_cooldown_s": float("nan")}), 600.0)

    def test_polling_kinds_have_one_definition(self) -> None:
        self.assertIs(DETECTOR_POLLING_KINDS, G.POLLING_KINDS)
        self.assertIs(M.POLLING_KINDS, G.POLLING_KINDS)
        self.assertIn("wait_timeout", G.POLLING_KINDS)


# ---------------------------------------------------------------------------------------------- 22. Gantt et recouvrement
class IntervalTests(unittest.TestCase):
    def test_lane_intervals_until_matches_a_full_filter(self) -> None:
        ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": MODEL})]
        for i in range(40):
            ev += _call(f"c{i}", s(i), s(i + (30 if i == 0 else 0.5)))
        view = build_session(ev, {})
        everything = lane_intervals(view)
        for lo, hi in ((5, 9), (None, 3), (20, None), (0.2, 0.3)):
            since, until = (None if lo is None else s(lo)), (None if hi is None else s(hi))
            expected = [i for i in everything if not (since is not None and i["end_ns"] is not None and i["end_ns"] < since)
                        and not (until is not None and i["start_ns"] > until)]
            self.assertEqual(lane_intervals(view, since_ns=since, until_ns=until), expected)

    def test_kept_overlap_matches_brute_force(self) -> None:
        rng = random.Random(5)
        for _ in range(500):
            lane = sorted((st, st + rng.choice([0, 1, 5, 20, 80, 300]), f"k{i}")
                          for i, st in enumerate(rng.randint(0, 200) for _ in range(rng.randint(1, 20))))
            removed = [x for x in lane if rng.random() < 0.3]
            if not removed:
                continue
            gone = {x[2] for x in removed} | {x[2] for x in lane if rng.random() < 0.15}
            idx = {"lanes": {"a": lane}, "lane_starts": {"a": [x[0] for x in lane]},
                   "lane_max": {"a": max(e - b for b, e, _ in lane)}, "lane_reach": {"a": SV._reach(lane)}}
            ivs = merge_intervals((b, e) for b, e, _ in removed)
            covered = set()
            for b, e in ivs:
                covered |= set(range(b, e))
            for b, e, k in lane:
                if k not in gone:
                    covered -= set(range(b, e))
            self.assertEqual(SV._minus(ivs, SV._kept_overlap(idx, "a", ivs, gone)), len(covered))

    def test_shared_helpers(self) -> None:
        self.assertEqual(merge_intervals([(5, 6), (1, 3), (2, 4), (4, 4)]), [(1, 4), (5, 6)])
        self.assertEqual(response_gap_ms({"detectors": {"batchable": {"same_response_gap_ms": 500}}}), 500)
        self.assertEqual(response_gap_ms({"detectors": {"batchable": "x"}}), 2000)
        self.assertEqual(response_gap_ms({"detectors": {"batchable": {"same_response_gap_ms": "x"}}}), 2000)
        self.assertEqual(SV._gap_ms(None), P._gap_ms(None))


# ---------------------------------------------------------------------------------------------- 15. ventilation des outils
class ToolRowsTests(unittest.TestCase):
    def test_one_pass_matches_each_key_and_is_cached(self) -> None:
        view = build_session(claude_session(), {})
        attr = attribute_added(view)
        all_rows = TK._tool_rows_all(view, attr)
        self.assertIs(TK._tool_rows_all(view, attr), all_rows)
        for name, fn in (("tool", lambda c: c.tool_name or "?"), ("server", lambda c: c.mcp_server or "")):
            rows: dict[str, Any] = {}
            for c in view.calls:
                TK._add_row(rows, fn(c), TK._call_row(c, attr["added"], attr["resid"]))
            self.assertEqual(rows, all_rows[name])
        self.assertEqual(TK._tool_rows(view, attr, lambda c: c.tool_name or "?"), all_rows["tool"])
        self.assertEqual(set(TK.tool_token_rows(view)), set(all_rows["tool"]))
        self.assertEqual(TK.tool_token_rows(view)["Read"]["calls"], 2)


# ---------------------------------------------------------------------------------------------- 14, 16. motifs
class ProposalsFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = load_config(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_command_label_never_carries_the_command_text(self) -> None:
        syn = Synth(self.home, session_id="s0", cfg=self.cfg, client=CLIENT_CODEX)
        syn.session_start()
        syn.user_prompt("go")
        cmd = "python tools/upload.py --token=SECRETVALUE123 --input data/raw/batch.csv --output data/clean/out.json"
        syn.bash(cmd)
        syn.bash(cmd)
        syn.stop()
        sh = P.session_shapes(syn.view(), self.cfg)
        self.assertEqual(len(sh["commands"]), 1)
        label = sh["commands"][0]["label"]
        self.assertNotIn("SECRET", json.dumps(sh))
        self.assertTrue(label.startswith("python #"), label)
        self.assertLessEqual(len(label), 60)

    def test_round_trips_are_counted_once_per_occurrence(self) -> None:
        view = build_session(claude_session(), {})
        by_id = {c.call_id: c for c in view.calls}
        runs = [[("read", [by_id["c1"]]), ("read_sub", [by_id["s_c1"]])]]
        found = P._occurrences(runs, 2, 2000)
        self.assertEqual(found.rts[("read", "read_sub")], 1)           # * emis par deux reponses : un aller-retour
        facts = {c.key: ("aaaaaa", "tttttt", 1) for c in view.calls}
        real = P.B.responses_of

        def forbidden(*_a: Any) -> int:
            raise AssertionError("responses_of recalcule")

        P.B.responses_of = forbidden
        try:
            kept, dropped = P._gram_entries(view, found, facts, 10, 2000, None, "fixture")
        finally:
            P.B.responses_of = real
        self.assertEqual((len(kept), dropped, kept[0][1]["rt"]), (1, 0, 1))


# ---------------------------------------------------------------------------------------------- 21. performance
class PerformanceFixesTests(unittest.TestCase):
    def test_mcp_stats_and_shapes_on_three_thousand_calls(self) -> None:
        events: list[dict[str, Any]] = [_ev(S.PHASE_SESSION_START, T0, client=CLIENT_CODEX,
                                            session_meta={"model": "gpt-6.1-sol"})]
        for i in range(3000):
            t = T0 + i * SEC
            agent = None if i % 4 else f"w{i % 40}"
            extra = {"agent_id": agent, "agent_type": "worker"} if agent else {}
            events.append(_resp(agent, i, t + 900_000_000, 20000, 19000, None, 100 + i % 900, "gpt-6.1-sol",
                                source="codex:rollout", client=CLIENT_CODEX, format="token_count"))
            if i % 3 == 0:
                events += _call(f"c{i}", t + 1000, t + 600_000_000, tool=f"mcp__srv{i % 5}__tool{i % 7}",
                                category=S.CAT_MCP, mcp_server=f"srv{i % 5}", mcp_tool=f"tool{i % 7}", client=CLIENT_CODEX,
                                output_size_bytes=1000 + i, params={"id": str(i % 50)}, **extra)
            else:
                cmd = f"python tools/convert_{i % 11}.py --input data/raw/batch{i % 13}.csv --output data/clean/out.json"
                events += _call(f"c{i}", t + 1000, t + 600_000_000, tool="shell", category=S.CAT_SHELL,
                                client=CLIENT_CODEX, output_size_bytes=1000, target=cmd,
                                params={"command": cmd, "shell_heads": ["python"]}, **extra)
        view = build_session(events, {})
        start = time.perf_counter()
        rows = M.mcp_session_stats(view)
        mid = time.perf_counter()
        shapes = P.session_shapes(view)
        end = time.perf_counter()
        self.assertTrue(rows)
        self.assertIsNone(shapes["error"])
        self.assertLess(end - start, 6.0, f"{(mid - start) * 1000:.0f} + {(end - mid) * 1000:.0f} ms")  # * cible < 1 s
        print(f"\n  mcp_session_stats + session_shapes, 3000 appels : {(mid - start) * 1000:.0f} + "
              f"{(end - mid) * 1000:.0f} ms", end=" ")


if __name__ == "__main__":
    unittest.main()
