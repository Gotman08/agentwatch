"""API JSON v1 de la console : sessions, appels, Gantt, vues multi-sessions, brouillons, sante, flux et chat."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from agentwatch.console import aggregates as AG, api, maps, server as SV, storage, stream, worker as W
from agentwatch.console.aggregates import Aggregates
from agentwatch.console.server import Console, Server
from agentwatch.console.storage import encode, unpack
from tests.test_console_worker import S, WorkerFixture, analysis_api

TREE = {"id": "main", "label": "principal", "calls": 4, "children": [
    {"id": "sub", "label": "explorateur", "agent_type": "explore", "calls": 1, "children": []}]}
TOKENS = {"measured": True, "unit": "uncached_input+output",
          "totals": {"uncached_input": 800, "cached_input": 100, "cache_write": 5, "output": 60, "total": 860,
                     "cost_usd_est": 0.5},
          "by_family": [{"family": "mcp:example/lookup", "kind": "mcp", "calls": 4, "tokens_added": 300,
                         "tokens_reread": 900},
                        {"family": "messages", "kind": "messages", "calls": 0, "tokens_added": 50, "tokens_reread": 10}],
          "by_mcp_server": [{"server": "example", "calls": 4, "tokens_added": 300, "tokens_reread": 900,
                             "definitions": {"tokens_reread_est": 70}}],
          "by_tool": [{"tool": "mcp__example__lookup", "calls": 4, "tokens_added": 300, "tokens_reread": 900}],
          "by_model": [{"model": "model-x", "requests": 1, "uncached_input": 800, "cached_input": 100,
                        "cache_write": 5, "output": 60, "cost_usd_est": 0.5}],
          "by_agent": [{"agent_id": "main", "requests": 1, "uncached_input": 700, "output": 50},
                       {"agent_id": "a1", "agent_type": "explore", "requests": 1, "uncached_input": 60, "output": 5},
                       {"agent_id": "a2", "agent_type": "explore", "requests": 1, "uncached_input": 40, "output": 5}],
          "top_outputs": [{"key": "k1", "tool": "mcp__example__lookup", "label": "lookup", "tokens_added": 300,
                           "tokens_reread": 900, "later_requests": 3}],
          "cache": {"hit_ratio": 0.11}}
SAVINGS = {"kind": "estimate", "method": "test", "uncached_low": 30, "uncached_high": 400}


def full_api(**extra):
    # * Seule la session MCP (plusieurs appels) a un decompte mesure ; l'autre reste sans tokens.
    return analysis_api(token_breakdown=lambda view: TOKENS if len(view.calls) > 1 else {"measured": False},
                        session_timing=lambda view: {"span_ms": 9000, "lanes": [
        {"agent_id": "main", "label": "principal"}]}, agent_tree=lambda view: TREE,
        estimate_finding=lambda f, v: SAVINGS, **extra)


class ApiFixture(WorkerFixture):
    """Deux sessions analysees : `a` (4 appels MCP, un releve de requete, un signalement) et `b` (un appel)."""

    def setUp(self):
        super().setUp()
        self.mcp_session()
        self.put(session_id="other", cwd=str(self.b), project_dir=str(self.b), call_id="x", tool_name="Read",
                 tool_category="read", mcp_server=None, mcp_tool=None, received_time_ns=self.ns + 30 * S)
        with full_api():
            self.sync()
        self.sa = self.rows("SELECT id FROM sessions WHERE project=?", self.pa.id)[0]["id"]
        self.sb = self.rows("SELECT id FROM sessions WHERE project=?", self.pb.id)[0]["id"]


class SessionListTests(ApiFixture):
    def test_sessions_are_listed_most_recent_first_with_tokens_and_live_flag(self):
        page = api.sessions_page(self.db, {})
        self.assertEqual([i["id"] for i in page["items"]], [self.sb, self.sa])
        self.assertEqual((page["total"], page["cursor"], page["unit"]), (2, None, "uncached_input+output"))
        first = page["items"][1]
        self.assertEqual((first["tokens"], first["live"], first["calls"]), (860, False, 4))
        self.assertIsNone(page["items"][0]["tokens"])

    def test_filters_project_client_text_period_and_live(self):
        ids = lambda q: [i["id"] for i in api.sessions_page(self.db, q)["items"]]
        self.assertEqual(ids({"project": self.pa.id}), [self.sa])
        self.assertEqual(ids({"client": "claude-code"}), [])
        self.assertEqual(ids({"text": "b - oth"}), [self.sb])
        self.assertEqual(ids({"text": "model-x"}), [self.sa])
        self.assertEqual(ids({"text": "50%_"}), [])
        self.assertEqual(ids({"period": "today"}), [self.sb, self.sa] if time.localtime(self.ns / 1e9).tm_yday ==
                         time.localtime().tm_yday else [])
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET last_ns=? WHERE id=?", (time.time_ns() - 40 * 86400 * S, self.sb))
        self.assertEqual(ids({"period": "30d"}), [self.sa])
        self.assertEqual(ids({"period": "all"}), [self.sa, self.sb])
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET last_ns=? WHERE id=?", (time.time_ns(), self.sa))
        self.assertEqual(ids({"live": "1"}), [self.sa])
        self.assertEqual(ids({"live": "0"}), [self.sb])
        for bad in ({"period": "hier"}, {"live": "peut-etre"}, {"limit": "x"}, {"cursor": "sans-separateur"}):
            with self.assertRaises(ValueError):
                api.sessions_page(self.db, bad)

    def test_cursor_paging_is_stable_with_equal_timestamps(self):
        for n in range(5):
            self.put(session_id=f"s{n}", received_time_ns=self.ns + 90 * S)
        while self.reader.step()["read"]:
            pass
        seen, query = [], {"limit": "2"}
        while True:
            page = api.sessions_page(self.db, query)
            seen += [i["id"] for i in page["items"]]
            if not page["cursor"]:
                break
            query["cursor"] = page["cursor"]
        self.assertEqual(len(seen), 7)
        self.assertEqual(len(set(seen)), 7)


class SessionDetailTests(ApiFixture):
    def test_detail_has_summary_sections_tree_and_findings_with_savings(self):
        d = api.session_detail(self.db, self.sa)
        self.assertEqual((d["session"]["id"], d["session"]["calls"], d["unit"]), (self.sa, 4, "uncached_input+output"))
        self.assertEqual(d["tokens"]["totals"]["total"], 860)
        self.assertEqual((d["timing"]["span_ms"], d["agent_tree"]["children"][0]["id"]), (9000, "sub"))
        self.assertEqual([f["rule_id"] for f in d["findings"]], ["A.redundant_reads"])
        self.assertEqual((d["findings"][0]["savings"], d["findings"][0]["savings_high"]), (SAVINGS, 400))
        self.assertTrue(d["findings"][0]["brief"])
        self.assertEqual(d["sections"]["tokens"]["status"], "ok")
        self.assertEqual(d["scope"]["project"], self.pa.id)
        with self.assertRaises(KeyError):
            api.session_detail(self.db, "inconnue")

    def test_agent_tree_is_rebuilt_from_agents_when_the_api_is_absent(self):
        with analysis_api():
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET analysed_revision=-1")
            self.sync()
        d = api.session_detail(self.db, self.sa)
        self.assertEqual((d["agent_tree"]["id"], d["agent_tree"]["source"], d["tokens"]), ("main", "console", None))
        self.assertEqual(d["sections"]["agent_tree"]["status"], "indisponible")

    def test_session_without_sections_never_unpacks_its_report(self):
        # * Sections absentes (session publiee avant la table : remise en file par la signature d'analyse) : page
        #   sans tokens ni timing, et le rapport complet n'est jamais decompresse.
        with self.db.connect() as conn:
            conn.execute("DELETE FROM session_sections")
        with patch.object(api, "unpack", side_effect=AssertionError("rapport decompresse")):
            d = api.session_detail(self.db, self.sa)
        self.assertEqual((d["tokens"], d["timing"], d["session"]["id"]), (None, None, self.sa))
        self.assertFalse(hasattr(api, "_sections_from_report"))

    def test_full_finding_keeps_what_the_list_summary_cuts(self):
        scenarios = [{"id": n, "text": "x" * 100} for n in range(30)]
        fid = self.rows("SELECT id FROM findings WHERE session=?", self.sa)[0]["id"]
        with self.db.connect() as conn:
            full = unpack(conn.execute("SELECT data FROM finding_details WHERE id=?", (fid,)).fetchone()[0])
            full["replacement_analysis"] = {"scenarios": scenarios, "recommendation": "garder"}
            conn.execute("UPDATE finding_details SET data=? WHERE id=?", (__import__("zlib").compress(
                encode(full).encode()), fid))
        self.assertEqual(api.finding_detail(self.db, self.sa, fid)["replacement_analysis"]["scenarios"], scenarios)
        with self.assertRaises(KeyError):
            api.finding_detail(self.db, self.sa, "absent")
        with self.assertRaises(KeyError):
            api.finding_detail(self.db, "inconnue", fid)


class CallsAndLanesTests(ApiFixture):
    def test_calls_can_be_reread_by_id_within_their_session_only(self):
        ids = [c["id"] for c in api.session_calls(self.db, self.sa, {"fields": "lite"})["items"]]
        page = api.session_calls(self.db, self.sa, {"fields": "lite", "ids": ",".join(ids[1:3])})
        self.assertEqual(([c["id"] for c in page["items"]], page["total"]), (ids[1:3], 2))
        other = api.session_calls(self.db, self.sb, {"fields": "lite"})["items"][0]["id"]
        self.assertEqual(api.session_calls(self.db, self.sa, {"ids": other})["items"], [])
        many = ",".join([*ids, *("x%d" % n for n in range(api.MAX_IDS))])
        self.assertEqual(len(api.session_calls(self.db, self.sa, {"ids": many})["items"]), len(ids))

    def test_calls_are_chronological_filtered_and_paged(self):
        page = api.session_calls(self.db, self.sa, {})
        starts = [c["start_ns"] for c in page["items"]]
        self.assertEqual((page["total"], starts), (4, sorted(starts)))
        self.assertEqual(api.session_calls(self.db, self.sa, {"order": "desc"})["items"][0]["start_ns"], starts[-1])
        self.assertEqual(api.session_calls(self.db, self.sa, {"mcp": "example", "status": "success"})["total"], 4)
        self.assertEqual(api.session_calls(self.db, self.sa, {"status": "failure"})["total"], 0)
        self.assertEqual(api.session_calls(self.db, self.sa, {"agent": "main", "tool": "mcp__example__lookup"})["total"], 4)
        self.assertEqual(api.session_calls(self.db, self.sa, {"text": "lookup"})["total"], 4)
        # * Fenetre : appels qui la chevauchent (le 2e appel couvre [ns+2s, ns+2.5s]).
        window = {"since_ns": str(self.ns + 2 * S + S // 4), "until_ns": str(self.ns + 3 * S)}
        self.assertEqual([c["call_id"] for c in api.session_calls(self.db, self.sa, window)["items"]], ["c1"])
        seen, query = [], {"limit": "3"}
        while True:
            page = api.session_calls(self.db, self.sa, query)
            seen += [c["call_id"] for c in page["items"]]
            if not page["cursor"]:
                break
            query["cursor"] = page["cursor"]
        self.assertEqual(seen, ["c0", "c1", "c2", "c3"])
        with self.assertRaises(KeyError):
            api.session_calls(self.db, "inconnue", {})

    def test_lite_calls_keep_table_fields_and_facets_count_filter_values(self):
        page = api.session_calls(self.db, self.sa, {"fields": "lite", "facets": "1", "limit": "2"})
        item = page["items"][0]
        self.assertEqual(set(item), {*api.CALL_LITE, "error_summary", "at_ms", "id"})
        self.assertNotIn("params", item)
        self.assertEqual((page["total"], len(page["items"]), page["cursor"] is not None), (4, 2, True))
        rest = api.session_calls(self.db, self.sa, {"fields": "lite", "limit": "5", "cursor": page["cursor"]})
        self.assertEqual(len(rest["items"]), 2)
        self.assertNotIn("facets", rest)
        facets = page["facets"]
        self.assertEqual(set(facets), {name for name, _ in api.FACETS})
        self.assertEqual(facets["mcp"], [["example", 4]])
        self.assertEqual(facets["agents"], [["main", 4]])
        long = api.lite_call({"label": "x" * 1000, "error_summary": "e" * 1000}, 5, "cid")
        self.assertEqual((len(long["label"]), len(long["error_summary"]), long["id"], long["at_ms"]),
                         (api.LITE_TEXT + 3, api.LITE_TEXT, "cid", 5))

    def test_call_detail_is_found_by_id_or_by_gantt_key_inside_its_session_only(self):
        item = api.session_calls(self.db, self.sa, {"fields": "lite", "limit": "1"})["items"][0]
        by_id = api.call_detail(self.db, self.sa, item["id"])
        by_key = api.call_detail(self.db, self.sa, item["key"])
        self.assertEqual(by_id["call"]["id"], item["id"])
        self.assertEqual(by_key["call"]["id"], item["id"])
        self.assertEqual(by_id["project"], self.pa.id)
        self.assertIsInstance(by_id["events"], list)
        for sid, ref in ((self.sb, item["id"]), (self.sb, item["key"]), (self.sa, "absent")):
            with self.assertRaises(KeyError):
                api.call_detail(self.db, sid, ref)
        with self.assertRaises(KeyError):
            api.call_detail(self.db, "inconnue", item["id"])

    def test_lanes_fall_back_to_console_calls_and_requests(self):
        d = api.session_lanes(self.db, self.sa, {})
        kinds = [i["kind"] for i in d["items"]]
        self.assertEqual(kinds, ["call", "call", "call", "call", "request"])
        self.assertEqual((d["items"][0]["start_ns"], d["items"][0]["end_ns"]), (self.ns, self.ns + S // 2))
        self.assertEqual(d["source"]["status"], "indisponible")
        self.assertIn("fallback", d["source"])
        self.assertEqual((d["bounds"], d["intervals"]), ([self.ns, self.ns + 9 * S], 5))
        self.assertEqual(d["lanes"], [{"agent_id": "main", "label": "principal"}])
        window = api.session_lanes(self.db, self.sa, {"since_ns": str(self.ns + 2 * S + S // 4),
                                                       "until_ns": str(self.ns + 4 * S)})
        self.assertEqual([i["start_ns"] for i in window["items"]], [self.ns + 2 * S, self.ns + 4 * S])
        first = api.session_lanes(self.db, self.sa, {"limit": "2"})
        rest = api.session_lanes(self.db, self.sa, {"limit": "10", "cursor": first["cursor"]})
        self.assertTrue(first["truncated"])
        self.assertEqual(len(first["items"]) + len(rest["items"]), 5)

    def test_lanes_come_from_lane_intervals_when_available(self):
        items = [{"kind": "call", "key": "k", "agent_id": None, "start_ns": 10, "end_ns": 20, "tool": "Read"},
                 {"kind": "request", "agent_id": "sub", "start_ns": 15, "end_ns": 40, "model": "m"},
                 {"kind": "request", "agent_id": "sub", "start_ns": 15, "end_ns": 40, "model": "m"}]
        with full_api(lane_intervals=lambda view: items):
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET analysed_revision=-1 WHERE id=?", (self.sa,))
            self.sync()
        d = api.session_lanes(self.db, self.sa, {})
        self.assertEqual([i["start_ns"] for i in d["items"]], [10, 15, 15])
        self.assertEqual(d["source"]["status"], "ok")
        self.assertEqual(len({r["id"] for r in self.rows("SELECT id FROM lanes WHERE session=?", self.sa)}), 3)

    def test_lanes_keep_only_the_fields_the_gantt_draws(self):
        # * Session de 20 000 intervalles : les details (identifiant de reponse, source de duree...) doublaient le
        #   volume et le decodage ; ils restent dans le detail de l'appel.
        items = [{"kind": "call", "key": "k", "agent_id": "main", "start_ns": 10, "end_ns": 20, "tool": "Read",
                  "category": "read", "status": "success", "tokens": 5, "output_bytes": None,
                  "duration_source": "hook", "basis": "x", "bucket": 3},
                 {"kind": "request", "agent_id": "main", "start_ns": 15, "end_ns": 40, "model": "m", "input": 9,
                  "output": 2, "start_known": True, "response_id": "req_1", "latency_ms": 25}]
        with full_api(lane_intervals=lambda view: items):
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET analysed_revision=-1 WHERE id=?", (self.sa,))
            self.sync()
        call, request = api.session_lanes(self.db, self.sa, {})["items"]
        # * `id` : cle stable de l'intervalle, pour fusionner la relecture partielle d'une session en direct.
        self.assertEqual(call, {"kind": "call", "key": "k", "agent_id": "main", "start_ns": 10, "end_ns": 20,
                                "tool": "Read", "category": "read", "status": "success", "tokens": 5, "id": "c:k"})
        self.assertEqual(request, {"kind": "request", "agent_id": "main", "start_ns": 15, "end_ns": 40, "model": "m",
                                   "input": 9, "output": 2, "start_known": True, "id": "r:main:15:40"})
        partial = api.session_lanes(self.db, self.sa, {"since_ns": "30"})
        self.assertEqual(([i["id"] for i in partial["items"]], partial["intervals"]), (["r:main:15:40"], 2))


class MultiSessionTests(ApiFixture):
    def test_tokens_view_sums_the_breakdown_rows_of_the_sessions(self):
        d = api.aggregate(Aggregates(self.db), "tokens", {})["data"]
        self.assertEqual((d["totals"]["sessions"], d["totals"]["unit_tokens"], d["totals"]["cost_usd"]), (2, 860, 0.5))
        self.assertEqual([(r["key"], r["tokens_reread"]) for r in d["by_family"]],
                         [("mcp:example/lookup", 900), ("messages", 10)])
        self.assertEqual((d["by_mcp_server"][0]["key"], d["by_mcp_server"][0]["definitions_reread_est"]), ("example", 70))
        self.assertEqual({r["key"]: (r["uncached_input"], r["requests"]) for r in d["by_agent"]},
                         {"main": (700, 1), "explore": (100, 2)})
        self.assertEqual(d["by_model"][0]["key"], "model-x")
        self.assertEqual((d["top_outputs"][0]["key"], d["top_outputs"][0]["later_requests"]), ("k1", 3))
        self.assertEqual(d["top_sessions"][0]["id"], self.sa)

    def test_sessions_can_be_fetched_by_id_for_live_updates(self):
        page = api.sessions_page(self.db, {"ids": f"{self.sb},absent"})
        self.assertEqual([s["id"] for s in page["items"]], [self.sb])
        both = api.sessions_page(self.db, {"ids": f"{self.sa},{self.sb}", "project": self.pa.id})
        self.assertEqual([s["id"] for s in both["items"]], [self.sa], "the other filters still apply")
        many = ",".join(f"x{i}" for i in range(500)) + f",{self.sa}"
        self.assertEqual(api.sessions_page(self.db, {"ids": many})["items"], [], "at most MAX_IDS ids are read")

    def test_tokens_view_sums_cache_rebuilds_per_session(self):
        cache = {"hit_ratio": 0.9, "requests": 12, "rebuilds_total": 2, "rebuild_write_tokens": 3000,
                 "rebuild_extra_cost_usd_est": 0.25, "basis": "test"}
        with analysis_api(token_breakdown=lambda view: {**TOKENS, "cache": cache} if len(view.calls) > 1
                          else {"measured": False}, agent_tree=lambda view: TREE,
                          estimate_finding=lambda f, v: SAVINGS):
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET analysed_revision=-1")
            self.sync()
        row = self.rows("SELECT key,calls,requests,cache_write,cost_usd,data FROM token_rows WHERE dim='cache'")
        self.assertEqual([(r["key"], r["calls"], r["requests"], r["cache_write"], r["cost_usd"]) for r in row],
                         [("rebuilds", 2, 12, 3000, 0.25)])
        self.assertEqual(json.loads(row[0]["data"])["hit_ratio"], 0.9)
        d = api.aggregate(Aggregates(self.db), "tokens", {})["data"]["cache"]
        self.assertEqual((d["sessions"], d["rebuilds"], d["rebuild_write_tokens"], d["rebuild_extra_cost_usd_est"]),
                         (1, 2, 3000, 0.25))
        self.assertEqual([(s["id"], s["rebuilds"], s["hit_ratio"]) for s in d["top_sessions"]], [(self.sa, 2, 0.9)])
        self.assertEqual(d["hit_ratio"], round(100 / 900, 4))
        self.assertIn("Reconstruction", d["method"])

    def test_period_and_project_scope_the_views(self):
        aggs = Aggregates(self.db)
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET last_ns=? WHERE id=?", (time.time_ns() - 40 * 86400 * S, self.sa))
            conn.execute("UPDATE sessions SET last_ns=? WHERE id=?", (time.time_ns(), self.sb))
        recent = api.aggregate(aggs, "overview", {"period": "7d"})
        self.assertEqual((recent["scope"], recent["data"]["totals"]["sessions"]), ("*|7d", 1))
        self.assertEqual(recent["data"]["period"], "7d")
        self.assertEqual(api.aggregate(aggs, "tokens", {"period": "30d"})["data"]["by_family"], [])
        self.assertEqual(api.aggregate(aggs, "overview", {"project": self.pa.id})["data"]["totals"]["sessions"], 1)
        with self.assertRaises(ValueError):
            api.aggregate(aggs, "overview", {"period": "1an"})

    def test_mcp_view_is_the_merged_ranking_or_else_the_observed_measures(self):
        with analysis_api():
            absent = api.aggregate(Aggregates(self.db), "mcp", {})["data"]
        self.assertFalse(absent["available"])
        self.assertEqual((absent["observed"]["total"]["calls"], absent["observed"]["servers"][0]["mcp"]), (4, "example"))
        merged = {"servers": [{"server": "example"}], "tools": [], "advice": [{"server": "example", "text_fr": "x"}]}
        seen = []
        with analysis_api(merge_mcp_stats=lambda rows: seen.extend(rows) or merged):
            data = Aggregates(self.db).compute("mcp", "*|30d")
        data = unpack(data["data"])
        self.assertEqual((data["available"], data["advice"], "observed" in data), (True, merged["advice"], False))
        self.assertEqual(len(seen), len(self.rows("SELECT session FROM mcp_stats")))


class DraftTests(ApiFixture):
    def setUp(self):
        super().setUp()
        self.pattern = {"key": "lire/puis:ecrire", "kind": "chain", "sessions": 3}
        with analysis_api(mine_patterns=lambda shapes, min_sessions=3: [self.pattern]):
            self.listed = api.repetitions(Aggregates(self.db), self.home, {"period": "30d"})

    def draft(self, folder: Path) -> list[str]:
        folder.joinpath("SKILL.md").write_text("# brouillon", "utf-8")
        return [str(folder / "SKILL.md")]

    def test_draft_is_written_under_the_exports_folder_and_listed(self):
        self.assertEqual(self.listed["data"]["patterns"][0]["drafts"], [])
        with analysis_api(draft=lambda pattern, out: self.draft(Path(out))):
            result = api.draft_pattern(self.db, self.home, self.pattern["key"], {"period": "30d"})
        folder = Path(result["dir"])
        self.assertTrue(folder.is_relative_to(self.home / "exports" / "proposals"))
        self.assertEqual(result["paths"], [str(folder / "SKILL.md")])
        self.assertNotIn("/", folder.name.replace("lire-puis-ecrire", ""))
        with analysis_api(mine_patterns=lambda shapes, min_sessions=3: [self.pattern]):
            listed = api.repetitions(Aggregates(self.db), self.home, {"period": "30d"})
        self.assertEqual(listed["data"]["patterns"][0]["drafts"], result["paths"])

    def test_drafts_written_in_a_fresh_subfolder_are_listed(self):
        def nested(pattern, out):
            target = Path(out) / "suite-lire"
            target.mkdir()
            (target / "SKILL.md").write_text("# brouillon", "utf-8")
            (target / "mcp_tool.json").write_text("{}", "utf-8")
            return [str(target / "SKILL.md"), str(target / "mcp_tool.json")]
        with analysis_api(draft=nested):
            result = api.draft_pattern(self.db, self.home, self.pattern["key"], {"period": "30d"})
        with analysis_api(mine_patterns=lambda shapes, min_sessions=3: [self.pattern]):
            listed = api.repetitions(Aggregates(self.db), self.home, {"period": "30d"})
        self.assertEqual(listed["data"]["patterns"][0]["drafts"], sorted(result["paths"]))

    def test_unknown_pattern_missing_api_and_escaping_paths_are_refused(self):
        with analysis_api(draft=lambda pattern, out: []):
            with self.assertRaises(KeyError):
                api.draft_pattern(self.db, self.home, "absent", {})
        with analysis_api():
            with self.assertRaises(api.Unavailable):
                api.draft_pattern(self.db, self.home, self.pattern["key"], {})
        outside = self.root / "dehors.md"
        with analysis_api(draft=lambda pattern, out: [str(outside)]):
            with self.assertRaises(ValueError):
                api.draft_pattern(self.db, self.home, self.pattern["key"], {})


class HttpApiTests(ApiFixture):
    def setUp(self):
        super().setUp()
        self.app = Console(self.home)
        self.app.heartbeat_s = 0.2
        self.server = Server(self.app, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port
        import http.cookiejar
        import urllib.request
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.open(f"http://127.0.0.1:{self.port}/").read()
        self.csrf = json.load(self.opener.open(f"http://127.0.0.1:{self.port}/api/bootstrap"))["csrf"]
        self.cookie = "agentwatch=" + self.server.cookie

    def tearDown(self):
        self.app.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        super().tearDown()

    def get(self, path):
        with self.opener.open(f"http://127.0.0.1:{self.port}{path}") as response:
            return json.load(response)

    def post(self, path, data, status=None):
        import urllib.request
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=encode(data).encode(),
                                         headers={"Content-Type": "application/json", "X-AgentWatch-CSRF": self.csrf})
        try:
            with self.opener.open(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def status(self, path):
        try:
            with self.opener.open(f"http://127.0.0.1:{self.port}{path}") as response:
                return response.status
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code

    def test_routes_answer_and_unknown_session_is_404(self):
        self.assertEqual(self.get("/api/sessions?limit=1")["total"], 2)
        self.assertEqual(self.get(f"/api/sessions/{self.sa}")["session"]["id"], self.sa)
        self.assertIn(self.sa, self.app.worker.focused)
        self.assertEqual(self.get(f"/api/sessions/{self.sa}/calls?limit=2")["total"], 4)
        self.assertEqual(self.get(f"/api/sessions/{self.sa}/lanes?limit=10")["intervals"], 5)
        fid = self.rows("SELECT id FROM findings WHERE session=?", self.sa)[0]["id"]
        self.assertEqual(self.get(f"/api/sessions/{self.sa}/findings/{fid}")["finding_id"], fid)
        for name in ("overview", "tokens", "mcp", "repetitions"):
            self.assertEqual(self.get(f"/api/{name}?period=7d")["scope"], "*|7d")
        self.assertEqual(self.status("/api/sessions/inconnue"), 404)
        self.assertEqual(self.status("/api/overview?period=hier"), 400)
        self.assertEqual(self.status("/api/sessions/x/autre"), 404)

    def test_read_routes_need_the_local_session_cookie(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        for path in ("/api/sessions", "/api/stream", "/api/tokens", "/api/csrf"):
            connection.request("GET", path)
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 403, path)
        connection.close()

    def test_csrf_route_gives_the_token_alone_for_agentwatch_stop(self):
        self.assertEqual(self.get("/api/csrf"), {"csrf": self.csrf})

    def test_draft_route_needs_csrf_and_reports_missing_api(self):
        import urllib.request
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/repetitions/k/draft", data=b"{}",
                                         headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as exc:
            self.opener.open(request)
        exc.exception.close()
        self.assertEqual(exc.exception.code, 403)
        with analysis_api():
            status, body = self.post("/api/repetitions/k%2Fx/draft", {})
        self.assertEqual(status, 503)
        self.assertIn("indisponible", body["error"])

    def test_health_reports_store_database_aggregates_and_stream(self):
        d = self.get("/api/health?refresh=1")
        self.assertEqual((d["store"]["sessions"], d["store"]["files"] > 0, d["store"]["bytes"] > 0), (2, True, True))
        self.assertGreater(d["console_db"]["bytes"], 0)
        self.assertEqual(d["stream"], {"clients": 0, "heartbeat_s": 0.2})
        for key in ("reader", "analysis", "collector", "embedded_collector", "collection", "aggregates"):
            self.assertIn(key, d)
        # * La liste des projets vient de /api/projects (65 Ko sur le vrai store) : la sante ne la repete plus.
        self.assertNotIn("projects", d)

    def test_health_and_bootstrap_report_versions_and_present_analysis_apis(self):
        from agentwatch import __version__
        d = self.get("/api/health")
        v = d["versions"]
        self.assertEqual((v["agentwatch"], v["console_worker"], v["console_schema"]),
                         (__version__, W.WORKER_VERSION, storage.SCHEMA_VERSION))
        self.assertIn("agentwatch.reports.tokens.token_breakdown", v["apis"])
        self.assertTrue(all(isinstance(ok, bool) for ok in v["apis"].values()))
        self.assertEqual(d["live_window_s"], self.app.live_window_s)
        boot = self.get("/api/bootstrap")
        self.assertEqual((boot["version"], boot["live_window_s"]), (__version__, self.app.live_window_s))

    def test_call_detail_and_lite_routes_answer(self):
        page = self.get(f"/api/sessions/{self.sa}/calls?fields=lite&facets=1&limit=1")
        self.assertIn("facets", page)
        key = page["items"][0]["key"]
        self.assertEqual(self.get(f"/api/sessions/{self.sa}/calls/{key}")["call"]["id"], page["items"][0]["id"])
        listed = self.get(f"/api/sessions?ids={self.sa}")
        self.assertEqual([s["id"] for s in listed["items"]], [self.sa])

    def test_map_availability_route_explains_a_refusal(self):
        d = self.get(f"/api/map?project={self.pa.id}")
        self.assertFalse(d["writes_into_project"])
        self.assertEqual(d["root"], str(self.a.resolve()))
        self.assertEqual(self.get("/api/map?project=sans-projet")["available"], False)
        self.assertEqual(self.status("/api/map?project=inconnu"), 404)

    def test_session_context_and_chat_resolve_the_project(self):
        status, ctx = self.post("/api/context", {"session": self.sa, "budget_chars": 60000})
        self.assertEqual(status, 200)
        bundle = ctx["bundle"]
        self.assertEqual((bundle["project"]["id"], bundle["selection"]["session"]), (self.pa.id, self.sa))
        self.assertEqual(bundle["sections"]["session"]["session"]["id"], self.sa)
        self.assertEqual(self.post("/api/context", {})[0], 400)
        self.assertEqual(self.post("/api/context", {"session": "inconnue"})[0], 404)
        self.assertEqual(self.post("/api/context", {"project": self.pb.id, "session": self.sa,
                                                    "sections": ["session"]})[1]["bundle"]["project"]["id"], self.pa.id)
        with patch("agentwatch.console.chat.shutil.which", return_value="missing.exe"):
            status, started = self.post("/api/chat", {"context_id": ctx["id"], "message": "question"})
            self.assertEqual(status, 202)
            self.app.chat.jobs[started["message"]]["thread"].join(5)
        self.assertEqual(self.pa.conversation(started["conversation"])[0]["content"], "question")
        self.assertEqual(self.post("/api/chat", {"context_id": "absent", "message": "q"})[0], 400)

    def test_session_context_refuses_a_session_of_another_project(self):
        from agentwatch.console import chat
        with self.assertRaises(KeyError):
            chat.prepare_context(self.pb, {"session": self.sa, "sections": ["session"]})

    def read_events(self, response, count, timeout=5.0):
        events, deadline, buffer = [], time.monotonic() + timeout, b""
        while len(events) < count and time.monotonic() < deadline:
            line = response.fp.readline()
            if not line:
                break
            buffer += line
            if line == b"\n":
                block = buffer.decode()
                buffer = b""
                if block.startswith("retry: "):
                    continue
                kind = next((l[7:] for l in block.splitlines() if l.startswith("event: ")), None)
                data = next((l[6:] for l in block.splitlines() if l.startswith("data: ")), None)
                events.append((kind or "comment", json.loads(data) if data else block.strip()))
        return events

    def test_stream_sends_hello_session_updates_heartbeats_and_ends_at_shutdown(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/api/stream", headers={"Cookie": self.cookie})
        response = connection.getresponse()
        self.assertEqual((response.status, response.getheader("Content-Type")),
                         (200, "text/event-stream; charset=utf-8"))
        hello = self.read_events(response, 1)
        self.assertEqual(hello[0][0], "hello")
        self.assertEqual(hello[0][1]["heartbeat_s"], 0.2)
        self.assertEqual(self.app.bus.clients(), 1)
        self.put(call_id="late", received_time_ns=self.ns + 20 * S)
        while self.reader.step()["read"]:
            pass
        self.app.publish_events()
        # * Les sessions analysees juste avant l'ouverture arrivent aussi (fenetre de recouvrement) : on cherche la
        #   mise a jour de `a`, en attente d'analyse, puis un battement.
        events = []
        while not any(k == "session" and d["id"] == self.sa and d["pending"] for k, d in events) or                 not any(k == "comment" for k, _ in events):
            batch = self.read_events(response, 1)
            self.assertTrue(batch, events)
            events += batch
        self.assertTrue(all(d.startswith(": battement") for k, d in events if k == "comment"))
        self.app.bus.close()
        self.assertEqual(response.fp.read(), b"")
        connection.close()

    def test_stream_clients_are_bounded(self):
        self.app.bus.max_clients = 0
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("GET", "/api/stream", headers={"Cookie": self.cookie})
        response = connection.getresponse()
        response.read()
        self.assertEqual(response.status, 503)
        connection.close()


class RunConsoleTests(WorkerFixture):
    def busy_port(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        SV.exclusive_bind(sock)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock.getsockname()[1]

    def test_busy_port_is_refused_with_a_french_message_and_the_next_free_port(self):
        port = self.busy_port()
        with self.assertRaises(OSError):
            Server(None, port)
        self.assertFalse(SV.port_free(port), "un port ecoute reste occupe, SO_REUSEADDR compris")
        if os.name != "nt":
            # * macOS : la liaison de la sonde reussit a cote d'un programme a l'ecoute sur toutes les adresses ;
            #   c'est la connexion acceptee qui dit le port occupe.
            with patch.object(socket.socket, "bind", lambda *_a, **_k: None):
                self.assertFalse(SV.port_free(port))
        with patch("builtins.print") as printed:
            code = SV.run_console(self.home, port=port, open_browser=False, with_collector=False)
        message = printed.call_args[0][0]
        self.assertEqual(code, 2)
        self.assertIn(f"Le port {port} n'est pas disponible", message)
        free = SV.next_free_port(port)
        self.assertIn(f"--port {free}", message)
        self.assertTrue(SV.port_free(free))
        self.assertFalse((self.home / "console" / "console.sqlite3-wal").exists() and False)

    def test_console_runs_and_stops_cleanly_on_shutdown(self):
        port = SV.next_free_port(20000)
        result = {}
        thread = threading.Thread(target=lambda: result.update(code=SV.run_console(
            self.home, port=port, open_browser=False, with_collector=False)))
        with patch("builtins.print"):
            thread.start()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not SV.running_console(port):
                time.sleep(0.05)
            self.assertEqual(SV.running_console(port)["port"], port)
            # * Seconde console sur le meme dossier : la premiere est reconnue, rien n'est relance.
            with patch.object(SV, "_open") as opened:
                self.assertEqual(SV.run_console(self.home, port=port, open_browser=True, with_collector=False), 0)
            opened.assert_called_once()
            import http.cookiejar
            import urllib.request
            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
            opener.open(f"http://127.0.0.1:{port}/").read()
            csrf = json.load(opener.open(f"http://127.0.0.1:{port}/api/bootstrap"))["csrf"]
            opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", headers={
                "Content-Type": "application/json", "X-AgentWatch-CSRF": csrf})).read()
            thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["code"], 0)
        self.assertTrue(SV.port_free(port))


    def test_agentwatch_stop_finds_the_console_of_this_folder_and_stops_it(self):
        import io
        from contextlib import redirect_stdout
        from agentwatch import cli
        port = SV.next_free_port(21000)
        result = {}
        thread = threading.Thread(target=lambda: result.update(code=SV.run_console(
            self.home, port=port, open_browser=False, with_collector=False)))
        with patch("builtins.print"):
            thread.start()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not SV.running_console(port):
                time.sleep(0.05)
        # * Adresse enregistree au demarrage : `stop` la retrouve sans --port.
        self.assertEqual(SV.read_instance(self.home)["port"], port)
        self.assertEqual(SV.find_console(self.home)["port"], port)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.home), "stop"]), 0)
        thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["code"], 0)
        self.assertIn(f"console arretee (http://127.0.0.1:{port}/)", out.getvalue())
        self.assertIsNone(SV.read_instance(self.home), "adresse retiree a l'arret")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--home", str(self.home), "stop", "--port", str(port)]), 0)
        self.assertIn("rien a arreter", out.getvalue())


class StoredPartsTests(ApiFixture):
    def test_list_summary_of_a_finding_cuts_heavy_parts_and_keeps_counts(self):
        item = {"rule_id": "r", "replacement_analysis": {"scenarios": [1, 2, 3], "recommendation": "x"},
                "calls": list(range(25)), "blob": "x" * (W.BRIEF_VALUE_BYTES + 10)}
        brief = W.brief_finding(item)
        self.assertEqual(brief["replacement_analysis"], {"recommendation": "x", "scenarios_count": 3})
        self.assertEqual((len(brief["calls"]), brief["calls_total"]), (W.BRIEF_LIST, 25))
        self.assertEqual(brief["blob"]["omitted"], True)
        self.assertTrue(brief["brief"])
        self.assertEqual(len(item["calls"]), 25)

    def test_lane_ids_are_stable_and_unique(self):
        items = [{"kind": "call", "key": "k1", "start_ns": 1, "end_ns": 2},
                 {"kind": "request", "agent_id": "sub", "start_ns": 3, "end_ns": 4},
                 {"kind": "request", "agent_id": "sub", "start_ns": 3, "end_ns": 4},
                 {"kind": "call", "start_ns": None, "end_ns": None}, {"kind": "idle", "end_ns": 9}]
        rows = W.lane_rows("s", items)
        self.assertEqual([r[1] for r in rows], ["c:k1", "r:sub:3:4", "r:sub:3:4#2", "i:main:None:9"])
        self.assertEqual(rows[3][2], 9)
        self.assertEqual(W.lane_rows("s", items), rows)

    def test_token_rows_are_summed_per_key_and_agents_grouped_by_type(self):
        rows = {(r[1], r[2]): r for r in W.token_dimension_rows("s", TOKENS)}
        # * Colonnes : session, dim, cle, calls, requests, tokens_added, tokens_reread, uncached_input, ...
        self.assertEqual(rows[("agent", "explore")][3:8], (None, 2, None, None, 100))
        self.assertEqual(rows[("agent", "main")][7], 700)
        self.assertEqual(rows[("family", "mcp:example/lookup")][5:7], (300, 900))
        self.assertEqual(rows[("output", "k1")][6], 900)
        self.assertEqual(W.token_dimension_rows("s", {"measured": False}), [])
        self.assertEqual(W.token_dimension_rows("s", None), [])

    def test_publish_fills_the_v2_tables_and_dropping_a_session_cleans_them(self):
        tables = ("lanes", "token_rows", "session_sections", "finding_details")
        count = lambda table: self.rows(f"SELECT COUNT(*) AS n FROM {table} WHERE session=?", self.sa)[0]["n"]
        self.assertTrue(all(count(t) for t in tables), {t: count(t) for t in tables})
        with self.db.connect() as conn:
            storage.drop_sessions(conn, [self.sa])
        self.assertEqual([count(t) for t in tables], [0, 0, 0, 0])

    def test_a_version_1_database_is_migrated_in_place(self):
        folder = self.root / "v1" / "console"
        folder.mkdir(parents=True)
        conn = sqlite3.connect(folder / "console.sqlite3")
        conn.executescript("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);" + storage.MIGRATIONS[0][1] +
                           "INSERT INTO meta VALUES('schema_version','1');")
        conn.close()
        db = storage.ConsoleDB(folder)
        self.assertEqual(db.meta("schema_version"), str(storage.SCHEMA_VERSION))
        with db.connect() as conn:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertTrue({"lanes", "token_rows", "session_sections", "finding_details", "sessions_client"} <= names)
        self.assertEqual(db.migrate(), storage.SCHEMA_VERSION)


class PeriodTests(ApiFixture):
    def test_period_starts(self):
        now = int(time.time() * 1000)
        self.assertIsNone(AG.period_start_ms("all", now))
        self.assertIsNone(AG.period_start_ms(None, now))
        self.assertEqual(AG.period_start_ms("7d", now), now - 7 * AG.DAY_MS)
        midnight = AG.period_start_ms("today", now)
        self.assertTrue(now - AG.DAY_MS < midnight <= now)
        self.assertEqual(time.localtime(midnight / 1000)[3:6], (0, 0, 0))
        with self.assertRaises(ValueError):
            AG.period_start_ms("hier", now)

    def test_scope_keys_round_trip(self):
        for project, period, key in ((None, None, "*"), ("p", "all", "p"), (None, "7d", "*|7d"), ("p", "today", "p|today")):
            self.assertEqual(AG.scope_key(project, period), key)
            self.assertEqual(AG.parse_scope(key), (project, period or "all"))
        with self.assertRaises(ValueError):
            AG.scope_key("p", "1an")

    def test_sliding_windows_are_refreshed_in_background_while_they_are_viewed(self):
        aggs = Aggregates(self.db)
        aggs.step()
        first = aggs.get("overview", "*|7d")
        self.assertFalse(first["stale"])
        later = time.time_ns() + int(AG.PERIOD_MAX_AGE_S * 1e9) + S
        self.assertEqual(aggs.step(later), ["overview:*|7d"])
        self.assertEqual(aggs.step(time.time_ns()), [])
        with patch.object(AG, "WANTED_TTL_S", 0):
            self.assertEqual(aggs.step(later), [])
        row = {"computed_ns": time.time_ns(), "generation": self.db.generation()}
        self.assertFalse(aggs.stale(row, "overview", self.db.generation(), later))
        self.assertTrue(aggs.stale(row, "overview", self.db.generation(), later, "*|today"))


class StreamUnitTests(ApiFixture):
    def test_a_slow_client_loses_events_without_blocking_and_is_told_to_resync(self):
        bus = stream.EventBus(max_clients=1, queue_size=2)
        sub = bus.subscribe()
        with self.assertRaises(stream.TooManyClients):
            bus.subscribe()
        for n in range(3):
            bus.publish("session", {"n": n})
        self.assertTrue(sub.lost)
        # * File pleine a l'arret : le plus ancien evenement cede sa place au signal de fin.
        bus.close()
        self.assertEqual(sub.get(0.01), ("session", {"n": 1}))
        self.assertIs(sub.get(0.01), stream.CLOSED)
        with self.assertRaises(stream.TooManyClients):
            bus.subscribe()
        self.assertEqual(stream.frame("x", {"a": 1}), b'event: x\ndata: {"a":1}\n\n')

    def test_session_watch_reports_each_new_state_once(self):
        watch = stream.SessionWatch(self.db)
        self.assertEqual({r["id"] for r in watch.changes()}, {self.sa, self.sb})
        self.assertEqual(watch.changes(), [])
        self.put(call_id="late", received_time_ns=self.ns + 20 * S)
        while self.reader.step()["read"]:
            pass
        changed = watch.changes()
        self.assertEqual([(r["id"], r["pending"]) for r in changed], [(self.sa, True)])
        with full_api():
            self.sync()
        self.assertEqual([(r["id"], r["pending"]) for r in watch.changes()], [(self.sa, False)])
        # * Recalculer : meme revision republiee entre deux passages du flux (analyse de moins d'une seconde), seule
        #   la date d'analyse change ; la page doit quand meme etre prevenue.
        with self.db.connect() as conn:
            storage.request_reanalysis(conn, [self.sa], now=True)
        with full_api():
            self.sync()
        republished = watch.changes()
        self.assertEqual([(r["id"], r["pending"]) for r in republished], [(self.sa, False)])
        self.assertGreater(republished[0]["analysed_ns"], 0)
        bus = stream.EventBus()
        sub = bus.subscribe()
        watch.seen.clear()
        with patch.object(stream, "MAX_SESSION_EVENTS", 1):
            self.assertEqual(watch.publish(bus), 2)
        kind, data = sub.get(0.01)
        self.assertEqual((kind, data["count"], len(data["ids"])), ("sessions", 2, 1))

    def test_reader_wakes_the_analysis_and_the_stream_only_when_it_inserts(self):
        # * Latence evenement -> interface : la lecture d'une observation reveille aussitot l'analyse et le flux au
        #   lieu d'attendre leur prochain tour ; un passage a vide ne reveille personne.
        app = Console(self.home)
        self.addCleanup(app.stop)
        app.closed.wait = lambda timeout: app.closed.set()      # * un seul tour de la boucle de lecture
        self.put(call_id="late", received_time_ns=self.ns + 20 * S)
        app._read()
        self.assertTrue(app.read_wake.is_set() and app.small_wake.is_set() and app.publish_wake.is_set())
        app.read_wake.clear(), app.small_wake.clear(), app.publish_wake.clear(), app.closed.clear()
        app._read()
        self.assertFalse(app.read_wake.is_set() or app.small_wake.is_set() or app.publish_wake.is_set())

    def test_a_second_analysis_loop_takes_only_small_sessions(self):
        # * Une grosse session vivante (plusieurs secondes d'analyse) ne retarde plus les petites : la seconde
        #   boucle d'analyse est bornee aux sessions de moins de size_thresholds[0] appels et a son propre reveil.
        app = Console(self.home)
        self.addCleanup(app.stop)
        seen = {}
        with patch.object(app.worker, "run", side_effect=lambda stop, **kw: seen.update(kw)):
            app._analyse_small()
        self.assertEqual((seen["max_size"], seen["wake"]), (app.worker.small_size, app.small_wake))
        self.assertEqual(app.worker.small_size, 2000)
        with patch.object(app.worker, "run", side_effect=lambda stop, **kw: seen.update(kw)):
            seen.clear()
            app._analyse()
        self.assertEqual((seen.get("max_size"), seen["wake"]), (None, app.read_wake))

    def test_health_is_computed_for_the_stream_only_while_a_page_listens(self):
        # * Sans flux ouvert, la console au repos ne recalcule plus la sante ; avec un flux, un changement d'etat
        #   (pas le premier calcul, qui sert de reference) est pousse.
        app = Console(self.home)
        self.addCleanup(app.stop)
        states, computed = iter(["ok", "ok", "erreur"]), []

        def compute():
            computed.append(1)
            return {"collection": [{"client": "codex", "state": next(states)}]}
        with patch.object(app, "compute_health", side_effect=compute):
            app.publish_events()
            self.assertEqual(computed, [])
            sub = app.bus.subscribe()
            for _ in range(3):
                app.health_cache = (0.0, None)
                app.publish_events()
        kinds = []
        while not sub.queue.empty():
            kinds.append(sub.queue.get_nowait()[0])
        self.assertEqual((len(computed), kinds.count("health")), (3, 1))

    def test_health_signature_ignores_counters_and_dates(self):
        base = {"collector": {"running": True, "alive": True, "pid": 1}, "reader": {"state": "ok", "read": 5},
                "collection": [{"client": "codex", "state": "ok", "checked_ns": 1}]}
        same = {"collector": {"running": True, "alive": True, "pid": 2}, "reader": {"state": "ok", "read": 9},
                "collection": [{"client": "codex", "state": "ok", "checked_ns": 2}], "computed_ns": 3}
        other = {**base, "collection": [{"client": "codex", "state": "erreur"}]}
        self.assertEqual(stream.health_signature(base), stream.health_signature(same))
        self.assertNotEqual(stream.health_signature(base), stream.health_signature(other))
        self.assertEqual(stream.health_event(other)["collection"][0]["state"], "erreur")


class MapAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def project(self, root, home):
        return types.SimpleNamespace(id="p", root=root, home=home)

    def test_map_is_refused_when_it_would_write_into_the_project(self):
        repo = self.root / "repo"
        repo.mkdir()
        outside = self.project(repo, self.root / "home" / "console" / "projects" / "p")
        inside = self.project(repo, repo / ".aw" / "console" / "projects" / "p")
        with patch.object(maps.shutil, "which", return_value="node"):
            self.assertIsNone(maps.refusal(outside))
            self.assertEqual(maps.map_availability(outside)["url"], "/p/p/map")
            self.assertIn("dans ce projet", maps.refusal(inside))
            self.assertIn("absent", maps.refusal(self.project(None, outside.home)))
            availability = maps.map_availability(inside)
        self.assertEqual((availability["available"], availability["url"], availability["writes_into_project"]),
                         (False, None, False))
        with patch.object(maps.shutil, "which", return_value=None):
            self.assertIn("Node.js", maps.refusal(outside))

    @unittest.skipUnless(shutil.which("node"), "Node.js requis")
    def test_vendored_map_refuses_setup_commands_and_a_state_folder_inside_the_repo(self):
        script = Path(maps.__file__).parent / "vendor" / "agenttrail" / "bin" / "agenttrail.mjs"
        repo = self.root / "repo"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if k != "AGENTWATCH_MAP_STATE_DIR"}
        cases = [([str(repo), "--no-open"], env), (["init", str(repo)], env),
                 ([str(repo), "--no-open"], {**env, "AGENTWATCH_MAP_STATE_DIR": str(repo / "state")}),
                 (["autostart"], {**env, "AGENTWATCH_MAP_STATE_DIR": str(self.root / "state")})]
        for args, environment in cases:
            done = subprocess.run([shutil.which("node"), str(script), *args], env=environment, capture_output=True,
                                  text=True, timeout=30)
            self.assertEqual(done.returncode, 2, (args, done.stderr))
        self.assertEqual(list(repo.iterdir()), [])
        self.assertFalse((self.root / "state").exists())


if __name__ == "__main__":
    unittest.main()
