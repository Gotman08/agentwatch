"""Tests des sous-agents : lien exact par agentId, repli temporel, agents 'arret seul',
usage rapporte par le client, cle duration_ms, isolation des detecteurs par agent."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from agentwatch import cli
from agentwatch.selftest import Synth

USAGE = {"input_tokens": 1200, "output_tokens": 300, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 0}


class AgentLinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_exact_link_usage_and_duration_ms(self) -> None:
        s = Synth(self.home, session_id="ag1")
        s.session_start(); s.user_prompt()
        s.read("main.py", "m")
        s.agent_run("Explore", lambda: (s.read("a.py", "A"), s.grep("x", ".", ["a.py"])), agent_id="agent-A", usage=USAGE)
        v = s.view()
        agents = {a.agent_id: a for a in v.agent_infos}
        self.assertEqual(list(agents), ["agent-A"])
        a = agents["agent-A"]
        self.assertEqual((a.classification, a.agent_type, a.calls), ("subagent", "Explore", 2))
        self.assertEqual(a.link_basis, "exact:tool_response.agentId")
        parent = next(c for c in v.calls if c.key == a.parent_call_key)
        self.assertEqual((parent.tool_name, parent.agent_id), ("Agent", None))
        self.assertEqual((parent.duration_ms, parent.duration_source), (1000, "client"), "cle duration_ms observee en direct")
        self.assertEqual(a.model, "synthetic-sub-model")
        self.assertEqual(a.client_duration_ms, 900)
        self.assertEqual((a.usage["input_tokens"], a.usage["cache_read_tokens"], a.usage["scope"]), (1200, 5000, "agent"))
        self.assertNotIn("synthetic result", json.dumps(parent.evidence), "aucun contenu de reponse conserve")

    def test_temporal_fallback_and_ambiguity(self) -> None:
        s = Synth(self.home, session_id="ag2")
        s.session_start(); s.user_prompt()
        s.agent_run("Explore", lambda: s.read("b.py", "B"), agent_id="agent-B", with_agent_id=False)
        v = s.view()
        b = next(a for a in v.agent_infos if a.agent_id == "agent-B")
        self.assertTrue(b.link_basis and b.link_basis.startswith("temporal_containment"))
        self.assertIsNotNone(b.parent_call_seq)
        # deux appels Agent paralleles ouverts : aucun lien retenu
        s2 = Synth(self.home, session_id="ag3")
        s2.session_start(); s2.user_prompt()
        for cid in ("p1", "p2"):
            s2.emit(s2._base("PreToolUse", tool_name="Agent", tool_input={"subagent_type": "Explore", "run_in_background": False}, tool_use_id=cid))
        s2.emit(s2._base("SubagentStart", agent_id="agent-C", agent_type="Explore"))
        s2.set_agent("agent-C", "Explore"); s2.read("c.py", "C"); s2.set_agent(None)
        s2.emit(s2._base("SubagentStop", agent_id="agent-C", agent_type="Explore", stop_hook_active=False))
        c = next(a for a in s2.view().agent_infos if a.agent_id == "agent-C")
        self.assertIsNone(c.parent_call_key)
        self.assertTrue(c.link_basis and c.link_basis.startswith("ambiguous"))

    def test_resumed_agent_keeps_first_start_and_counts_resumes(self) -> None:
        s = Synth(self.home, session_id="ag6")
        s.session_start(); s.user_prompt()
        s.emit(s._base("PreToolUse", tool_name="Agent", tool_input={"subagent_type": "general-purpose"}, tool_use_id="p"))
        s.emit(s._base("SubagentStart", agent_id="agent-R", agent_type="general-purpose"))
        s.set_agent("agent-R", "general-purpose"); s.read("a.py", "A"); s.set_agent(None)
        s.emit(s._base("SubagentStop", agent_id="agent-R", agent_type="general-purpose", stop_hook_active=False))   # interruption
        s.tick(5000)
        # * prompt_id different : en rejeu, deux payloads identiques partageraient le meme event_id.
        s.emit(s._base("SubagentStart", agent_id="agent-R", agent_type="general-purpose", prompt_id="resume-1"))       # reprise
        s.set_agent("agent-R", "general-purpose"); s.read("b.py", "B"); s.set_agent(None)
        v = s.view()
        r = next(a for a in v.agent_infos if a.agent_id == "agent-R")
        first_start = min(m.time for m in v.markers if m.phase == "subagent_start" and m.agent_id == "agent-R" and m.time)
        self.assertEqual((r.start_time, r.resumes, r.calls), (first_start, 1, 2))
        self.assertIsNone(r.stop_time, "un debut posterieur au dernier arret : l'agent tourne encore")

    def test_stop_only_agent_is_classified_not_guessed(self) -> None:
        s = Synth(self.home, session_id="ag4")
        s.session_start(); s.user_prompt()
        s.emit(s._base("SubagentStop", agent_id="internal-1", agent_type=None, stop_hook_active=False, last_assistant_message=None))
        s.read("x.py", "x")
        v = s.view()
        i = next(a for a in v.agent_infos if a.agent_id == "internal-1")
        self.assertEqual((i.classification, i.calls, i.parent_call_key, i.usage), ("stop_only", 0, None, None))
        self.assertIn("aucun appel observe", i.classification_note)

    def test_detectors_do_not_cross_agents_and_report_shows_agents(self) -> None:
        s = Synth(self.home, session_id="ag5")
        s.session_start(); s.user_prompt()
        s.read("shared.py", "S")
        s.agent_run("Explore", lambda: s.read("shared.py", "S"), agent_id="agent-D", usage=USAGE)
        s.read("shared.py", "S")   # relecture par le fil principal apres un appel a effet inconnu (Agent)
        findings = s.findings(["redundant_reads"])
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].evidence["agent"], "main")
        self.assertEqual(findings[0].confidence, "medium", "un appel Agent (effet inconnu) s'est intercale")
        self.assertEqual(sorted(r["seq"] for r in findings[0].call_refs), [r["seq"] for r in findings[0].call_refs])
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["--home", str(self.home), "report", "--session", "ag5"]), 0)
        md = buf.getvalue()
        self.assertIn("## Agents", md)
        self.assertIn("exact:tool_response.agentId", md)
        self.assertIn("in 1200 / out 300 / cache lu 5000", md)
        self.assertIn("rapporte par le client pour 1 sous-agent(s)", md)
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["--home", str(self.home), "report", "--session", "ag5", "--format", "json"])
        js = json.loads(buf.getvalue())
        self.assertEqual(js["agents"][0]["agent_id"], "agent-D")
        self.assertTrue(any(r["capability"] == "token_usage" and r["observed_in_session"] == "observed" for r in js["coverage"]))


def _ev(n: int, phase: str, **values: object) -> dict:
    from agentwatch.core.schema import empty_event
    e = empty_event()
    ns = 1_800_000_000_000_000_000 + n * 1_000_000_000
    e.update(event_id=f"e{n}-{phase}", phase=phase, received_time_ns=ns, received_time=f"t{n:04d}", session_id="S")
    e.update(values)
    return e


class ExactSpawnerTests(unittest.TestCase):
    """Liens ecrits mais non lus (constate le 2026-12-11) : 304 des 305 sous-agents de 430e9532 (workflows) et les fils
    lances par spawn_agent de 01a1577d restaient sans appel lanceur ni lien."""

    def test_workflow_run_links_its_subagents(self) -> None:
        from agentwatch.core.correlate import build_session
        wf = dict(client="claude-code", call_id="toolu_WF", tool_name="Workflow", tool_category="unknown")
        events = [_ev(1, "start", **wf), _ev(2, "end", **wf, status="success", evidence={"workflow_run_id": "wf_ab-12"})]
        for i, aid in enumerate(("a1", "a2")):
            path = f"P/S/subagents/workflows/wf_ab-12/agent-{aid}.jsonl"
            events.append(_ev(10 + i, "subagent_start", client="claude-code", agent_id=aid,
                              session_meta={"agent_id": aid, "agent_type": "workflow-subagent", "agent_transcript_path": path}))
            events.append(_ev(20 + i, "start", client="claude-code", agent_id=aid, call_id=f"toolu_R{i}", tool_name="Read",
                              tool_category="read"))
        view = build_session(events, {})
        wf_seq = next(c.seq for c in view.calls if c.call_id == "toolu_WF")
        got = {a.agent_id: (a.link_basis, a.parent_call_seq, a.parent_agent_id) for a in view.agent_infos}
        self.assertEqual(got, {"a1": ("exact:workflow_run", wf_seq, "main"), "a2": ("exact:workflow_run", wf_seq, "main")})

    def test_codex_task_name_links_the_spawn_call(self) -> None:
        from agentwatch.core.correlate import build_session
        events = []
        for i, name in enumerate(("/root/alpha", "/root/beta")):
            spawn = dict(client="codex", call_id=f"call_{i}", tool_name="collaboration.spawn_agent", tool_category="agent")
            events += [_ev(10 * i + 1, "start", **spawn),
                       _ev(10 * i + 2, "end", **spawn, status="success", evidence={"spawned_agent_path": name}),
                       _ev(10 * i + 3, "subagent_start", client="codex", agent_id=f"T{i}",
                           session_meta={"agent_id": f"T{i}", "agent_path": name, "parent_thread_id": "S",
                                         "thread_source": "subagent"}),
                       _ev(10 * i + 4, "start", client="codex", agent_id=f"T{i}", call_id=f"x{i}", tool_name="exec_command",
                           tool_category="shell")]
        view = build_session(events, {})
        seqs = {c.call_id: c.seq for c in view.calls}
        got = {a.agent_id: (a.link_basis, a.parent_call_seq, a.parent_agent_id) for a in view.agent_infos}
        self.assertEqual(got, {"T0": ("exact:task_name", seqs["call_0"], "main"),
                               "T1": ("exact:task_name", seqs["call_1"], "main")})

    def test_spawn_agent_output_and_workflow_response_are_recorded(self) -> None:
        from agentwatch.adapters import AdapterContext, get_adapter
        from agentwatch.config import load_config
        with tempfile.TemporaryDirectory() as d:
            ctx = AdapterContext(load_config(Path(d)), lambda s: "0" * 64, None)
            base = {"session_id": "t", "hook_event_name": "PostToolUse", "tool_input": {}}
            spawn = get_adapter("codex").parse_hook_payload(
                {**base, "tool_name": "collaboration.spawn_agent", "tool_use_id": "c1",
                 "tool_response": {"output": '{"task_name":"/root/alpha"}', "success": True}}, ctx)
            failed = get_adapter("codex").parse_hook_payload(
                {**base, "tool_name": "collaboration.spawn_agent", "tool_use_id": "c2",
                 "tool_response": {"output": "collab spawn failed: agent thread limit reached", "success": False}}, ctx)
            wf = get_adapter("claude-code").parse_hook_payload(
                {**base, "tool_name": "Workflow", "tool_use_id": "c3",
                 "tool_response": {"status": "async_launched", "taskType": "local_workflow", "runId": "wf_ab-12"}}, ctx)
        self.assertEqual(spawn["evidence"].get("spawned_agent_path"), "/root/alpha")
        self.assertNotIn("spawned_agent_path", failed["evidence"])
        self.assertEqual(wf["evidence"].get("workflow_run_id"), "wf_ab-12")


if __name__ == "__main__":
    unittest.main()
