"""Commandes de la version 1 : lancement par defaut, collecteur, rattrapage, prune, mcp, proposals, classement."""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agentwatch import cli
from agentwatch.collector import follow as F
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.selftest import Synth


def _transcript_line(session: str, request: str, ts: str) -> str:
    return json.dumps({"type": "assistant", "sessionId": session, "requestId": request, "timestamp": ts,
                       "uuid": f"u-{request}", "cwd": "/proj",
                       "message": {"id": f"m-{request}", "model": "synthetic", "content": [{"type": "text", "text": "ok"}],
                                   "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3,
                                             "cache_read_input_tokens": 4, "output_tokens": 5}}})


class CliV1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.projects = root / "projects"
        self.codex = root / "codex"
        for d in (self.home, self.projects, self.codex):
            d.mkdir()
        self._config({})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _config(self, extra: dict) -> None:
        cfg = {"transcripts": {"auto_import": False, "claude_projects_dir": str(self.projects)},
               "rollouts": {"auto_import": False}, "health": {"codex_sessions_dir": str(self.codex)}}
        for k, v in extra.items():
            cfg[k] = {**cfg.get(k, {}), **v}
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def _main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def _transcript(self, session: str = "tx-session") -> None:
        folder = self.projects / "proj"
        folder.mkdir(exist_ok=True)
        now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        (folder / f"{session}.jsonl").write_text(_transcript_line(session, "r1", now) + "\n", encoding="utf-8")

    # ------------------------------------------------------------------ lancement
    def test_no_command_starts_collector_and_console_with_browser(self) -> None:
        with mock.patch("agentwatch.console.server.run_console", return_value=0) as run:
            code, out, _ = self._main()
        self.assertEqual(code, 0)
        kw = run.call_args.kwargs
        self.assertEqual((kw["port"], kw["open_browser"], kw["with_collector"]), (5330, True, True))
        self.assertEqual(Path(kw["home"]), self.home)
        self.assertIn("Premier lancement", kw["notice"])     # * affiche par la console, apres son adresse

    def test_start_and_console_flags(self) -> None:
        with mock.patch("agentwatch.console.server.run_console", return_value=0) as run:
            self.assertEqual(self._main("start", "--port", "5999", "--no-browser", "--no-collector")[0], 0)
            kw = run.call_args.kwargs
            self.assertEqual((kw["port"], kw["open_browser"], kw["with_collector"]), (5999, False, False))
            # * Ancien nom : memes options, anciennes options acceptees sans effet.
            self.assertEqual(self._main("console", "--state-dir", "x", "--project-dir", "y", "--no-browser")[0], 0)
            kw = run.call_args.kwargs
            self.assertEqual((kw["open_browser"], kw["with_collector"]), (False, True))

    # ------------------------------------------------------------------ collecte
    def test_collect_once_reads_claude_transcripts_without_hooks(self) -> None:
        self._transcript()
        code, out, _ = self._main("collect", "--once")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"claude : 1 fichier\(s\) lu\(s\), [1-9]\d* evenement\(s\)")
        self.assertTrue(EventStore(self.home, load_config(self.home)).find_session("tx-session", "claude-code"))

    def test_collect_once_refuses_when_another_collector_holds_the_lock(self) -> None:
        lock = F.FollowLock(str(self.home))
        self.assertTrue(lock.acquire())
        try:
            code, _, err = self._main("collect", "--once")
        finally:
            lock.release()
        self.assertEqual(code, 3)
        self.assertIn("un autre collecteur", err)

    def test_catch_up_reads_new_transcripts_before_sessions_unless_the_collector_runs(self) -> None:
        self._config({"transcripts": {"auto_import": True}})
        self._transcript("first")
        lock = F.FollowLock(str(self.home))
        self.assertTrue(lock.acquire())
        try:
            self._main("sessions")
        finally:
            lock.release()
        store = EventStore(self.home, load_config(self.home))
        self.assertEqual(store.find_session("first", "claude-code"), [], "collecteur actif : il lit, pas la commande")
        code, out, err = self._main("sessions")
        self.assertEqual(code, 0)
        self.assertIn("transcripts Claude Code", err)
        self.assertIn("first", out)
        # * Deuxieme passage : rien de nouveau, rien n'est relu.
        _, _, err2 = self._main("sessions")
        self.assertNotIn("transcripts Claude Code", err2)

    def test_import_transcripts_all_discovers_sessions_never_seen(self) -> None:
        self._transcript("disk-only")
        code, out, _ = self._main("import-transcripts", "--all")
        self.assertEqual(code, 0, out)
        self.assertIn("1 lu(s)", out)
        self.assertTrue(EventStore(self.home, load_config(self.home)).find_session("disk-only", "claude-code"))

    def test_session_without_request_keeps_its_own_time_not_the_import_time(self) -> None:
        folder = self.projects / "proj"
        folder.mkdir()
        old = "2026-01-05T10:00:00.000Z"
        (folder / "quiet.jsonl").write_text(json.dumps({
            "type": "user", "sessionId": "quiet", "timestamp": old, "uuid": "u1", "cwd": "/proj",
            "message": {"role": "user", "content": "bonjour"}}) + "\n", encoding="utf-8")
        self.assertEqual(self._main("collect", "--once")[0], 0)
        store = EventStore(self.home, load_config(self.home))
        (client, skey), = store.find_session("quiet", "claude-code")
        events, _ = store.read_session_events(client, skey)
        self.assertTrue(events)
        limit_ns = int(time.mktime(time.strptime("2026-01-06", "%Y-%m-%d")) * 1e9)
        self.assertTrue(all((e.get("received_time_ns") or 0) < limit_ns for e in events),
                        [(e.get("phase"), e.get("received_time")) for e in events])

    def test_sessions_lists_most_recent_first_with_limit_and_cache(self) -> None:
        for i in range(4):
            s = Synth(self.home, session_id=f"s-{i}")
            s.t = time.time_ns() - (10 - i) * 3600 * 10**9
            s.session_start(); s.read("a.py")
        code, out, _ = self._main("sessions", "--limit", "2")
        self.assertEqual(code, 0)
        listed = [line.split()[1] for line in out.splitlines() if line.startswith("claude-code")]
        self.assertEqual(listed, ["s-3", "s-2"])
        self.assertIn("2 session(s) plus ancienne(s)", out)
        self.assertTrue((self.home / "index" / "session-rows.json").is_file())
        # * Une session modifiee est relue (le cache suit son resume) ; --all liste tout.
        s = Synth(self.home, session_id="s-0")
        s.t = time.time_ns()
        s.read("b.py")
        code, out, _ = self._main("sessions", "--all")
        listed = [line.split()[1] for line in out.splitlines() if line.startswith("claude-code")]
        self.assertEqual(listed[0], "s-0")
        self.assertEqual(len(listed), 4)
        rows = json.loads(self._main("sessions", "--json")[1])
        self.assertEqual(len(rows), 4)
        self.assertEqual(next(r for r in rows if r["session_id"] == "s-0")["events"], 5, "debut + 2 lectures (pre et post)")

    # ------------------------------------------------------------------ retention
    def test_prune_dry_run_lists_then_prune_removes_on_event_time(self) -> None:
        old = Synth(self.home, session_id="old-session")
        old.t = int((time.time() - 40 * 86400) * 1e9)
        old.session_start(); old.read("a.py")
        recent = Synth(self.home, session_id="recent-session")
        recent.t = time.time_ns() - 3600 * 10**9
        recent.session_start(); recent.read("b.py")
        code, out, _ = self._main("prune", "--days", "30", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("1 session(s) a supprimer (dry-run : rien n'est supprime)", out)
        self.assertIn("old-session", out)
        self.assertNotIn("recent-session", out)
        store = EventStore(self.home, load_config(self.home))
        self.assertEqual(len(store.find_session("old-session")), 1, "dry-run : rien n'est supprime")
        code, out, _ = self._main("prune", "--days", "30")
        self.assertIn("1 session(s) supprimee(s)", out)
        self.assertEqual(store.find_session("old-session"), [])
        self.assertEqual(len(store.find_session("recent-session")), 1)
        with self.assertRaises(SystemExit):
            self._main("prune", "--days", "0")

    # ------------------------------------------------------------------ rapports
    def _sessions_with_mcp(self, n: int = 3) -> None:
        for i in range(n):
            s = Synth(self.home, session_id=f"mcp-{i}")
            s.t = time.time_ns() - (i + 1) * 3600 * 10**9
            s.session_start(); s.user_prompt()
            for _ in range(2):
                s.mcp("srv", "lookup", {"id": "1"}, text="result")
                s.read("a.py", "x")
                s.grep("x", ".", ["a.py"])
            s.stop()

    def test_mcp_rollup_across_sessions(self) -> None:
        self._sessions_with_mcp()
        code, out, _ = self._main("mcp", "--format", "json")
        self.assertEqual(code, 0)
        rollup = json.loads(out)
        self.assertEqual(rollup["sessions_read"], 3)
        self.assertIn("srv", out)
        code, md, _ = self._main("mcp", "--session", "mcp-0")
        self.assertEqual(code, 0)
        self.assertIn("srv", md)

    def test_proposals_report_and_unknown_draft(self) -> None:
        self._sessions_with_mcp()
        code, out, _ = self._main("proposals", "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["sessions_analysed"], 3)
        code, _, err = self._main("proposals", "--draft", "999")
        self.assertEqual(code, 2)
        self.assertIn("motif introuvable", err)

    def test_proposals_draft_is_written_under_exports(self) -> None:
        self._sessions_with_mcp()
        code, out, _ = self._main("proposals", "--format", "json")
        patterns = json.loads(out)["patterns"]
        if not patterns:
            self.skipTest("aucun motif repete sur ces sessions synthetiques")
        code, out, _ = self._main("proposals", "--draft", "1")
        self.assertEqual(code, 0, out)
        written = [Path(line.split(" : ", 1)[1]) for line in out.splitlines() if line.startswith("brouillon ecrit : ")]
        self.assertTrue(written)
        for p in written:
            self.assertTrue(p.is_file())
            self.assertIn(str(self.home / "exports" / "proposals"), str(p))

    def test_report_rank_option(self) -> None:
        self._sessions_with_mcp(1)
        code, out, _ = self._main("report", "--session", "mcp-0", "--format", "json", "--rank", "confidence")
        self.assertEqual(code, 0)
        js = json.loads(out)
        self.assertEqual(js["ranking"], "confidence")
        self.assertEqual(js["report_version"], "1.2")
        js = json.loads(self._main("report", "--session", "mcp-0", "--format", "json")[1])
        self.assertEqual(js["ranking"], "recoverable")

    def test_doctor_reports_zstd_collector_and_collection_per_client(self) -> None:
        code, out, _ = self._main("doctor")
        self.assertEqual(code, 0)
        self.assertIn("Rollouts Codex compresses (.jsonl.zst)", out)
        self.assertIn("Collecteur continu : never", out)
        self.assertIn("Collecte par client :", out)
        self.assertIn("Transcripts Claude Code : lecture passive", out)


if __name__ == "__main__":
    unittest.main()
