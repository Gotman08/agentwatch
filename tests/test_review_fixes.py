"""Corrections de la revue finale de la version 1 : doublons d'import, arret, doctor, filtres et rapports."""

from __future__ import annotations

import collections
import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agentwatch import cli
from agentwatch.collector import daemon as D
from agentwatch.collector import follow as F
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import transcripts as T
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config, set_hint_home
from agentwatch.console import server as SV
from agentwatch.console.storage import console_lock
from agentwatch.core.session import project_matches
from agentwatch.selftest import Synth


def _assistant(session: str, rid: str, ts: str, text: str = "ok") -> str:
    return json.dumps({"type": "assistant", "sessionId": session, "requestId": rid, "timestamp": ts, "uuid": f"u-{rid}",
                       "cwd": "/proj", "version": "2.1.999",
                       "message": {"id": f"m-{rid}", "model": "claude-x", "content": [{"type": "text", "text": text}],
                                   "stop_reason": "end_turn",
                                   "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3,
                                             "cache_read_input_tokens": 4, "output_tokens": 5}}})


def _user(session: str, ts: str, uuid: str, text: str = "bonjour") -> str:
    return json.dumps({"type": "user", "sessionId": session, "timestamp": ts, "uuid": uuid, "cwd": "/proj",
                       "message": {"role": "user", "content": text}})


def _turns(session: str, first: int, count: int, minute: int = 0) -> list[str]:
    out = []
    for i in range(first, first + count):
        out.append(_user(session, f"2026-11-01T10:{minute + i:02d}:00.000Z", f"q{i}", f"question {i}"))
        out.append(_assistant(session, f"r{i}", f"2026-11-01T10:{minute + i:02d}:05.000Z", f"reponse {i}"))
    return out


def _forget_index() -> None:
    """Oublie l'index des transcripts garde en memoire : comme un nouveau processus."""
    for cache in (T._INDEX_CACHE, T._SAVED_AT, T._DIRTY, T._HOOK_CACHE):
        cache.clear()


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.projects, self.codex = root / "home", root / "projects", root / "codex"
        for d in (self.home, self.projects, self.codex):
            d.mkdir()
        self.config({})
        _forget_index()

    def tearDown(self) -> None:
        _forget_index()
        set_hint_home(None)         # * fixe par `cli.main` : ne pas le laisser aux tests suivants
        self.tmp.cleanup()

    def config(self, extra: dict) -> None:
        cfg = {"transcripts": {"auto_import": True, "claude_projects_dir": str(self.projects), "days": 0},
               "rollouts": {"auto_import": False}, "health": {"codex_sessions_dir": str(self.codex)}}
        for k, v in extra.items():
            cfg[k] = {**cfg.get(k, {}), **v}
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def transcript(self, session: str, lines: list[str], mode: str = "w") -> Path:
        path = self.projects / "C--proj" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode, encoding="utf-8", newline="\n") as fh:
            fh.write("".join(line + "\n" for line in lines))
        return path

    def ids(self, session: str) -> collections.Counter:
        events, _ = EventStore(self.home, load_config(self.home)).read_session_events("claude-code", session)
        return collections.Counter(e["event_id"] for e in events)

    def assertNoDuplicate(self, session: str) -> collections.Counter:
        ids = self.ids(session)
        self.assertTrue(ids)
        self.assertEqual([k for k, n in ids.items() if n > 1], [], "aucun evenement ecrit deux fois")
        return ids


# ---------------------------------------------------------------------------------------------- doublons d'import
class ImportDuplicatesTests(Fixture):
    def known_session(self, sid: str) -> None:
        s = Synth(self.home, session_id=sid)
        s.t = int(time.mktime(time.strptime("2026-11-01 09:59:00", "%Y-%m-%d %H:%M:%S")) * 1e9)
        s.session_start()

    def test_chunked_reads_after_a_full_reimport_write_nothing_twice(self) -> None:
        self.config({"collector": {"chunk_bytes": 2000}})
        sid = "77777777-aaaa-bbbb-cccc-000000000007"
        self.known_session(sid)
        self.transcript(sid, _turns(sid, 0, 12))
        code, out, _ = self.main("import-transcripts", "--session", sid)
        self.assertEqual(code, 0, out)
        before = self.ids(sid)
        code, out, _ = self.main("collect", "--backfill")
        self.assertEqual(code, 0, out)
        self.assertIn("rattrapage termine", out)
        after = self.assertNoDuplicate(sid)
        self.assertLessEqual(len(after) - len(before), 1, "au plus le total de session recalcule")
        self.assertNotIn("dedupe", T.load_index(str(self.home))["sessions"].get(sid, {}), "filtre leve une fois tout lu")

    def test_full_reimport_of_a_followed_session_then_catch_up_writes_nothing_twice(self) -> None:
        sid = "33333333-aaaa-bbbb-cccc-000000000003"
        self.transcript(sid, _turns(sid, 0, 2))
        self.assertEqual(self.main("collect", "--once")[0], 0)
        self.transcript(sid, _turns(sid, 2, 2, minute=5), mode="a")
        code, out, _ = self.main("import-transcripts", "--session", sid)
        self.assertEqual(code, 0, out)
        self.assertTrue(T.load_index(str(self.home))["sessions"][sid].get("dedupe"))
        self.main("sessions")                        # * rattrapage incremental avant la liste
        self.assertEqual(self.main("collect", "--once")[0], 0)
        self.assertNoDuplicate(sid)

    def test_full_reimport_is_refused_while_a_collector_holds_the_lock(self) -> None:
        sid = "55555555-aaaa-bbbb-cccc-000000000005"
        self.known_session(sid)
        self.transcript(sid, _turns(sid, 0, 1))
        lock = F.FollowLock(str(self.home))
        self.assertTrue(lock.acquire())
        try:
            code, _, err = self.main("import-transcripts", "--session", sid)
        finally:
            lock.release()
        self.assertEqual(code, 3)
        self.assertIn("lit deja les transcripts", err)

    def test_index_saved_at_collector_stop_so_a_restart_rewrites_no_marker(self) -> None:
        sid = "66666666-aaaa-bbbb-cccc-000000000006"
        self.transcript(sid, _turns(sid, 0, 1))
        cfg = load_config(self.home)
        store = EventStore(self.home, cfg)
        T.import_changed(str(self.home), cfg, store=store)
        self.transcript(sid, _turns(sid, 1, 1, minute=5), mode="a")
        # * Collecteur continu (`deadline`), moins de index_save_s apres, aucun total de session du : ecriture differee.
        with mock.patch.object(T, "_usage_due", return_value=False):
            T.import_changed(str(self.home), cfg, store=store, deadline=time.monotonic() + 60)
        self.assertIn(store.home_s, T._DIRTY)
        T.flush_index()                                        # * fin du collecteur (Collector._loop, backfill)
        _forget_index()
        out = T.import_changed(str(self.home), cfg, store=store)
        self.assertLessEqual(out["events_written"], 1, "au plus le total de session retenu au passage precedent")
        self.assertNoDuplicate(sid)

    def test_collector_loop_flushes_the_index_before_releasing_its_lock(self) -> None:
        with mock.patch.object(T, "flush_index") as flush:
            stop = threading.Event()
            stop.set()
            D.Collector(self.home, load_config(self.home)).run_forever(stop, interval_s=0.5)
        flush.assert_called()

    def test_transcript_without_any_dated_line_makes_no_phantom_session(self) -> None:
        sid = "11111111-aaaa-bbbb-cccc-000000000001"
        self.transcript(sid, [json.dumps({"type": "summary", "summary": "x", "leafUuid": "l1"}),
                              json.dumps({"type": "file-history-snapshot", "messageId": "m1",
                                          "snapshot": {"messageId": "m1", "timestamp": "2026-01-02T10:00:00.000Z"}})])
        old = "22222222-aaaa-bbbb-cccc-000000000002"
        self.transcript(old, _turns(old, 0, 1))
        self.assertEqual(self.main("collect", "--once")[0], 0)
        self.assertEqual(EventStore(self.home, load_config(self.home)).find_session(sid, "claude-code"), [])
        rows = json.loads(self.main("sessions", "--json")[1])
        self.assertEqual([r["session_id"] for r in rows], [old])

    def test_session_marker_without_timestamps_takes_the_file_date(self) -> None:
        row = {"kind": "main", "path": "/x/s.jsonl", "mtime_ns": 1_700_000_000_000_000_000, "agent_id": None, "key": "k"}
        summ = {"requests": 1, "totals": {}, "total_tokens": 1, "observed_tokens": 1,
                "usage_coverage": {"requests": 1, "status": "complete"}, "model": None}
        evs = T.session_usage_events("s", [(row, {}, summ)], b"k" * 32, load_config(self.home))
        self.assertEqual(evs[0]["received_time_ns"], row["mtime_ns"])


# ---------------------------------------------------------------------------------------------- arret et relance
class StopTests(Fixture):
    def test_stop_ignores_a_one_shot_lock_and_leaves_no_stop_request(self) -> None:
        lock = F.FollowLock(str(self.home))
        self.assertTrue(lock.acquire())
        try:
            code, out, _ = self.main("stop", "--port", "1")
        finally:
            lock.release()
        self.assertEqual(code, 0)
        self.assertIn("import ponctuel", out)
        self.assertIsNone(F.stop_requested(str(self.home)))

    def test_stop_stops_a_separate_collector_quickly(self) -> None:
        stop = threading.Event()
        result: dict = {}
        thread = threading.Thread(target=lambda: result.update(D.Collector(self.home, load_config(self.home))
                                                               .run_forever(stop, interval_s=0.5)))
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and D.collector_status(self.home)["state"] != "running":
                time.sleep(0.1)
            t0 = time.monotonic()
            code, out, _ = self.main("stop", "--port", "1")
            elapsed = time.monotonic() - t0
        finally:
            stop.set()
            thread.join(20)
        self.assertEqual(code, 0, out)
        self.assertIn("suivi continu : arrete (arret demande : agentwatch stop)", out)
        self.assertLess(elapsed, 10)
        self.assertIsNone(F.stop_requested(str(self.home)))

    def test_stop_refuses_to_stop_only_the_collector_of_a_silent_console(self) -> None:
        with console_lock(self.home / "console"), mock.patch.object(SV, "find_console", return_value=None):
            code, _, err = self.main("stop")
        self.assertEqual(code, 4)
        self.assertIn("ne repond pas", err)
        self.assertIsNone(F.stop_requested(str(self.home)))

    def test_find_console_retries_a_busy_console_while_it_holds_its_folder(self) -> None:
        state = str((self.home / "console").resolve())
        answers = iter([None, None, {"app": "agentwatch-console", "pid": 1, "port": 5999, "state_dir": state}])
        with console_lock(self.home / "console"), \
                mock.patch.object(SV, "running_console", side_effect=lambda *_a, **_k: next(answers, None)):
            found = SV.find_console(self.home, 5999, wait_s=5)
        self.assertEqual(found["port"], 5999)
        self.assertFalse(SV.console_held(self.home), "verrou rendu")
        with mock.patch.object(SV, "running_console", return_value=None):
            t0 = time.monotonic()
            self.assertIsNone(SV.find_console(self.home, 5999, wait_s=5))
            self.assertLess(time.monotonic() - t0, 1, "dossier libre : aucune attente")

    def test_start_waits_for_a_console_that_is_shutting_down(self) -> None:
        with console_lock(self.home / "console"), mock.patch.object(SV, "RESTART_WAIT_S", 1.0), \
                mock.patch.object(SV, "running_console", return_value=None), \
                mock.patch("builtins.print") as printed:
            code = SV.run_console(self.home, port=5999, open_browser=False, with_collector=False)
        self.assertEqual(code, 2)
        said = " ".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("precedente s'arrete", said)
        self.assertIn("Reessayez", said)

    def test_console_lock_probe_creates_nothing(self) -> None:
        missing = self.home / "absent"
        self.assertFalse(SV.console_held(missing))
        self.assertFalse(F.is_running(str(missing)))
        self.assertFalse(missing.exists())

    def test_port_hint_is_a_full_command(self) -> None:
        with mock.patch.object(SV, "running_console", return_value=None), \
                mock.patch.object(SV, "next_free_port", return_value=5331):
            self.assertIn("agentwatch start --port 5331", SV.port_message(5330))


# ---------------------------------------------------------------------------------------------- doctor et sante
class DoctorTests(Fixture):
    def test_doctor_creates_no_data_folder(self) -> None:
        missing = self.home.parent / "nohome"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(cli, "_client_version", return_value=(None, None)):
            self.assertEqual(cli.main(["--home", str(missing), "doctor"]), 0)
        self.assertFalse(missing.exists(), out.getvalue())
        self.assertIn("Collecteur continu : never", out.getvalue())

    def test_claude_row_is_ok_without_transcripts_when_reading_is_on(self) -> None:
        from agentwatch.collector.health import collection_status
        rows = {r["client"]: r for r in collection_status(self.home, load_config(self.home))}
        self.assertEqual((rows["claude-code"]["state"], rows["claude-code"]["code"]), ("ok", "no_activity"))
        self.config({"transcripts": {"auto_import": False}, "collector": {"sources": ["codex"]}})
        rows = {r["client"]: r for r in collection_status(self.home, load_config(self.home))}
        self.assertEqual(rows["claude-code"]["state"], "off")

    def test_doctor_summary_follows_the_client_rows(self) -> None:
        sid = "88888888-aaaa-bbbb-cccc-000000000008"
        self.transcript(sid, _turns(sid, 0, 1))
        with mock.patch.object(cli, "_client_version", return_value=(None, None)):
            code, out, _ = self.main("doctor")
        self.assertEqual(code, 0)
        self.assertIn("claude-code : stale", out)
        self.assertIn("Sante de la collecte : a corriger :", out)
        self.assertIn("! claude-code (stale) :", out)
        self.assertNotIn("rien a signaler", out)
        self.assertNotIn("sans jamais lancer ni interroger les clients", out)

    def test_interrupted_backfill_is_reported(self) -> None:
        (self.home / "import").mkdir()
        (self.home / "import" / "collector.json").write_text(json.dumps(
            {"kind": "collector", "pid": 1, "started_epoch": time.time() - 60, "last_tick_epoch": time.time() - 50,
             "backfill": {"done": False}, "stopped": {"time": "x", "reason": "arret demande : agentwatch stop"}}),
            encoding="utf-8")
        _, _, err = self.main("sessions")
        self.assertIn("historique pas encore entierement lu", err)
        with mock.patch.object(cli, "_client_version", return_value=(None, None)):
            _, out, _ = self.main("doctor")
        self.assertIn("historique pas encore entierement lu", out)
        self.assertNotIn("rattrape ;", out)

    def test_first_run_notice_goes_to_the_console_and_only_before_any_read(self) -> None:
        with mock.patch("agentwatch.console.server.run_console", return_value=0) as run:
            self.main("start", "--no-browser")
        self.assertIn("Premier lancement", run.call_args.kwargs["notice"])
        sid = "99999999-aaaa-bbbb-cccc-000000000009"
        self.transcript(sid, _turns(sid, 0, 1))
        self.main("collect", "--once")
        with mock.patch("agentwatch.console.server.run_console", return_value=0) as run:
            self.main("start", "--no-browser")
        self.assertIsNone(run.call_args.kwargs["notice"])


# ---------------------------------------------------------------------------------------------- commandes
class CommandTests(Fixture):
    def test_project_filter_accepts_windows_paths(self) -> None:
        self.assertTrue(project_matches("C:\\proj", "C:\\proj"))
        self.assertTrue(project_matches("c:/PROJ", "C:\\proj\\"))
        self.assertTrue(project_matches(None, "x"))
        self.assertFalse(project_matches("other", "C:\\proj"))
        for i in range(2):
            s = Synth(self.home, session_id=f"mcp-{i}")
            s.t = time.time_ns() - (i + 1) * 3600 * 10**9
            s.session_start(); s.user_prompt(); s.mcp("srv", "lookup", {"id": "1"}, text="r"); s.stop()
        needle = s.cwd.replace("/", "\\")
        code, out, _ = self.main("mcp", "--project", needle, "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["sessions_read"], 2)

    def test_collect_reports_compressed_rollouts_it_cannot_read(self) -> None:
        day = self.codex / "2026" / "12" / "07"
        day.mkdir(parents=True)
        (day / "rollout-2026-12-07T10-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd")
        with mock.patch.object(RIO, "_backend", None):
            code, out, err = self.main("collect", "--backfill")
        self.assertEqual(code, 0)
        self.assertIn("1 rollout(s) .zst non lu(s)", out)
        self.assertIn("termine sans les rollouts .zst", out)
        self.assertIn("zstandard", err)

    def test_sessions_rank_real_activity_before_import_only_sessions(self) -> None:
        real = Synth(self.home, session_id="s-real")
        real.t = time.time_ns() - 5 * 3600 * 10**9
        real.session_start(); real.read("a.py")
        usage = self.home.parent / "usage.jsonl"
        usage.write_text("".join(json.dumps({"client": "claude-code", "session_id": f"imported-{i}", "scope": "session",
                                             "input_tokens": 10, "output_tokens": 5, "source": "x"}) + "\n"
                                 for i in range(5)), encoding="utf-8")
        self.assertEqual(self.main("import-usage", str(usage))[0], 0)
        _, out, _ = self.main("sessions", "--limit", "3")
        listed = [line.split()[1] for line in out.splitlines() if line.startswith("claude-code")]
        self.assertEqual(listed[0], "s-real")
        _, out, _ = self.main("report", "--latest", "--format", "json")
        self.assertEqual(json.loads(out)["session"]["session_id"], "s-real")

    def test_prune_preview_suggests_the_same_folder(self) -> None:
        old = Synth(self.home, session_id="old-session")
        old.t = int((time.time() - 40 * 86400) * 1e9)
        old.session_start(); old.read("a.py")
        code, out, _ = self.main("prune", "--days", "30", "--dry-run")
        self.assertEqual(code, 0)
        from agentwatch.config import quote_arg
        self.assertIn(f"agentwatch --home {quote_arg(str(self.home))} prune --days 30", out)

    def test_transcript_only_report_names_its_source_and_version(self) -> None:
        sid = "aaaaaaaa-aaaa-bbbb-cccc-00000000000a"
        self.transcript(sid, _turns(sid, 0, 2))
        self.assertEqual(self.main("collect", "--once")[0], 0)
        code, md, _ = self.main("report", "--session", sid)
        self.assertEqual(code, 0, md)
        self.assertIn("transcripts Claude Code lus passivement", md)
        self.assertIn("2.1.999 (ecrite par le client dans les lignes du transcript)", md)
        self.assertNotIn("lors de `configure`", md)
        self.assertNotIn("origine des appels non etablie", md)


# ---------------------------------------------------------------------------------------------- reglages
class SettingsTests(Fixture):
    def test_legacy_console_limit_is_read_until_the_new_key_is_written(self) -> None:
        from agentwatch.console.worker import settings
        (self.home / "config.json").write_text(json.dumps({"console_analysis_event_limit": 200}), encoding="utf-8")
        self.assertEqual(settings(load_config(self.home))["event_limit"], 200)
        (self.home / "config.json").write_text(json.dumps({"console_analysis_event_limit": 200,
                                                           "console": {"analysis_event_limit": 300}}), encoding="utf-8")
        self.assertEqual(settings(load_config(self.home))["event_limit"], 300)

    def test_ignored_collector_values_are_reported(self) -> None:
        warnings = D.settings_warnings({"collector": {"chunk_bytes": -1, "sources": ["claude", "x"],
                                                      "idle_interval_s": "5"}})
        self.assertEqual(len(warnings), 2, warnings)
        self.assertIn("collector.chunk_bytes invalide", warnings[0] + warnings[1])

    def test_example_config_matches_the_defaults(self) -> None:
        from agentwatch.config import DEFAULTS
        example = Path(__file__).resolve().parent.parent / "examples" / "config" / "agentwatch.config.example.json"
        defaults = json.loads(json.dumps(DEFAULTS))
        defaults["rollouts"]["auto_import"] = defaults["transcripts"]["auto_import"] = True   # * coupes par tests/__init__
        # * Depend de la plateforme (vrai sous Windows) : absent de l'exemple, sinon il l'imposerait partout.
        del defaults["case_insensitive_paths"]
        self.assertEqual(json.loads(example.read_text(encoding="utf-8")), defaults)


if __name__ == "__main__":
    unittest.main()
