"""Tests : chemin des hooks Claude Code (adaptateur, ingestion, installateur).

# * Payloads SYNTHETIQUES ecrits d'apres la documentation officielle des hooks (relue le 2026-12-07) et d'apres les
#   cles des payloads reels du depot de sauvegarde (PostToolUseFailure : `duration_ms` ; SessionStart de reprise).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from agentwatch.adapters import AdapterContext, get_adapter
from agentwatch.adapters.base import classify_failure
from agentwatch.collector import inventory as INV
from agentwatch.collector import salvage as SV
from agentwatch.collector.ingest import ingest_payload
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import build_session
from agentwatch.installer import claude_code as IC
from agentwatch.installer import common as C

ROOT = Path(__file__).resolve().parent.parent
ENTRY = ROOT / "agentwatch" / "hook_entry.py"
HOME_DIR = os.path.expanduser("~").replace("\\", "/")


def _base(event: str, **kw) -> dict:
    return {"session_id": "sess-h", "transcript_path": f"{HOME_DIR}/.claude/projects/P/sess-h.jsonl",
            "cwd": "C:/work/proj", "permission_mode": "auto", "hook_event_name": event, **kw}


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = load_config(self.home)
        self.ns = 1_800_000_000_000_000_000

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def ingest(self, payload: dict, client: str = "claude-code") -> dict:
        path, incident = ingest_payload(payload, client, self.home, self.cfg, started_ns=self.ns)
        self.ns += 50_000_000
        self.assertIsNone(incident)
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def events(self) -> list[dict]:
        store = EventStore(self.home, self.cfg)
        out: list[dict] = []
        for c, skey, _ in store.iter_sessions():
            out += store.read_session_events(c, skey)[0]
        return sorted(out, key=lambda e: e["received_time_ns"])


class FailureStatusTests(unittest.TestCase):
    def test_connection_refused_is_an_error_not_a_denial(self) -> None:
        for text in ("connect ECONNREFUSED 127.0.0.1:5330", "Error: connection refused by peer",
                     "Failed: localhost refused to connect", "Exit code 7: connection refused",
                     "Exit code 255\nuser@host: Permission denied (publickey,password).",
                     "Search failed - ripgrep rejected the pattern", "certificate rejected"):
            self.assertEqual(classify_failure(text)[0], S.STATUS_ERROR, text)

    def test_client_refusals_are_denied(self) -> None:
        for text in ("Permission for this action was denied by the Claude Code auto mode classifier. Reason: [x]",
                     "Permission for this command was denied by a built-in Claude Code safety check, not by the user. "
                     "Use a timeout instead.",
                     "Permission to use Bash with command rm -rf x has been denied.",
                     "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit)",
                     "The server-side auto mode classifier gave no verdict for Bash: a hook changed this call's input",
                     "<tool_use_error>Blocked: sleep 30 followed by: cat out.txt</tool_use_error>",
                     "Claude requested permissions to use Bash, but you haven't granted it yet.",
                     "Remove-Item on system path 'C:/' is blocked. This path is protected from removal."):
            status, basis = classify_failure(text)
            self.assertEqual(status, S.STATUS_DENIED, text)
            self.assertIn("refusal", basis)

    def test_timeouts_and_interrupts(self) -> None:
        self.assertEqual(classify_failure("Exit code 143\nCommand timed out after 2m 0s")[0], S.STATUS_TIMEOUT)
        self.assertEqual(classify_failure("Error: Request timed out")[0], S.STATUS_TIMEOUT)
        self.assertEqual(classify_failure("Exit code 1\nconnect timeout -> retry\nFAILED")[0], S.STATUS_ERROR,
                         "un mot 'timeout' dans la sortie d'une commande n'est pas un delai du client")
        self.assertEqual(classify_failure("anything", True)[0], S.STATUS_INTERRUPTED)
        self.assertEqual(classify_failure({"code": 1})[0], S.STATUS_ERROR)


class ClaudeAdapterTests(_StoreCase):
    def test_failure_keeps_client_duration_and_status(self) -> None:
        ev = self.ingest(_base("PostToolUseFailure", tool_name="Bash", tool_input={"command": "curl http://x"},
                               tool_use_id="toolu_f", error="connect ECONNREFUSED 127.0.0.1:80", is_interrupt=False,
                               duration_ms=4187, effort={"level": "high"}))
        self.assertEqual((ev["duration_ms"], ev["duration_source"]), (4187, "client"))
        self.assertEqual(ev["status"], S.STATUS_ERROR)
        self.assertEqual(ev["evidence"]["effort"], "high")

    def test_session_start_keeps_resume_numbers_only(self) -> None:
        ev = self.ingest(_base("SessionStart", source="resume", model="claude-opus-5", session_title="secret plan",
                               seconds_since_last_response=5400, context_tokens=182340,
                               prompt_cache_likely_expired=True, estimated_cache_write_usd=1.1396))
        meta = ev["session_meta"]
        self.assertEqual((meta["context_tokens"], meta["seconds_since_last_response"]), (182340, 5400))
        self.assertIs(meta["prompt_cache_likely_expired"], True)
        self.assertAlmostEqual(meta["estimated_cache_write_usd"], 1.1396)
        self.assertTrue(meta["transcript_path"].startswith("~/"), meta["transcript_path"])
        self.assertNotIn("secret plan", json.dumps(ev))
        bad = self.ingest(_base("SessionStart", source="resume", context_tokens="182340", prompt_cache_likely_expired="yes"))
        self.assertNotIn("context_tokens", bad["session_meta"])
        self.assertNotIn("prompt_cache_likely_expired", bad["session_meta"])

    def test_post_compact_keeps_summary_length_never_text(self) -> None:
        ev = self.ingest(_base("PostCompact", trigger="manual", compact_summary="Resume tres prive de la conversation"))
        self.assertEqual(ev["session_meta"]["compact_type"], "manual")
        self.assertEqual(ev["session_meta"]["summary_chars"], 36)
        self.assertNotIn("tres prive", json.dumps(ev))

    def test_subagent_stop_transcript_path_and_background_tasks(self) -> None:
        long_project = "C--Users-x-" + "p" * 220
        rel = f"{long_project}/sess-h/subagents/agent-def456.jsonl"
        ev = self.ingest(_base("SubagentStop", agent_id="def456", agent_type="Explore", stop_hook_active=False,
                               agent_transcript_path=f"{HOME_DIR}/.claude/projects/{rel}",
                               last_assistant_message="Analyse terminee, rien de secret",
                               background_tasks=[{"id": "t1", "type": "shell", "status": "running", "command": "tail -f secret.log"},
                                                 {"id": "t2", "type": "cloud session", "status": "running", "description": "x"}],
                               session_crons=[{"id": "c1", "schedule": "0 9 * * 1-5", "prompt": "check build"}],
                               effort="medium"))
        meta = ev["session_meta"]
        self.assertEqual(meta["agent_transcript_path"], rel, "relatif a ~/.claude/projects, jamais tronque a 200")
        self.assertEqual(meta["background_tasks"], 2)
        self.assertEqual(meta["background_task_types"], {"shell": 1, "cloud session": 1})
        self.assertEqual((meta["session_crons"], meta["last_message_chars"], meta["effort"]), (1, 32, "medium"))
        self.assertIs(ev["evidence"]["stop_hook_active"], False)
        dumped = json.dumps(ev)
        for leaked in ("secret.log", "check build", "rien de secret"):
            self.assertNotIn(leaked, dumped)
        outside = self.ingest(_base("SubagentStop", agent_id="a2", agent_transcript_path=f"{HOME_DIR}/elsewhere/agent-a2.jsonl"))
        self.assertEqual(outside["session_meta"]["agent_transcript_path"], "~/elsewhere/agent-a2.jsonl", "autre chemin : masque")
        tilde = self.ingest(_base("SubagentStop", agent_id="a3", agent_transcript_path="~/.claude/projects/P/s/subagents/agent-a3.jsonl"))
        self.assertEqual(tilde["session_meta"]["agent_transcript_path"], "P/s/subagents/agent-a3.jsonl")

    def test_stop_keeps_background_count(self) -> None:
        ev = self.ingest(_base("Stop", stop_hook_active=True, last_assistant_message="fini", background_tasks=[],
                               session_crons=[], effort={"level": "xhigh"}))
        self.assertEqual(ev["session_meta"], {"background_tasks": 0, "session_crons": 0, "last_message_chars": 4, "effort": "xhigh"})
        self.assertIs(ev["evidence"]["stop_hook_active"], True)

    def test_agent_prompt_fingerprint_and_description_length(self) -> None:
        prompt = "Trouve tous les appels a la fonction privee XYZ dans le depot"
        pre = self.ingest(_base("PreToolUse", tool_name="Agent", tool_use_id="toolu_a1",
                                tool_input={"description": "Chercher XYZ", "prompt": prompt, "subagent_type": "Explore"}))
        again = self.ingest(_base("PreToolUse", tool_name="Task", tool_use_id="toolu_a2",
                                  tool_input={"description": "Autre", "prompt": "  " + prompt.replace(" ", "\n  ") + "\n"}))
        other = self.ingest(_base("PreToolUse", tool_name="Agent", tool_use_id="toolu_a3",
                                  tool_input={"description": "Chercher XYZ", "prompt": prompt + " et ABC"}))
        p = pre["params"]
        self.assertEqual((p["prompt_chars"], p["description_chars"], p["subagent_type"]), (len(prompt), 12, "Explore"))
        self.assertRegex(p["prompt_fp"], r"^[0-9a-f]{16}$")
        self.assertEqual(again["params"]["prompt_fp"], p["prompt_fp"], "meme prompt aux espaces pres : meme empreinte")
        self.assertNotEqual(other["params"]["prompt_fp"], p["prompt_fp"])
        self.assertEqual(pre["input_fingerprint"]["method"], S.FINGERPRINT_METHOD_HMAC)
        self.assertNotIn("fonction privee", json.dumps(pre))
        self.assertNotIn("Chercher", json.dumps(pre))

    def test_mcp_server_object_preferred_over_tool_name(self) -> None:
        plain = self.ingest(_base("PreToolUse", tool_name="mcp__github__get_issue", tool_use_id="m1", tool_input={"n": 1},
                                  mcp_server={"name": "github", "source": "user"}))
        self.assertEqual((plain["mcp_server"], plain["mcp_tool"]), ("github", "get_issue"))
        self.assertEqual((plain["evidence"]["mcp_server_source"], plain["evidence"]["mcp_server_name"]), ("user", "github"))
        plugin = self.ingest(_base("PostToolUse", tool_name="mcp__plugin_data_amplitude__query", tool_use_id="m2",
                                   tool_input={}, tool_response={"content": [{"type": "text", "text": "ok"}], "isError": False},
                                   mcp_server={"name": "plugin:data:amplitude", "source": "plugin"}, duration_ms=12))
        # * Une seule cle par serveur : celle du prefixe, comme les transcripts et l'inventaire ; le nom du payload en preuve.
        self.assertEqual((plugin["mcp_server"], plugin["mcp_tool"]), ("plugin_data_amplitude", "query"))
        self.assertEqual(plugin["evidence"]["mcp_server_name"], "plugin:data:amplitude")
        self.assertEqual(plugin["target"], "mcp:plugin_data_amplitude/query")
        self.assertEqual(INV.mcp_server_of("mcp__plugin_data_amplitude__query"), plugin["mcp_server"])
        legacy = self.ingest(_base("PreToolUse", tool_name="mcp__codegraph__codegraph_explore", tool_use_id="m3", tool_input={}))
        self.assertEqual((legacy["mcp_server"], legacy["mcp_tool"]), ("codegraph", "codegraph_explore"))
        self.assertNotIn("mcp_server_basis", legacy["evidence"])

    def test_notification_and_permission_request_markers(self) -> None:
        note = self.ingest(_base("Notification", message="Claude needs your permission to run secret-cmd",
                                 title="Permission", notification_type="permission_prompt"))
        self.assertEqual(note["phase"], S.PHASE_ACTIVITY)
        self.assertEqual(note["session_meta"], {"kind": "notification", "notification_type": "permission_prompt",
                                                "message_chars": 46, "title_chars": 10})
        self.assertNotIn("secret-cmd", json.dumps(note))
        tool_input = {"command": "rm -rf node_modules", "description": "Remove"}
        pre = self.ingest(_base("PreToolUse", tool_name="Bash", tool_input=tool_input, tool_use_id="toolu_p"))
        req = self.ingest(_base("PermissionRequest", tool_name="Bash", tool_input=tool_input,
                                permission_suggestions=[{"type": "addRules", "behavior": "allow"}]))
        meta = req["session_meta"]
        self.assertEqual((req["phase"], meta["kind"], meta["tool_name"], meta["suggestions"]),
                         (S.PHASE_ACTIVITY, "permission_request", "Bash", 1))
        self.assertEqual(meta["input_fp"], pre["input_fingerprint"]["value"], "rattachable a l'appel ouvert")
        self.assertNotIn("node_modules", json.dumps(meta))

    def test_permission_denied_closes_the_call_as_denied(self) -> None:
        self.ingest(_base("PreToolUse", tool_name="Bash", tool_input={"command": "rm -rf /tmp/x"}, tool_use_id="toolu_d"))
        den = self.ingest(_base("PermissionDenied", tool_name="Bash", tool_input={"command": "rm -rf /tmp/x"},
                                tool_use_id="toolu_d", reason="[Irreversible Local Destruction] deletes files"))
        self.assertEqual((den["phase"], den["status"], den["evidence"]["denial_category"]),
                         (S.PHASE_FAILURE, S.STATUS_DENIED, "Irreversible Local Destruction"))
        view = build_session(self.events(), self.cfg)
        call = next(c for c in view.calls if c.call_id == "toolu_d")
        self.assertTrue(call.has_end)
        self.assertEqual(call.status, S.STATUS_DENIED)

    def test_hook_markers_reach_correlated_view(self) -> None:
        self.ingest(_base("Notification", message="x", notification_type="idle_prompt"))
        self.ingest(_base("Stop", background_tasks=[{"type": "subagent"}], effort={"level": "low"}))
        view = build_session(self.events(), self.cfg)
        kinds = {(m.phase, m.meta.get("kind") or m.meta.get("background_tasks")) for m in view.markers}
        self.assertIn((S.PHASE_ACTIVITY, "notification"), kinds)
        self.assertIn((S.PHASE_TURN_END, 1), kinds)


class OversizedPayloadTests(unittest.TestCase):
    def test_salvage_reads_head_and_top_level_tail(self) -> None:
        payload = {"session_id": "big", "hook_event_name": "PostToolUse", "tool_name": "Read",
                   "tool_input": {"file_path": "a.txt"},
                   "tool_response": {"file": {"content": "y" * 5000, "nested": {"tool_use_id": "fake", "k": [1, {"a": "b"}]}}},
                   "tool_use_id": "toolu_big", "duration_ms": 321}
        raw = json.dumps(payload).encode("utf-8")
        limit = 300
        res = SV.salvage(raw[:limit], raw[-4000:], len(raw), limit)
        self.assertEqual({k: res["payload"][k] for k in ("session_id", "hook_event_name", "tool_name", "tool_use_id", "duration_ms")},
                         {"session_id": "big", "hook_event_name": "PostToolUse", "tool_name": "Read",
                          "tool_use_id": "toolu_big", "duration_ms": 321})
        self.assertEqual(res["cut_key"], "tool_response")
        exact = len(json.dumps(payload["tool_response"]).encode("utf-8"))
        self.assertLessEqual(abs(res["cut_key_bytes"] - exact), 2, (res["cut_key_bytes"], exact))
        self.assertEqual(res["stdin_bytes"], len(raw))

    def test_salvage_ignores_nested_members_and_cut_numbers(self) -> None:
        tail = b'yy", "inner": {"tool_use_id": "fake"}, "x": 1}}'
        self.assertEqual(SV.tail_members(tail), ({}, None), "membres imbriques : jamais pris pour le premier niveau")
        members, cut, start = SV.head_members('{"session_id": "s", "duration_ms": 12')
        self.assertEqual((members, cut), ({"session_id": "s"}, "duration_ms"), "nombre coupe a la limite : non fiable")
        self.assertEqual(SV.head_members("not json"), ({}, None, None))


class HookSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cmd = [sys.executable, "-I", str(ENTRY), "ingest", "--client", "claude-code", "--home", str(self.home)]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _diags(self) -> list[dict]:
        d = self.home / "diagnostics"
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))] if d.is_dir() else []

    def test_oversized_payload_keeps_a_reduced_event(self) -> None:
        (self.home / "config.json").write_text(json.dumps({"max_stdin_bytes": 4096}), encoding="utf-8")
        payload = _base("PostToolUse", tool_name="Read", agent_id="agent-9", tool_input={"file_path": "C:/work/proj/big.log"},
                        tool_response={"file": {"content": "SECRET-LINE\n" * 20000}}, tool_use_id="toolu_big", duration_ms=77)
        raw = json.dumps(payload).encode("utf-8")
        r = subprocess.run(self.cmd, input=raw, capture_output=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, b""))
        cfg = load_config(self.home)
        store = EventStore(self.home, cfg)
        events = [e for c, s, _ in store.iter_sessions() for e in store.read_session_events(c, s)[0]]
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual((ev["session_id"], ev["call_id"], ev["tool_name"], ev["agent_id"], ev["phase"]),
                         ("sess-h", "toolu_big", "Read", "agent-9", S.PHASE_END))
        self.assertEqual((ev["status"], ev["duration_ms"]), (S.STATUS_SUCCESS, 77))
        self.assertEqual(ev["evidence"]["stdin_bytes"], len(raw))
        self.assertEqual(ev["evidence"]["stdin_cut_key"], "tool_response")
        self.assertGreater(ev["output_size_bytes"], 200_000)
        self.assertTrue(any("max_stdin_bytes" in w for w in ev["warnings"]))
        self.assertNotIn("SECRET-LINE", json.dumps(ev))
        self.assertEqual([d["kind"] for d in self._diags()], ["oversized"])

    def test_unidentifiable_truncated_payload_stays_malformed(self) -> None:
        (self.home / "config.json").write_text(json.dumps({"max_stdin_bytes": 64}), encoding="utf-8")
        raw = json.dumps({"tool_input": {"content": "z" * 5000}, "x": 1}).encode("utf-8")
        r = subprocess.run(self.cmd, input=raw, capture_output=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, b""))
        self.assertEqual([d["kind"] for d in self._diags()], ["malformed"])
        self.assertFalse((self.home / "spool").exists())

    def test_watchdog_ends_a_hook_whose_stdin_never_closes(self) -> None:
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import agentwatch.hook_entry as h; h.WATCHDOG_SECONDS = 0.5; "
                "sys.argv = ['hook_entry.py', 'ingest', '--client', 'claude-code', '--home', sys.argv[2]]; h.main()")
        t0 = time.monotonic()
        proc = subprocess.Popen([sys.executable, "-I", "-c", code, str(ROOT), str(self.home)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            proc.wait(timeout=30)       # * stdin reste ouvert : seul le chien de garde peut terminer le hook
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.fail("le chien de garde n'a pas termine le hook")
        finally:
            proc.stdin.close()
        out = proc.stdout.read()
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual((proc.returncode, out), (0, b""))
        self.assertLess(time.monotonic() - t0, 25)
        diags = self._diags()
        self.assertEqual([d["kind"] for d in diags], ["hook_watchdog"])
        self.assertIn("watchdog", diags[0]["error"])


class InstallerAsyncTests(unittest.TestCase):
    ENTRY = Path("C:/dir with spaces/agentwatch/hook_entry.py")
    HOME = Path("C:/aw-home")

    def test_tool_hooks_are_async_and_run_ending_hooks_block(self) -> None:
        obj, summary = IC.plan_install({}, "py", self.ENTRY, self.HOME)
        for event in IC.EVENTS:
            spec = obj["hooks"][event][0]["hooks"][0]
            self.assertTrue(C.is_our_hook(spec))
            self.assertEqual(spec.get("async") is True, event not in IC.BLOCKING_EVENTS, event)
        self.assertEqual(set(summary["blocking_events"]), {"Stop", "SessionEnd"})
        for event in ("Notification", "PermissionRequest", "PermissionDenied", "PreToolUse", "PostToolUseFailure"):
            self.assertIn(event, summary["async_events"])
        st = IC.status(obj)
        self.assertTrue(st["complete"])
        self.assertEqual(set(st["async_events"]), set(summary["async_events"]))
        again, s2 = IC.plan_install(obj, "py", self.ENTRY, self.HOME)
        self.assertEqual(again, obj, "idempotent")
        self.assertEqual(s2["replaced_groups"], len(IC.EVENTS))

    def test_blocking_option_and_version_gate(self) -> None:
        obj, summary = IC.plan_install({}, "py", self.ENTRY, self.HOME, async_hooks=False)
        self.assertFalse(any("async" in obj["hooks"][e][0]["hooks"][0] for e in IC.EVENTS))
        self.assertEqual(summary["async_events"], [])
        old, s_old = IC.plan_install({}, "py", self.ENTRY, self.HOME, client_version="2.1.87 (Claude Code)")
        self.assertNotIn("PermissionDenied", old["hooks"])
        self.assertNotIn("PermissionDenied", s_old["events"])
        self.assertTrue(IC.status(old, client_version="2.1.87 (Claude Code)")["complete"])
        self.assertEqual(IC.status(old)["missing_events"], ["PermissionDenied"], "version inconnue : evenements actuels")
        new, _ = IC.plan_install({}, "py", self.ENTRY, self.HOME, client_version="2.1.270")
        self.assertIn("PermissionDenied", new["hooks"])

    def test_previous_install_is_outdated_not_partial(self) -> None:
        old_events = [e for e in IC.EVENTS if e not in IC.ADDED_EVENTS]
        old = {"hooks": {e: [{"matcher": "*", "hooks": [IC.hook_spec("py", self.ENTRY, self.HOME)]}] for e in old_events}}
        st = IC.status(old)
        self.assertEqual((st["outdated"], st["missing_core_events"], st["async_events"]), (True, [], []))
        broken = {"hooks": {e: v for e, v in old["hooks"].items() if e != "PreToolUse"}}
        st2 = IC.status(broken)
        self.assertEqual((st2["outdated"], st2["missing_core_events"]), (False, ["PreToolUse"]))
        from agentwatch.collector.health import _install_warnings
        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            for obj, code in ((old, "hooks_outdated"), (broken, "hooks_partial")):
                settings.write_text(json.dumps(obj), encoding="utf-8")
                codes = [w["code"] for w in _install_warnings("claude-code", {"config_path": str(settings), "client_version": "2.1.270"})]
                self.assertEqual(codes, [code])
            fresh, _ = IC.plan_install({}, "py", self.ENTRY, self.HOME)
            settings.write_text(json.dumps(fresh), encoding="utf-8")
            self.assertEqual(_install_warnings("claude-code", {"config_path": str(settings)}), [])


if __name__ == "__main__":
    unittest.main()
