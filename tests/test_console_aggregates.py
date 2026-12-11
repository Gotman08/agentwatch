"""Agregats multi-sessions : totaux, classements, debounce par generation d'analyse, API absentes."""
from __future__ import annotations

import time
import unittest
from unittest.mock import patch

from agentwatch.console import aggregates as G
from agentwatch.reports.feedback import set_feedback
from tests.test_console_worker import S, WorkerFixture, analysis_api


class AggregateTests(WorkerFixture):
    def setUp(self):
        super().setUp()
        self.mcp_session()
        self.put(session_id="other", cwd=str(self.b), project_dir=str(self.b), received_time_ns=self.ns + 30 * S)
        self.put(session_id="other", phase="usage", call_id=None, tool_name=None, tool_category=None, mcp_server=None,
                 mcp_tool=None, cwd=str(self.b), project_dir=str(self.b), model="model-y",
                 usage={"scope": "response", "input_tokens": 300, "output_tokens": 30, "response_id": "o1"},
                 received_time_ns=self.ns + 31 * S)
        # * Potentiel de session : union des signalements actifs (estimate_union), un seul signalement ici.
        self.api = dict(estimate_finding=lambda f, v: {"kind": "estimate", "uncached_low": 10, "uncached_high": 40},
                        estimate_union=lambda v, fs, cfg: {"kind": "estimate", "uncached_low": 10 if fs else None,
                                                          "uncached_high": 40 if fs else None})
        with analysis_api(**self.api):
            self.sync()
        self.aggs = G.Aggregates(self.db)

    def test_overview_totals_and_rankings(self):
        data = G.overview(self.db)
        t = data["totals"]
        self.assertEqual((t["sessions"], t["calls"], t["requests"], t["uncached_input"], t["output_tokens"]),
                         (2, 5, 2, 900, 80))
        self.assertEqual((t["savings_high"], t["pending"], t["failed"], t["measured_sessions"]), (40, 0, 0, 2))
        self.assertEqual([(p["name"], p["tokens"]) for p in data["by_project"]], [("a", 650), ("b", 330)])
        self.assertEqual([(m["model"], m["uncached_input"], m["sessions"]) for m in data["by_model"]],
                         [("model-x", 600, 1), ("model-y", 300, 1)])
        self.assertEqual([c["client"] for c in data["by_client"]], ["codex"])
        self.assertEqual([s["tokens"] for s in data["top_sessions"]], [650, 330])
        self.assertEqual([(f["rule_id"], f["savings_high"]) for f in data["top_findings"]], [("A.redundant_reads", 40)])
        self.assertEqual(sum(d["requests"] for d in data["daily"]), 2)
        self.assertEqual(data["unit"], "uncached_input+output")

    def test_overview_of_one_project(self):
        data = G.overview(self.db, self.pb.id)
        self.assertEqual((data["totals"]["sessions"], data["totals"]["uncached_input"]), (1, 300))
        self.assertEqual([m["model"] for m in data["by_model"]], ["model-y"])
        self.assertEqual(data["top_findings"], [])

    def test_false_positive_findings_leave_the_ranking(self):
        fid = self.rows("SELECT id FROM findings")[0]["id"]
        set_feedback(self.home, fid, "false-positive")
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET analysed_revision=-1")
        with analysis_api(**self.api):
            self.sync()
        self.assertEqual(G.overview(self.db)["top_findings"], [])

    def test_background_step_is_debounced_by_generation_and_interval(self):
        now = time.time_ns()
        self.assertEqual(self.aggs.step(now), ["overview", "tokens", "mcp", "patterns"])
        self.assertEqual(self.aggs.step(now + 3600 * S), [])            # * aucune nouvelle analyse publiee
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET analysed_revision=-1 WHERE project=?", (self.pb.id,))
        with analysis_api(**self.api):
            self.sync()
        self.assertEqual(self.aggs.step(now + 1 * S), [])                # * trop tot apres le dernier calcul
        self.assertEqual(self.aggs.step(now + 20 * S), ["overview", "tokens", "mcp"])
        self.assertEqual(self.aggs.step(now + 61 * S), ["patterns"])

    def test_idle_step_reads_only_dates_and_generations(self):
        # * Tour de fond (chaque seconde) sans nouvelle analyse : aucune donnee d'agregat relue ni decompressee.
        now = time.time_ns()
        self.aggs.step(now)
        with patch.object(self.aggs, "_cached", side_effect=AssertionError("donnees relues au repos")):
            self.assertEqual(self.aggs.step(now + 3600 * S), [])

    def test_cached_value_reports_staleness(self):
        first = self.aggs.get("overview")
        self.assertEqual((first["stale"], first["error"], first["data"]["totals"]["sessions"]), (False, None, 2))
        with self.db.connect() as conn:
            conn.execute("UPDATE meta SET value=value+1 WHERE key='analysis_generation'")
        again = self.aggs.get("overview")
        self.assertTrue(again["stale"])
        self.assertEqual(again["computed_ns"], first["computed_ns"])

    def test_project_scope_is_computed_on_demand_and_cached(self):
        one = self.aggs.get("overview", self.pa.id)
        self.assertEqual(one["data"]["totals"]["sessions"], 1)
        with patch.dict(G.COMPUTE, {"overview": lambda db, scope, since_ms=None: self.fail("recalcule")}):
            self.assertEqual(self.aggs.get("overview", self.pa.id)["computed_ns"], one["computed_ns"])
        self.assertEqual(self.aggs.get("overview")["data"]["totals"]["sessions"], 2)

    def test_scopes_no_longer_viewed_are_dropped_with_their_lock(self):
        self.aggs.get("overview", self.pa.id)
        self.aggs.get("overview", self.pb.id)
        now = time.time_ns()
        self.aggs.step(now)
        # * pa consultee recemment, pb plus depuis WANTED_TTL_S et calculee il y a plus de SCOPE_KEEP_S.
        with self.aggs.lock:
            self.aggs.wanted[("overview", self.pb.id)] -= G.WANTED_TTL_S + 1
        with self.db.connect() as conn:
            conn.execute("UPDATE aggregates SET computed_ns=? WHERE scope=?",
                         (now - int((G.SCOPE_KEEP_S + 1) * 1e9), self.pb.id))
        self.aggs.step(now)
        with self.db.connect() as conn:
            scopes = {r[0] for r in conn.execute("SELECT scope FROM aggregates")}
        self.assertIn(self.pa.id, scopes)
        self.assertNotIn(self.pb.id, scopes)
        self.assertIn(G.ALL, scopes)
        self.assertNotIn(("overview", self.pb.id), self.aggs.locks)
        self.assertIn(("overview", self.pa.id), self.aggs.locks)
        # * Une nouvelle visite la recalcule a la demande.
        self.assertEqual(self.aggs.get("overview", self.pb.id)["data"]["totals"]["sessions"], 1)

    def test_overview_counts_the_sessions_that_have_a_cost(self):
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET cost_usd=0.25 WHERE project=?", (self.pa.id,))
        t = G.overview(self.db)["totals"]
        self.assertEqual((t["sessions"], t["priced_sessions"], t["cost_usd"]), (2, 1, 0.25))

    def test_missing_analysis_api_gives_unavailable_sections(self):
        with analysis_api():
            for name in ("mcp", "patterns"):
                data = self.aggs.compute(name)
                payload = G.unpack(data["data"])
                self.assertEqual((payload["available"], payload["status"]), (False, "indisponible"))

    def test_mcp_ranking_merges_the_stored_rows(self):
        received = []

        def merge(rows):
            received.extend(rows)
            return {"servers": [{"server": "example"}], "tools": [], "advice": []}
        with analysis_api(**self.api, mcp_session_stats=lambda v: [{"server": "example", "tool": "lookup", "calls": 4}]):
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET analysed_revision=-1")
            self.sync()
        with analysis_api(merge_mcp_stats=merge):
            data = self.aggs.get("mcp")["data"]
        self.assertEqual((data["available"], data["servers"]), (True, [{"server": "example"}]))
        self.assertEqual([r["calls"] for r in received], [4, 4])

    def test_patterns_are_mined_from_the_stored_shapes(self):
        received = {}

        def mine(shapes, min_sessions=3):
            received.update(shapes=list(shapes), min_sessions=min_sessions)
            return [{"key": "p", "sessions": 2}]
        with analysis_api(**self.api, session_shapes=lambda v: {"client": v.client}):
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET analysed_revision=-1")
            self.sync()
        with analysis_api(mine_patterns=mine):
            data = self.aggs.get("patterns", self.pa.id)["data"]
        self.assertEqual(data["patterns"], [{"key": "p", "sessions": 2}])
        self.assertEqual((received["shapes"], received["min_sessions"]), ([{"client": "codex"}], 3))

    def test_failure_keeps_the_previous_value_and_never_raises(self):
        good = self.aggs.compute("overview")
        with patch.dict(G.COMPUTE, {"overview": lambda db, scope, since_ms=None: 1 / 0}):
            row = self.aggs.compute("overview")
        self.assertIn("ZeroDivisionError", row["error"])
        self.assertEqual(G.unpack(row["data"]), G.unpack(good["data"]))
        with self.assertRaises(KeyError):
            self.aggs.get("unknown")


if __name__ == "__main__":
    unittest.main()
