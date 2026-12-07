"""Contre-verification de la revue finale : detenteur du verrou, historique lu, sante, index, console et rapports."""

from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

from agentwatch import config as C
from agentwatch.collector import daemon as D
from agentwatch.collector import follow as F
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import transcripts as T
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.console.ingest import SessionDelta
from agentwatch.core.session import load_session, project_matches
from agentwatch.reports import labels as L
from agentwatch.reports.stats import coverage_matrix
from tests.test_review_fixes import Fixture, _forget_index, _turns


def _heartbeat(home, pid: int, tick_age_s: float, **extra) -> None:
    (home / "import").mkdir(exist_ok=True)
    now = time.time()
    (home / "import" / "collector.json").write_text(json.dumps(
        {"kind": "collector", "pid": pid, "started_epoch": now - tick_age_s - 5, "last_tick_epoch": now - tick_age_s,
         **extra}), encoding="utf-8")


# ---------------------------------------------------------------------------------------------- verrou et etats
class LockHolderTests(Fixture):
    def test_holder_trace_names_the_collector_and_goes_away_on_release(self) -> None:
        lock = F.FollowLock(str(self.home), "collector")
        self.assertTrue(lock.acquire())
        try:
            who = F.holder(str(self.home))
            self.assertEqual((who.get("kind"), who.get("pid")), ("collector", os.getpid()))
            self.assertEqual(F.lock_state(str(self.home)), "held")
        finally:
            lock.release()
        self.assertFalse(os.path.exists(F.holder_path(str(self.home))))
        self.assertEqual(F.lock_state(str(self.home)), "free")
        self.assertEqual(F.holder(str(self.home)), {})

    def test_one_shot_import_shows_busy_not_stalled(self) -> None:
        _heartbeat(self.home, 999_999, 3600)              # * battement ancien d'un collecteur arrete
        lock = F.FollowLock(str(self.home))
        self.assertTrue(lock.acquire())
        try:
            st = D.collector_status(self.home)
        finally:
            lock.release()
        self.assertEqual(st["state"], "busy")
        self.assertFalse(st["alive"])

    def test_new_collector_before_its_first_tick_is_starting(self) -> None:
        _heartbeat(self.home, 999_999, 3600)              # * battement du processus precedent
        lock = F.FollowLock(str(self.home), "collector")
        self.assertTrue(lock.acquire())
        try:
            st = D.collector_status(self.home)
            _heartbeat(self.home, os.getpid(), 3600)       # * le sien, mais trop ancien : bloque
            stalled = D.collector_status(self.home)["state"]
        finally:
            lock.release()
        self.assertEqual(st["state"], "starting")
        self.assertEqual(st["pid"], os.getpid())
        self.assertEqual(stalled, "stalled")

    def test_unreadable_lock_is_unknown_and_stop_says_so(self) -> None:
        (self.home / "import").mkdir()
        (self.home / "import" / F.LOCK_FILENAME).write_bytes(b"")
        with mock.patch("agentwatch.collector.follow.open", side_effect=PermissionError("refuse"), create=True):
            self.assertEqual(F.lock_state(str(self.home)), "unknown")
            self.assertTrue(F.is_running(str(self.home)), "un verrou illisible n'est pas libre")
            self.assertEqual(D.collector_status(self.home)["state"], "unknown")
            code, _, err = self.main("stop", "--port", "1")
        self.assertEqual(code, 4)
        self.assertIn("collecteur", err)
        self.assertIsNone(F.stop_requested(str(self.home)))


# ---------------------------------------------------------------------------------------------- historique lu
class HistoryTests(Fixture):
    def test_collect_once_marks_the_history_read_once(self) -> None:
        sid = "12121212-aaaa-bbbb-cccc-000000000012"
        self.transcript(sid, _turns(sid, 0, 1))
        self.assertIsNone(D.history_read(self.home))
        self.assertEqual(self.main("collect", "--once")[0], 0)
        first = D.history_read(self.home)
        self.assertEqual(first["by"], "collect --once")
        self.assertIn("claude", first["sources"])
        D.mark_history_read(self.home, ["claude"], "collecteur")
        self.assertEqual(D.history_read(self.home), first, "ecrit une seule fois")

    def test_finished_backfill_of_an_older_version_counts_as_read(self) -> None:
        _heartbeat(self.home, 999_999, 3600, backfill={"done": True, "done_at": "2026-12-01T10:00:00Z"})
        self.assertEqual(D.history_read(self.home)["time"], "2026-12-01T10:00:00Z")

    def test_interrupted_history_is_reported_even_without_auto_import(self) -> None:
        self.config({"transcripts": {"auto_import": False}})
        _heartbeat(self.home, 999_999, 3600, backfill={"done": False},
                   stopped={"time": "x", "reason": "arret demande : agentwatch stop"})
        _, _, err = self.main("sessions")
        self.assertIn("historique pas encore entierement lu", err)
        D.mark_history_read(self.home, ["claude"], "collecteur")
        _, _, err = self.main("sessions")
        self.assertNotIn("historique pas encore entierement lu", err)

    def test_start_notice_says_the_first_read_resumes(self) -> None:
        _heartbeat(self.home, 999_999, 3600, backfill={"done": False}, stopped={"time": "x", "reason": "x"})
        with mock.patch("agentwatch.console.server.run_console", return_value=0) as run:
            self.main("start", "--no-browser")
        self.assertIn("Reprise de la premiere lecture", run.call_args.kwargs["notice"])
        with mock.patch("agentwatch.console.server.run_console", return_value=0) as run:
            self.main("start", "--no-browser", "--no-collector")
        self.assertTrue(run.call_args.kwargs["no_collector"])


# ---------------------------------------------------------------------------------------------- index des transcripts
class IndexTests(Fixture):
    def test_one_shot_import_saves_the_index_at_once(self) -> None:
        sid = "13131313-aaaa-bbbb-cccc-000000000013"
        self.transcript(sid, _turns(sid, 0, 1))
        cfg = load_config(self.home)
        store = EventStore(self.home, cfg)
        T.import_changed(str(self.home), cfg, store=store)
        self.transcript(sid, _turns(sid, 1, 1, minute=5), mode="a")
        T.import_changed(str(self.home), cfg, store=store)    # * sans `deadline` : import ponctuel, rien de differe
        self.assertNotIn(store.home_s, T._DIRTY)
        _forget_index()                                         # * processus suivant
        self.assertEqual(T.import_changed(str(self.home), cfg, store=store)["events_written"], 0)
        self.assertNoDuplicate(sid)

    def test_collector_pass_saves_a_new_session_total_at_once(self) -> None:
        sid = "14141414-aaaa-bbbb-cccc-000000000014"
        self.transcript(sid, _turns(sid, 0, 1))
        cfg = load_config(self.home)
        store = EventStore(self.home, cfg)
        T.import_changed(str(self.home), cfg, store=store, deadline=time.monotonic() + 60)
        self.transcript(sid, _turns(sid, 1, 2, minute=5), mode="a")
        with mock.patch.object(T, "_usage_due", return_value=True):
            T.import_changed(str(self.home), cfg, store=store, deadline=time.monotonic() + 60)
        self.assertNotIn(store.home_s, T._DIRTY, "total de session ecrit : index enregistre sans delai")
        _forget_index()
        self.assertEqual(T.import_changed(str(self.home), cfg, store=store)["events_written"], 0)
        self.assertNoDuplicate(sid)


# ---------------------------------------------------------------------------------------------- sante et doctor
class HealthTests(Fixture):
    def test_client_row_follows_the_real_readers(self) -> None:
        from agentwatch.collector.health import collection_status
        self.config({"transcripts": {"auto_import": False}})
        rows = {r["client"]: r for r in collection_status(self.home, load_config(self.home), write=False)}
        self.assertEqual(rows["claude-code"]["state"], "off", "aucun lecteur : ni import automatique ni collecteur")
        _heartbeat(self.home, os.getpid(), 1, sources=["claude"])
        lock = F.FollowLock(str(self.home), "collector")
        self.assertTrue(lock.acquire())
        try:
            rows = {r["client"]: r for r in collection_status(self.home, load_config(self.home), write=False)}
        finally:
            lock.release()
        self.assertNotEqual(rows["claude-code"]["state"], "off", "le collecteur lit les transcripts")

    def test_doctor_writes_nothing_in_the_store(self) -> None:
        sid = "15151515-aaaa-bbbb-cccc-000000000015"
        self.transcript(sid, _turns(sid, 0, 1))
        self.assertEqual(self.main("collect", "--once")[0], 0)
        cache = self.home / "index" / "sessions.json"
        if cache.exists():
            cache.unlink()
        from agentwatch import cli
        with mock.patch.object(cli, "_client_version", return_value=(None, None)):
            self.assertEqual(self.main("doctor")[0], 0)
        self.assertFalse(cache.exists(), "doctor lit l'index sans le reecrire")

    def test_doctor_lists_an_unusable_data_folder(self) -> None:
        bad = self.home.parent / "fichier"
        bad.write_text("x", encoding="utf-8")
        from agentwatch import cli
        import io
        from contextlib import redirect_stderr, redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()), \
                mock.patch.object(cli, "_client_version", return_value=(None, None)):
            cli.main(["--home", str(bad), "doctor"])
        text = out.getvalue()
        self.assertIn("n'est pas un dossier", text)
        self.assertIn("Sante de la collecte : a corriger", text)


# ---------------------------------------------------------------------------------------------- commandes conseillees
class CommandHintTests(unittest.TestCase):
    def setUp(self) -> None:
        C.set_hint_home(None)       # * fixe par chaque `cli.main` des autres tests

    def tearDown(self) -> None:
        C.set_hint_home(None)

    def test_hints_keep_the_data_folder(self) -> None:
        self.assertEqual(C.command("stop"), "agentwatch stop")
        C.set_hint_home(os.path.join("x", "mon dossier"))
        hint = C.command("stop")
        self.assertTrue(hint.startswith("agentwatch --home "), hint)
        self.assertTrue(hint.endswith(" stop"), hint)
        self.assertIn("mon dossier", hint)

    @unittest.skipUnless(os.name == "nt", "guillemets propres a Windows")
    def test_unsafe_windows_folder_is_named_apart(self) -> None:
        self.assertEqual(C.quote_arg("C:\\a b\\"), '"C:\\a b\\\\"')
        self.assertIsNone(C.quote_arg("C:\\100%"))
        C.set_hint_home("C:\\100%")
        self.assertIn("--home <dossier> stop (dossier : C:\\100%", C.command("stop"))


class CollectTests(Fixture):
    def test_continuous_collect_warns_about_compressed_rollouts_before_running(self) -> None:
        with mock.patch.object(RIO, "_backend", None), mock.patch.object(D, "run_follow", return_value=0) as run:
            code, _, err = self.main("collect")
        self.assertEqual(code, 0)
        run.assert_called_once()
        self.assertIn("zstandard", err)


# ---------------------------------------------------------------------------------------------- console et rapports
class ConsoleAndReportTests(Fixture):
    def test_console_session_dates_ignore_import_dated_events(self) -> None:
        delta = SessionDelta("claude-code", "s")
        delta.add({"session_id": "s", "source": "hook"}, 100)
        delta.add({"session_id": "s", "source": "import", "evidence": {"import_source": "usage"}}, 900)
        delta.add({"session_id": "s", "source": "import", "evidence": {"import_source": "claude:transcript"}}, 200)
        self.assertEqual((delta.first, delta.last, delta.count), (100, 200, 3))

    def test_project_filter_matches_a_full_path_under_the_user_folder(self) -> None:
        home = os.path.expanduser("~")
        self.assertTrue(project_matches(os.path.join(home, "Desktop", "proj"), "~/Desktop/proj"))
        self.assertTrue(project_matches("~/Desktop/proj", os.path.join(home, "Desktop", "proj", "sub")))
        self.assertFalse(project_matches(os.path.join(home, "Desktop", "other"), "~/Desktop/proj"))
        self.assertTrue(project_matches("/", "~/x"), "filtre vide une fois normalise")

    def test_provenance_counts_hook_markers_instead_of_saying_no_hook(self) -> None:
        text = L.provenance("transcript", {"claude:transcript": 10, "hook": 3}, "claude-code")["text"]
        self.assertIn("3 evenement(s) de hooks sans appel d'outil", text)
        self.assertNotIn("aucun hook", text)
        self.assertIn("aucun hook", L.provenance("transcript", {"claude:transcript": 10}, "claude-code")["text"])

    def test_transcript_session_coverage_cites_the_transcript(self) -> None:
        sid = "16161616-aaaa-bbbb-cccc-000000000016"
        self.transcript(sid, _turns(sid, 0, 2))
        self.assertEqual(self.main("collect", "--once")[0], 0)
        cfg = load_config(self.home)
        view = load_session(EventStore(self.home, cfg), "claude-code", sid, cfg)
        self.assertEqual(view.collection, "transcript")
        rows = {r["capability"]: r for r in coverage_matrix(view)}
        self.assertEqual({r["source"] for r in rows.values()}, {"transcript"})
        self.assertEqual(rows["exit_code"]["documented"], "absent")
        self.assertNotIn("PreToolUse", " ".join(r["basis"] for r in rows.values()))
        code, md, _ = self.main("report", "--session", sid)
        self.assertEqual(code, 0, md)
        self.assertNotIn("horodatages du rollout", md)
        self.assertNotIn("lecture passive des rollouts", md)


if __name__ == "__main__":
    unittest.main()
