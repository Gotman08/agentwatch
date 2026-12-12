"""Analyse de fond : debounce par taille, priorite a la session affichee, erreurs avec delai, resultats stockes."""
from __future__ import annotations

import contextlib
import importlib
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

from agentwatch.console import worker as W
from agentwatch.console.storage import drop_sessions, request_reanalysis as storage_request, unpack
from agentwatch.reports.feedback import set_feedback
from tests.test_console import Fixture

S = 1_000_000_000
A1 = {"tokens": "agentwatch.reports.tokens", "timing": "agentwatch.reports.timing",
      "agent_tree": "agentwatch.reports.agents_tree", "mcp": "agentwatch.reports.mcp_report",
      "proposals": "agentwatch.reports.proposals", "savings": "agentwatch.reports.savings"}


# * Modules de la console qui consultent les API A1 par `optional` (nom importe depuis worker).
CONSOLE_MODULES = ("agentwatch.console.worker", "agentwatch.console.aggregates", "agentwatch.console.api")


@contextlib.contextmanager
def analysis_api(**functions):
    """Simule la presence (fonctions donnees) ou l'absence (les autres) des API A1, quel que soit l'etat du depot.

    # ! Les modules d'analyse restent importes tels quels (le rapport JSON en depend) : seul ce que la console
    #   obtient par `optional` est remplace.
    """
    real = W.optional

    def fake(module, name):
        if module in A1.values():
            return functions.get(name) if MODULE_OF.get(name) == module else None
        return real(module, name)
    build = W.build_report

    def without_sections(*args, **kwargs):
        report = build(*args, **kwargs)
        for name in W.SECTIONS:
            report.pop(name, None)
        for finding in report.get("findings") or []:
            finding.pop("savings", None)
        if isinstance(report.get("finding_cost_union"), dict):
            report["finding_cost_union"]["savings_estimate"] = None
        return report

    with contextlib.ExitStack() as stack:
        for name in CONSOLE_MODULES:
            stack.enter_context(patch.object(importlib.import_module(name), "optional", fake))
        stack.enter_context(patch.object(W, "build_report", without_sections))
        yield


MODULE_OF = {"token_breakdown": A1["tokens"], "session_timing": A1["timing"], "lane_intervals": A1["timing"],
             "agent_tree": A1["agent_tree"], "draft": A1["proposals"],
             "mcp_session_stats": A1["mcp"], "merge_mcp_stats": A1["mcp"], "session_shapes": A1["proposals"],
             "mine_patterns": A1["proposals"], "estimate_finding": A1["savings"], "estimate_union": A1["savings"]}


class WorkerFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.now = time.time_ns()

    def row(self, sid, **values):
        base = {"id": sid, "client": "codex", "skey": sid, "revision": 2, "analysed_revision": 1,
                "last_ns": self.now, "changed_ns": self.now - 60 * S, "analysed_ns": 0, "calls": 10, "event_count": 20}
        base.update(values)
        with self.db.connect() as conn:
            conn.execute(f"INSERT OR REPLACE INTO sessions({','.join(base)}) VALUES({','.join('?' * len(base))})",
                         tuple(base.values()))

    def session(self, sid=None):
        with self.db.connect() as conn:
            if sid is None:
                return dict(conn.execute("SELECT * FROM sessions ORDER BY first_ns LIMIT 1").fetchone())
            return dict(conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())

    def rows(self, sql, *args):
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def mcp_session(self, calls=4):
        """Session de lecture repetee (un signalement) avec un releve de requete C1."""
        for i in range(calls):
            self.put(call_id=f"c{i}", received_time_ns=self.ns + i * 2 * S)
            self.put(call_id=f"c{i}", phase="end", status="success", output_size_bytes=5000,
                     received_time_ns=self.ns + i * 2 * S + S // 2)
        usage = dict(phase="usage", call_id=None, tool_name=None, tool_category=None, mcp_server=None, mcp_tool=None,
                     model="model-x")
        self.put(**usage, usage={"scope": "response", "input_tokens": 1000, "cached_input_tokens": 400,
                                 "output_tokens": 50, "response_id": "r1"}, received_time_ns=self.ns + 9 * S)
        self.put(**usage, usage={"scope": "response", "input_tokens": 1000, "cached_input_tokens": 400,
                                 "output_tokens": 50, "response_id": "r1"}, received_time_ns=self.ns + 9 * S + 1)
        self.put(**usage, usage={"scope": "response", "input_tokens": 7000, "output_tokens": 70, "response_id": "p"},
                 evidence={"inherited_from_parent": True}, received_time_ns=self.ns + 1)
        self.put(**usage, usage={"scope": "session", "input_tokens": 99999}, received_time_ns=self.ns + 10 * S)


class SchedulingTests(WorkerFixture):
    def test_live_interval_depends_on_session_size(self):
        self.assertEqual([self.worker.interval_ns(n) // S for n in (0, 1999, 2000, 9999, 10000, 10 ** 6)],
                         [2, 2, 10, 10, 30, 30])

    def test_live_sessions_are_debounced_by_size(self):
        self.row("small-recent", analysed_ns=self.now - 1 * S)
        self.row("small-old", analysed_ns=self.now - 3 * S)
        self.row("medium-recent", calls=5000, analysed_ns=self.now - 3 * S)
        self.row("medium-old", calls=5000, analysed_ns=self.now - 11 * S)
        self.row("large-recent", calls=20000, analysed_ns=self.now - 11 * S)
        self.row("large-old", calls=20000, analysed_ns=self.now - 31 * S)
        self.row("estimated", calls=None, event_count=10000, analysed_ns=self.now - 3 * S)
        self.assertEqual(set(self.worker.due(self.now)), {"small-old", "medium-old", "large-old"})

    def test_idle_session_waits_until_its_reading_is_stable(self):
        self.worker.settings["settle_s"] = 2.0
        old = self.now - 3600 * S
        self.row("moving", last_ns=old, changed_ns=self.now - 1 * S, analysed_ns=self.now - 3600 * S)
        self.row("stable", last_ns=old, changed_ns=self.now - 3 * S, analysed_ns=self.now - 1 * S)
        self.assertEqual(self.worker.due(self.now), ["stable"])

    def test_idle_session_is_analysed_once(self):
        self.put()
        self.sync()
        self.assertEqual(self.worker.due(), [])
        self.assertEqual(self.worker.step(), 0)

    def test_viewed_session_first_then_live_by_recency_then_idle(self):
        old = self.now - 3600 * S
        self.row("idle", last_ns=old)
        self.row("idle-viewed", last_ns=old - S)
        self.row("live", last_ns=self.now - 5 * S)
        self.row("live-newer", last_ns=self.now - S)
        self.worker.focus("idle-viewed")
        self.assertEqual(self.worker.due(self.now), ["idle-viewed", "live-newer", "live", "idle"])

    def test_viewed_session_keeps_the_live_debounce(self):
        self.row("viewed", last_ns=self.now - 3600 * S, analysed_ns=self.now - S)
        self.worker.focus("viewed")
        self.assertEqual(self.worker.due(self.now), [])

    def test_focus_expires(self):
        self.worker.settings["focus_s"] = 0
        self.row("idle", last_ns=self.now - 3600 * S)
        self.row("live", last_ns=self.now)
        self.worker.focus("idle")
        self.assertEqual(self.worker.due(self.now), ["live", "idle"])

    def test_settings_come_from_the_console_key_with_defaults(self):
        cfg = {"console": {"intervals_s": [1, 5, 20], "unknown": 1}, "console_analysis_event_limit": 700}
        out = W.settings(cfg)
        self.assertEqual((out["intervals_s"], out["live_window_s"], out["event_limit"]), ([1, 5, 20], 600, 700))
        self.assertNotIn("unknown", out)
        self.assertEqual(W.settings({"console": {"analysis_event_limit": 5}})["event_limit"], 100)
        self.assertEqual(W.settings({})["event_limit"], 50000)

    def test_invalid_settings_fall_back_to_defaults_with_a_warning(self):
        out = W.settings({"console": {"intervals_s": [1, 2], "size_thresholds": "x", "settle_s": -1,
                                      "focus_s": True, "retry_base_s": 3, "analysis_event_limit": "beaucoup"}})
        self.assertEqual((out["intervals_s"], out["size_thresholds"], out["settle_s"], out["focus_s"],
                          out["retry_base_s"], out["event_limit"]),
                         ([2, 10, 30], [2000, 10000], 2.0, 60, 3, 50000))
        self.assertEqual(len(out["warnings"]), 5)
        self.assertTrue(all(w.startswith("console.") for w in out["warnings"]))
        self.assertEqual(W.settings({"console": {"intervals_s": [1, 5, 20]}})["warnings"], [])
        worker = W.AnalysisWorker(self.db, self.home, {"console": {"intervals_s": "vite"}})
        self.assertEqual(worker.snapshot()["settings_warnings"][0][:19], "console.intervals_s")

    def test_plan_gives_the_date_of_the_next_waiting_session_and_the_loop_sleeps_until_it(self):
        self.row("live", last_ns=self.now - S, analysed_ns=self.now - S)        # * due dans 1 s (petite session)
        self.row("retry", last_ns=self.now - 3600 * S, retry_ns=self.now + 4 * S)
        ready, upcoming = self.worker.plan(self.now)
        self.assertEqual((ready, upcoming), ([], self.now + S))
        with patch.object(W.time, "time_ns", return_value=self.now):
            self.assertAlmostEqual(self.worker.wait_s(None), 1.0, places=3)
        self.assertEqual(self.worker.plan(self.now + S)[0], ["live"])
        # * Rien en attente pour cette boucle (session trop grosse pour elle) : attente longue.
        self.assertEqual(self.worker.plan(self.now, max_size=5), ([], None))
        self.assertEqual(self.worker.wait_s(5), W.IDLE_WAIT_S)
        with patch.object(W.time, "time_ns", return_value=self.now + 10 * S):
            self.assertEqual(self.worker.wait_s(None), W.MIN_WAIT_S)


class SignatureTests(WorkerFixture):
    def test_new_version_or_new_analysis_api_requeues_published_sessions(self):
        self.put()
        self.sync()
        self.assertEqual(W.AnalysisWorker(self.db, self.home, {}).status["requeued"], 0)
        with patch.object(W, "analysis_signature", return_value="nouvelle"):
            worker = W.AnalysisWorker(self.db, self.home, {})
            self.assertEqual(W.AnalysisWorker(self.db, self.home, {}).status["requeued"], 0)
        self.assertEqual(worker.status["requeued"], 1)
        worker.settings["settle_s"] = 0
        self.assertEqual(len(worker.due()), 1)

    def test_signature_lists_the_analysis_api_present(self):
        with analysis_api():
            absent = W.analysis_signature()
        with analysis_api(token_breakdown=lambda view: {}):
            present = W.analysis_signature()
        self.assertNotEqual(absent, present)
        self.assertIn("agentwatch.reports.tokens.token_breakdown", present)

    def test_broken_analysis_module_is_unavailable_instead_of_fatal(self):
        with patch.object(W.importlib, "import_module", side_effect=SyntaxError("demi-ecrit")):
            self.assertIsNone(W.optional("agentwatch.reports.tokens", "token_breakdown"))


class FailureTests(WorkerFixture):
    def setUp(self):
        super().setUp()
        self.put()
        while self.reader.step()["read"]:
            pass
        self.sid = self.session()["id"]

    def fail(self):
        with patch.object(W, "analyse_session", side_effect=RuntimeError("boom")):
            return self.worker.analyse(self.sid)

    def test_error_is_retried_with_growing_delay(self):
        self.assertFalse(self.fail())
        row = self.session(self.sid)
        self.assertEqual((row["error"], row["attempts"]), ("RuntimeError: boom", 1))
        self.assertAlmostEqual((row["retry_ns"] - row["analysed_ns"]) / S, 5, delta=0.1)
        self.assertNotIn(self.sid, self.worker.due())
        self.assertIn(self.sid, self.worker.due(row["retry_ns"] + 60 * S))
        self.fail()
        row = self.session(self.sid)
        self.assertAlmostEqual((row["retry_ns"] - row["analysed_ns"]) / S, 10, delta=0.1)
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET attempts=20")
        self.fail()
        row = self.session(self.sid)
        self.assertAlmostEqual((row["retry_ns"] - row["analysed_ns"]) / S, 600, delta=0.1)
        self.assertEqual(self.worker.snapshot()["failed"], 3)

    def test_new_revision_clears_the_error_and_the_session_is_analysed(self):
        self.fail()
        self.put(call_id="later", received_time_ns=self.ns + S)
        while self.reader.step()["read"]:
            pass
        row = self.session(self.sid)
        self.assertEqual((row["error"], row["attempts"], row["retry_ns"]), (None, 0, 0))
        self.assertIn(self.sid, self.worker.due())
        self.assertTrue(self.worker.analyse(self.sid))
        self.assertEqual(self.session(self.sid)["analysed_revision"], 2)

    def test_failure_of_an_outdated_revision_is_not_recorded(self):
        def moved(*_):
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET revision=revision+1")
            raise RuntimeError("late")
        with patch.object(W, "analyse_session", side_effect=moved):
            self.worker.analyse(self.sid)
        row = self.session(self.sid)
        self.assertEqual((row["error"], row["retry_ns"]), (None, 0))

    def test_failure_of_an_outdated_revision_still_counts_for_the_live_debounce(self):
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET last_ns=?", (time.time_ns(),))

        def moved(*_):
            with self.db.connect() as conn:
                conn.execute("UPDATE sessions SET revision=revision+1")
            raise RuntimeError("late")
        with patch.object(W, "analyse_session", side_effect=moved):
            self.worker.analyse(self.sid)
        self.assertNotIn(self.sid, self.worker.due())
        self.assertIn(self.sid, self.worker.due(time.time_ns() + 3 * S))

    def test_a_failing_session_does_not_block_the_others(self):
        self.put(session_id="other")
        while self.reader.step()["read"]:
            pass
        real = W.analyse_session

        def flaky(db, sid, *args):
            if sid == self.sid:
                raise RuntimeError("boom")
            return real(db, sid, *args)
        with patch.object(W, "analyse_session", side_effect=flaky):
            while self.worker.step():
                pass
        rows = {r["id"]: r for r in self.rows("SELECT id,error,analysed_revision,revision FROM sessions")}
        self.assertTrue(rows.pop(self.sid)["error"])
        self.assertEqual([(r["error"], r["analysed_revision"] == r["revision"]) for r in rows.values()], [(None, True)])

    def test_run_loop_survives_errors_and_stops(self):
        stop = threading.Event()
        calls = []
        errors = []
        steps = iter([RuntimeError("x"), 1, 0, 0, 0, 0, 0, 0, 0, 0])

        def step(max_size=None):
            errors.append(self.worker.snapshot()["last_error"])
            item = next(steps, 0)
            if isinstance(item, Exception):
                raise item
            return item
        with patch.object(self.worker, "step", side_effect=step):
            thread = threading.Thread(target=self.worker.run, args=(stop, lambda: calls.append(1)))
            thread.start()
            time.sleep(0.8)
            stop.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(calls)
        self.assertEqual(errors[:2], [None, "RuntimeError: x"])

    def test_loop_error_is_past_after_the_next_successful_step(self):
        # * Cas reel (store complet, rattrapage) : « database is locked » restait la derniere erreur de l'analyse
        #   (`failed` a 0) bien apres la reprise, comme une panne en cours.
        stop = threading.Event()
        snapshots = []
        steps = iter([sqlite3.OperationalError("database is locked"), 0, 1])

        def step(max_size=None):
            snapshots.append(self.worker.snapshot())
            item = next(steps, None)
            if item is None:
                stop.set()
                return 0
            if isinstance(item, Exception):
                raise item
            return item
        with patch.object(self.worker, "step", side_effect=step):
            self.worker.run(stop)
        during, after = snapshots[1], snapshots[2]
        self.assertEqual(during["last_error"], "OperationalError: database is locked")
        self.assertIsNotNone(during["last_error_ns"])
        self.assertEqual((after["last_error"], after["last_error_ns"], after["failed"]), (None, None, 0))
        self.assertEqual(after["past_error"]["error"], "OperationalError: database is locked")
        self.assertEqual(after["past_error"]["at_ns"], during["last_error_ns"])

    def test_session_error_stays_until_that_session_is_analysed_or_gone(self):
        self.put(session_id="other")
        while self.reader.step()["read"]:
            pass
        other = next(r["id"] for r in self.rows("SELECT id FROM sessions") if r["id"] != self.sid)
        self.fail()
        self.assertEqual(self.worker.snapshot()["last_error"], f"{self.sid} : RuntimeError: boom")
        # * Une autre session analysee ne resout pas l'echec de celle-ci, toujours en attente.
        self.assertTrue(self.worker.analyse(other))
        self.worker.due()
        self.assertEqual(self.worker.snapshot()["last_error"], f"{self.sid} : RuntimeError: boom")
        self.assertTrue(self.worker.analyse(self.sid))
        status = self.worker.snapshot()
        self.assertEqual((status["last_error"], status["failed"]), (None, 1))
        self.assertEqual(status["past_error"]["error"], f"{self.sid} : RuntimeError: boom")
        # * Session en echec retiree du store (prune) : son erreur n'est plus en cours.
        self.fail()
        with self.db.connect() as conn:
            drop_sessions(conn, [self.sid])
        self.worker.due()
        self.assertIsNone(self.worker.snapshot()["last_error"])


class SmallLaneTests(WorkerFixture):
    def test_the_small_lane_skips_sessions_of_small_size_or_more(self):
        self.row("small", calls=1999)
        self.row("medium", calls=2000, last_ns=self.now + 1)
        self.row("estimated-big", calls=None, event_count=5000, last_ns=self.now + 2)
        self.assertEqual(self.worker.due(self.now, max_size=self.worker.small_size), ["small"])
        self.assertEqual(self.worker.due(self.now), ["estimated-big", "medium", "small"])

    def test_a_session_being_analysed_is_never_taken_by_the_other_loop(self):
        # * La boucle principale analyse "big" (lente) ; la seconde boucle prend la suivante, jamais la meme.
        self.row("big", calls=5000, last_ns=self.now + 1)
        self.row("small", calls=10)
        started, release, taken = threading.Event(), threading.Event(), []

        def analyse(sid):
            taken.append(sid)
            if sid == "big":
                started.set()
                release.wait(5)
            return True
        with patch.object(self.worker, "analyse", side_effect=analyse):
            main = threading.Thread(target=self.worker.step)
            main.start()
            self.assertTrue(started.wait(5))
            self.assertEqual(self.worker.busy, {"big"})
            self.assertNotIn("big", self.worker.due())
            self.assertEqual(self.worker.step(), 1)
            self.assertEqual(self.worker.step(max_size=self.worker.small_size), 1, "la petite reste due (non publiee)")
            release.set()
            main.join(5)
        self.assertEqual(taken, ["big", "small", "small"])
        self.assertEqual(self.worker.busy, set())

    def test_busy_is_released_when_the_analysis_raises(self):
        self.row("s1")
        with patch.object(self.worker, "analyse", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.worker.step()
        self.assertEqual(self.worker.busy, set())
        self.assertEqual(self.worker.due(self.now), ["s1"])


class WakeTests(WorkerFixture):
    def test_wake_interrupts_the_idle_wait_and_publications_are_announced(self):
        # * Le lecteur reveille l'analyse des que de nouvelles observations sont lues ; une session publiee
        #   reveille le flux d'evenements (after_step), un tour a vide ne le fait pas.
        stop, wake, steps, published = threading.Event(), threading.Event(), [], []

        def step(max_size=None):
            steps.append(time.monotonic())
            return 1 if len(steps) == 2 else 0
        with patch.object(self.worker, "step", side_effect=step):
            thread = threading.Thread(target=self.worker.run, args=(stop, lambda: published.append(1), wake))
            thread.start()
            time.sleep(0.1)
            woken = time.monotonic()
            wake.set()
            time.sleep(0.15)
            stop.set()
            wake.set()
            thread.join(5)
        self.assertLess(steps[1] - woken, 0.1, "pas d'attente du tour suivant (0,5 s) apres un reveil")
        self.assertEqual(published, [1])


    def test_idle_wait_is_long_only_when_no_session_waits(self):
        # * Rien en attente : un tour toutes les IDLE_WAIT_S (le reveil du lecteur apporte le travail) ; une session
        #   en attente (debounce, nouvel essai) garde le tour de 0,5 s.
        stop, waits, pending = threading.Event(), [], iter([0, 3])

        class Wake:
            def wait(self, timeout):
                waits.append(timeout)
                if len(waits) == 2:
                    stop.set()

            def clear(self):
                pass

        def step(max_size=None):
            self.worker.status["pending"] = next(pending)
            return 0
        with patch.object(self.worker, "step", side_effect=step):
            self.worker.run(stop, wake=Wake())
        self.assertEqual(waits, [W.IDLE_WAIT_S, 0.5])
        self.assertGreater(W.IDLE_WAIT_S, 0.5)


class StoredResultTests(WorkerFixture):
    def test_rows_are_stored_without_the_analysis_api(self):
        self.mcp_session()
        with analysis_api():
            self.sync()
        s = self.session()
        self.assertEqual((s["label"], s["calls"], s["agents"], s["errors"], s["requests"]), ("a - session", 4, 1, 0, 1))
        self.assertEqual((s["uncached_input"], s["cached_input"], s["output_tokens"], s["total_tokens"],
                          s["tokens_source"]), (600, 400, 50, 1050, "requests"))
        self.assertEqual(json.loads(s["models"]), ["model-x"])
        self.assertEqual((s["start_ms"], s["end_ms"]), (self.ns // 10 ** 6, (self.ns + 10 * S) // 10 ** 6))
        sections = json.loads(s["sections"])
        self.assertEqual({k: v["status"] for k, v in sections.items()},
                         {k: "indisponible" for k in ("tokens", "timing", "agent_tree", "mcp", "shapes", "lanes")})
        calls = self.rows("SELECT at_ms,end_ms,duration_ms,project,status,mcp,tool FROM calls ORDER BY at_ms")
        self.assertEqual(calls[0], {"at_ms": self.ns // 10 ** 6, "end_ms": (self.ns + S // 2) // 10 ** 6,
                                    "duration_ms": 500, "project": s["project"], "status": "success",
                                    "mcp": "example", "tool": "mcp__example__lookup"})
        requests = self.rows("SELECT seq,model,input_tokens,cached_input,output_tokens,response_id FROM requests")
        self.assertEqual(requests, [{"seq": 0, "model": "model-x", "input_tokens": 1000, "cached_input": 400,
                                     "output_tokens": 50, "response_id": "r1"}])
        agents = self.rows("SELECT agent_id,parent_id,calls FROM agents")
        self.assertEqual(agents, [{"agent_id": "main", "parent_id": None, "calls": 4}])
        findings = self.rows("SELECT rule_id,savings_low,savings_high FROM findings")
        self.assertEqual([f["rule_id"] for f in findings], ["A.redundant_reads"])
        self.assertEqual((findings[0]["savings_high"], s["savings_high"]), (None, None))
        self.assertEqual(self.rows("SELECT COUNT(*) n FROM mcp_stats")[0]["n"], 0)
        report = unpack(self.rows("SELECT report FROM sessions")[0]["report"])
        self.assertEqual(report["console_scope"]["events_retained"], s["event_count"])
        self.assertEqual(self.db.generation(), 1)

    def test_analysis_api_results_are_stored_when_available(self):
        self.mcp_session()
        tree = {"id": "main", "label": "principal", "calls": 3, "first_ns": self.ns, "last_ns": self.ns + S,
                "children": [{"id": "sub", "label": "sub", "agent_type": "explore", "model": "m", "calls": 1,
                              "children": []}]}
        seen = []

        def estimate(finding, view):
            seen.append((finding.finding_id, view.client))
            return {"kind": "estimate", "uncached_low": 300, "uncached_high": 5000}

        def union(view, findings, cfg):
            seen.append(("union", len(findings)))
            return {"kind": "estimate", "uncached_low": 300, "uncached_high": 4000}
        with analysis_api(
                token_breakdown=lambda view: {"measured": True, "totals": {
                    "uncached_input": 800, "cached_input": 100, "cache_write": 5, "output": 60, "total": 965,
                    "cost_usd_est": 0.5}},
                session_timing=lambda view: {"span_ms": 9000},
                lane_intervals=lambda view: [{"kind": "call", "key": "k", "agent_id": None, "start_ns": 1, "end_ns": 2}],
                agent_tree=lambda view: tree,
                mcp_session_stats=lambda view: [{"server": "example", "tool": "lookup", "calls": 4},
                                                {"server": "example", "tool": "*definitions*", "calls": 0}],
                session_shapes=lambda view: {"client": view.client, "ngrams": [["lookup"]]},
                estimate_finding=estimate, estimate_union=union):
            self.sync()
        s = self.session()
        # * total_tokens = non cache + lu en cache + sortie, quelle que soit la source (pas le `total` A1).
        self.assertEqual((s["uncached_input"], s["cached_input"], s["cache_write"], s["output_tokens"],
                          s["total_tokens"], s["cost_usd"], s["tokens_source"]),
                         (800, 100, 5, 60, 960, 0.5, "token_breakdown"))
        self.assertEqual({k: v["status"] for k, v in json.loads(s["sections"]).items()},
                         {k: "ok" for k in ("tokens", "timing", "agent_tree", "mcp", "shapes", "lanes")})
        self.assertEqual(self.rows("SELECT agent_id,parent_id,agent_type FROM agents ORDER BY agent_id"),
                         [{"agent_id": "main", "parent_id": None, "agent_type": None},
                          {"agent_id": "sub", "parent_id": "main", "agent_type": "explore"}])
        self.assertEqual(self.rows("SELECT server,tool FROM mcp_stats ORDER BY tool"),
                         [{"server": "example", "tool": "*definitions*"}, {"server": "example", "tool": "lookup"}])
        self.assertEqual(json.loads(self.rows("SELECT data FROM shapes")[0]["data"])["client"], "codex")
        self.assertEqual(self.rows("SELECT savings_low,savings_high FROM findings"),
                         [{"savings_low": 300, "savings_high": 5000}])
        self.assertEqual(seen[1:], [("union", 1)])
        # * Potentiel = gain de l'union des signalements actifs (comme le rapport), jamais une somme plafonnee.
        self.assertEqual((s["savings_low"], s["savings_high"]), (300, 4000))
        report = unpack(self.rows("SELECT report FROM sessions")[0]["report"])
        self.assertEqual(report["timing"], {"span_ms": 9000})
        self.assertEqual(report["findings"][0]["savings"]["uncached_high"], 5000)

    def test_failing_section_is_marked_and_the_rest_is_published(self):
        self.mcp_session()

        def broken(view):
            raise ValueError("bad")
        with analysis_api(token_breakdown=broken):
            self.sync()
        s = self.session()
        self.assertEqual(json.loads(s["sections"])["tokens"]["status"], "erreur")
        self.assertEqual((s["tokens_source"], s["error"]), ("requests", None))

    def test_false_positives_do_not_count_in_the_session_potential(self):
        self.mcp_session()
        api = dict(estimate_finding=lambda f, v: {"kind": "estimate", "uncached_low": 10, "uncached_high": 20},
                   estimate_union=lambda v, fs, cfg: {"kind": "estimate", "uncached_low": 10 if fs else None,
                                                     "uncached_high": 20 if fs else None})
        with analysis_api(**api):
            self.sync()
        self.assertEqual(self.session()["savings_high"], 20)
        fid = self.rows("SELECT id FROM findings")[0]["id"]
        set_feedback(self.home, fid, "false-positive")
        with self.db.connect() as conn:
            conn.execute("UPDATE sessions SET analysed_revision=-1")
        with analysis_api(**api):
            self.sync()
        self.assertEqual((self.session()["savings_low"], self.session()["savings_high"]), (None, None))
        data = json.loads(self.rows("SELECT data FROM findings")[0]["data"])
        self.assertEqual(data["feedback"]["mark"], "false-positive")

    def test_session_potential_is_the_union_not_the_sum_of_findings(self):
        # * Scenario de 01a11551 : signalements de 0 a 2 829, 0 a 2 433 et 178 tokens sur des appels communs ; la console
        #   publiait leur somme (178 a 5 440), `agentwatch report` l'union (178 a 3 158).
        found = [{"id": "a", "false_positive": False, "savings_low": 0, "savings_high": 2829},
                 {"id": "b", "false_positive": False, "savings_low": 0, "savings_high": 2433},
                 {"id": "c", "false_positive": False, "savings_low": 178, "savings_high": 178},
                 {"id": "d", "false_positive": True, "savings_low": 50, "savings_high": 90}]
        report = {"finding_cost_union": {"savings_estimate": {"uncached_low": 178, "uncached_high": 3158}}}
        self.assertEqual(W.union_savings(report, [], found, None, {}), (178, 3158))
        # * Rapport sans union : recalculee sur les seuls signalements actifs (faux positifs exclus).
        class F:  # noqa: N801 - signalement minimal
            def __init__(self, fid):
                self.finding_id = fid
        got = []

        def union(view, findings, cfg):
            got.append(sorted(f.finding_id for f in findings))
            return {"uncached_low": 178, "uncached_high": 3158}
        with patch.object(W, "optional", lambda module, name: union if name == "estimate_union" else None):
            self.assertEqual(W.union_savings({}, [F(x) for x in "abcd"], found, None, {}), (178, 3158))
        self.assertEqual(got, [["a", "b", "c"]])

    def test_published_potential_matches_the_report_union(self):
        # * Deux signalements sur les memes appels, chiffres par de vrais releves par requete (C1) et parts par appel
        #   (C2) : leur somme compterait deux fois chaque appel et chaque reponse ; le potentiel publie est l'union du
        #   rapport, analyse reelle de bout en bout (seuls les signalements sont fixes).
        # ! Sans releves, l'union et les signalements valaient None : le test comparait None a None et aurait accepte
        #   l'ancienne somme plafonnee.
        from tests.test_analysis_savings import T0, _finding, _session
        shift = self.ns - T0
        for ev in _session():
            ev["received_time_ns"] += shift
            ev["received_time"] = W.S.iso_ns(ev["received_time_ns"])
            self.store.write_event(ev)

        def overlapping(view, cfg):
            keys = sorted(c.key for c in view.calls)
            return [_finding(keys), _finding(keys, rule="B.error_loops")]
        with patch.object(W, "run_detectors", overlapping):
            self.sync()
        s = self.session()
        report = unpack(self.rows("SELECT report FROM sessions")[0]["report"])
        union = report["finding_cost_union"]["savings_estimate"]
        found = self.rows("SELECT savings_low,savings_high FROM findings")
        self.assertEqual(len(found), 2)
        self.assertTrue(all(f["savings_low"] is not None and f["savings_high"] is not None for f in found), found)
        self.assertIsNotNone(s["savings_low"])
        self.assertIsNotNone(s["savings_high"])
        self.assertEqual((s["savings_low"], s["savings_high"]), (union["uncached_low"], union["uncached_high"]))
        self.assertLess(s["savings_low"], sum(f["savings_low"] for f in found))
        self.assertLess(s["savings_high"], sum(f["savings_high"] for f in found))
        self.assertIn("chaque appel et chaque reponse du modele comptes une fois",
                      report["console_scope"]["savings_note"])

    def test_huge_session_analysis_is_bounded_by_the_event_limit(self):
        marker = dict(call_id=None, tool_name=None, tool_category=None, mcp_server=None, mcp_tool=None)
        self.put(**marker, phase="session_start", received_time_ns=self.ns)
        for i in range(120):
            self.put(call_id=f"c{i}", received_time_ns=self.ns + (i + 1) * S)
        self.put(**marker, phase="usage", model="model-x", usage={
            "scope": "response", "input_tokens": 10, "output_tokens": 1, "response_id": "r"},
            received_time_ns=self.ns + 2 * S)
        self.worker.settings["event_limit"] = 100
        self.sync()
        s = self.session()
        report = unpack(self.rows("SELECT report FROM sessions")[0]["report"])
        scope = report["console_scope"]
        self.assertEqual((scope["events_retained"], scope["events_analysed"], scope["truncated"]), (122, 100, True))
        self.assertIn("derniers", scope["truncation"])
        # * Marqueurs (debut de session, releves de tokens) tous gardes ; les appels gardes sont les plus recents.
        events, _, _ = self.db.session_events(s["id"], 100)
        phases = [e.get("phase") for e in events]
        self.assertEqual((phases[0], phases.count("usage")), ("session_start", 1))
        calls = [e["call_id"] for e in events if e.get("phase") == "start"]
        self.assertEqual((len(calls), calls[-1], calls[0]), (98, "c119", "c22"))
        self.assertEqual((s["start_ms"], s["requests"]), (self.ns // 10 ** 6, 1))

    def test_bounded_analysis_counts_every_call_and_error_of_the_session(self):
        # * Cas reel (430e9532) : la console affichait 11 835 appels / 308 erreurs et 15 appels ouverts fantomes au
        #   lieu de 13 266 / 343 / 3 (analyse complete).
        for i in range(60):
            self.put(call_id=f"c{i}", received_time_ns=self.ns + i * S)
            self.put(call_id=f"c{i}", phase="end", status="error" if i % 10 == 0 else "success",
                     received_time_ns=self.ns + i * S + S // 2)
        self.worker.settings["event_limit"] = 100
        self.sync()
        s = self.session()
        self.assertEqual((s["calls"], s["errors"]), (60, 6))
        report = unpack(self.rows("SELECT report FROM sessions")[0]["report"])
        scope = report["console_scope"]
        self.assertTrue(scope["truncated"])
        self.assertEqual(scope["calls_outside_window"], {"calls": 10, "errors": 1, "open": 0, "events": 20})
        self.assertIn("partial", json.loads(s["sections"])["lanes"])
        # * Fenetre : 50 appels entiers, aucun appel ouvert fantome dans les intervalles du Gantt.
        statuses = [r["status"] for r in self.rows("SELECT status FROM calls")]
        self.assertEqual((len(statuses), statuses.count("open")), (50, 0))

    def test_total_tokens_has_one_definition_for_every_source(self):
        view = object()
        breakdown = {"measured": True, "totals": {"uncached_input": 800, "cached_input": 100, "cache_write": 5,
                                                  "output": 60, "total": 965}}
        self.assertEqual(W.token_totals(breakdown, [], view)["total_tokens"], 960)
        requests = [{"input_tokens": 1000, "cached_input": 400, "cache_write": 7, "output_tokens": 50}]
        self.assertEqual(W.token_totals(None, requests, view)["total_tokens"], 1050)
        rollout = {"source": "codex:rollout", "uncached_input_tokens": 600, "cached_input_tokens": 400,
                   "output_tokens": 50}
        transcript = {"source": "claude-code:transcript", "input_tokens": 590, "cache_creation_tokens": 10,
                      "cache_read_tokens": 400, "output_tokens": 50}
        for usage in (rollout, transcript):
            with patch.object(W, "session_tokens", return_value=usage):
                t = W.token_totals(None, [], view)
            self.assertEqual((t["uncached_input"], t["total_tokens"]), (600, 1050))
        with patch.object(W, "session_tokens", return_value=None):
            self.assertIsNone(W.token_totals(None, [], view)["total_tokens"])

    def test_reanalysis_requested_during_an_analysis_keeps_the_session_pending(self):
        self.mcp_session()
        self.sync()
        sid = self.session()["id"]
        before = self.session()["analysed_ns"]
        real = W.analyse_session

        def clicked_during_analysis(db, sid, *args):
            # * Recalculer (ou un avis) pendant l'analyse : la publication ne doit pas effacer la demande.
            original = W.publish

            def late_publish(*a, **k):
                with db.connect() as conn:
                    storage_request(conn, [sid], now=True)
                return original(*a, **k)
            with patch.object(W, "publish", side_effect=late_publish):
                return real(db, sid, *args)
        with self.db.connect() as conn:
            storage_request(conn, [sid], now=True)      # * premier clic : la session est remise en file
        with patch.object(W, "analyse_session", side_effect=clicked_during_analysis):
            self.worker.analyse(sid)
        s = self.session()
        self.assertEqual((s["analysed_revision"], s["analysed_ns"]), (-1, 0))
        self.assertIn(sid, self.worker.due())
        self.worker.analyse(sid)
        s = self.session()
        self.assertEqual(s["analysed_revision"], s["revision"])
        self.assertGreater(s["analysed_ns"], before)

    def test_reanalysis_replaces_rows_and_keeps_new_revisions_pending(self):
        self.mcp_session()
        self.sync()
        before = self.rows("SELECT COUNT(*) n FROM calls")[0]["n"]
        self.put(call_id="late", received_time_ns=self.ns + 20 * S)
        while self.reader.step()["read"]:
            pass
        sid = self.session()["id"]
        real = W.analyse_session

        def racing(db, sid, *args):
            summary = real(db, sid, *args)
            with db.connect() as conn:
                conn.execute("UPDATE sessions SET revision=revision+1")
            return summary
        with patch.object(W, "analyse_session", side_effect=racing):
            self.worker.analyse(sid)
        self.assertEqual(self.rows("SELECT COUNT(*) n FROM calls")[0]["n"], before + 1)
        self.assertIn(sid, [r["id"] for r in self.rows("SELECT id FROM sessions WHERE revision!=analysed_revision")])

    def test_reanalysis_rewrites_only_changed_calls_and_drops_vanished_ones(self):
        self.mcp_session()
        self.sync()
        rows = self.rows("SELECT id,tokens,data FROM calls ORDER BY at_ms")
        changed = rows[0]["id"]
        with self.db.connect() as conn:
            conn.execute("UPDATE calls SET tokens=-7")      # * marqueur hors donnees : reste si la ligne n'est pas reecrite
            conn.execute("UPDATE calls SET data='{}' WHERE id=?", (changed,))
            conn.execute("INSERT INTO calls(id,session,project,at_ms,data) "
                         "SELECT 'ghost',session,project,0,'{}' FROM calls LIMIT 1")
            conn.execute("UPDATE sessions SET analysed_revision=-1")
        self.sync()
        after = {r["id"]: r for r in self.rows("SELECT id,tokens,data FROM calls")}
        self.assertNotIn("ghost", after)
        self.assertEqual((after[changed]["data"], after[changed]["tokens"]), (rows[0]["data"], rows[0]["tokens"]))
        self.assertEqual({after[r["id"]]["tokens"] for r in rows[1:]}, {-7})

    def test_findings_are_replaced_by_the_new_analysis(self):
        self.mcp_session()
        self.sync()
        before = self.rows("SELECT id,data FROM findings")
        with self.db.connect() as conn:
            conn.execute("INSERT INTO findings(session,id,data) SELECT session,'gone','{}' FROM findings LIMIT 1")
            conn.execute("UPDATE findings SET data='{}' WHERE id!='gone'")
            conn.execute("UPDATE sessions SET analysed_revision=-1")
        self.sync()
        self.assertEqual(self.rows("SELECT id,data FROM findings"), before)

    def test_mcp_rows_are_fetched_when_the_report_section_is_not_the_row_list(self):
        self.mcp_session()
        build = W.build_report

        def with_summary(*args, **kwargs):
            report = build(*args, **kwargs)
            report["mcp"] = {"servers": 1}
            return report
        with analysis_api(mcp_session_stats=lambda view: [{"server": "example", "tool": "lookup", "calls": 4}]),                 patch.object(W, "build_report", with_summary):
            self.sync()
        self.assertEqual(self.rows("SELECT server,tool FROM mcp_stats"), [{"server": "example", "tool": "lookup"}])

    def test_feedback_file_is_reloaded_only_when_it_changes(self):
        self.assertEqual(self.worker.feedback(), {})
        set_feedback(self.home, "x", "relevant")
        self.assertIn("x", self.worker.feedback())
        with patch.object(W, "load_feedback", side_effect=AssertionError("relu")):
            self.assertIn("x", self.worker.feedback())


if __name__ == "__main__":
    unittest.main()
