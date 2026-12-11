"""Fin d'un appel d'outil lue dans un transcript Claude : elle reprend le debut deja adapte pendant le meme passage
(`TranscriptReader._starts`, `ClaudeCodeAdapter.parse_tool_end`) au lieu d'analyser l'entree une 2e fois.

# * Constate le 2026-12-11 sur la session 430e9532 (13 266 appels) : la partie entree de l'adaptateur (outil,
#   empreinte, parametres, cible, commande shell) refaite pour chaque fin, 8,3 s sur 117 s de CPU d'import ; segments
#   identiques octet pour octet avec la reprise du debut.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch.adapters import AdapterContext
from agentwatch.adapters import claude_code as CC
from agentwatch.collector import claude_reader as CR
from agentwatch.collector import privacy as P
from agentwatch.config import load_config
from agentwatch.core import schema as S
from tests.test_collect_claude_transcripts import CWD, SID, Tx, _usage

KEY = b"k" * 32


def _session() -> Tx:
    """Appels de chaque sorte : shell, lecture, edition, MCP, echec, entree absente, Grep dont la fin change de
    dossier courant, Agent ; puis un appel laisse ouvert."""
    tx = Tx()
    u = _usage(3, 10, 0, 5)
    tx.prompt("go")
    tx.tool("r1", "c1", "Bash", {"command": "git status && ls -la src", "description": "etat"}, u)
    tx.result("c1", "ok", tur={"stdout": "M a.py\n", "stderr": "", "interrupted": False})
    tx.tool("r2", "c2", "Read", {"file_path": f"{CWD}/src/a.py", "limit": 20}, u)
    tx.result("c2", "x = 1", tur={"type": "text", "file": {"filePath": f"{CWD}/src/a.py", "content": "x = 1\n",
                                                           "numLines": 1, "startLine": 1, "totalLines": 1}})
    tx.tool("r3", "c3", "Edit", {"file_path": f"{CWD}/src/a.py", "old_string": "x = 1", "new_string": "x = 2"}, u)
    tx.result("c3", "edite", tur={"filePath": f"{CWD}/src/a.py", "oldString": "x = 1", "newString": "x = 2",
                                  "originalFile": "x = 1\n", "structuredPatch": []})
    tx.tool("r4", "c4", "mcp__docs__search", {"text": "SECRET", "path": f"{CWD}/docs"}, u)
    tx.result("c4", [{"type": "text", "text": "rien"}])
    tx.tool("r5", "c5", "Bash", {"command": "pytest -q"}, u)
    tx.result("c5", "Exit code 1\nFAILED", error=True)
    tx.block("r6", {"type": "tool_use", "id": "c6", "name": "Glob"}, u, "tool_use")      # * sans entree
    tx.result("c6", "a.py")
    tx.tool("r7", "c7", "Grep", {"pattern": "def ", "path": "src"}, u)
    tx._row("user", ms=800, promptId="p1", cwd=f"{CWD}/sub",
            message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c7", "content": "a.py:1"}]})
    tx.tool("r8", "c8", "Agent", {"prompt": "SECRET cherche", "description": "recherche", "subagent_type": "Explore"}, u)
    tx.result("c8", "fini", tur={"status": "completed", "agentId": "a1", "agentType": "Explore", "totalDurationMs": 900,
                                 "totalTokens": 50, "usage": _usage(1, 2, 3, 4)})
    tx.tool("r9", "c9", "Bash", {"command": "sleep 100"}, u)
    return tx


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        self.cfg = load_config(home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def put(self, data: bytes) -> str:
        path = os.path.join(self.tmp.name, f"{SID}.jsonl")
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def read(self, path: str, state: dict[str, Any] | None = None) -> CR.TranscriptReader:
        reader = CR.TranscriptReader({"session_id": SID, "agent_id": None, "path": path, "spawned": {}}, KEY, self.cfg,
                                     state, None, now_ns=time.time_ns())
        reader.read_new_lines()
        return reader

    @staticmethod
    def tools(reader: CR.TranscriptReader) -> list[dict[str, Any]]:
        return [e for e in reader.events if e.get("call_id")]


class EndReusesTheStart(_Base):
    def test_same_events_and_the_input_is_parsed_once(self) -> None:
        path = self.put(_session().text_bytes())
        orig = CC.ClaudeCodeAdapter._parse_tool
        with mock.patch.object(CC.ClaudeCodeAdapter, "_parse_tool", autospec=True, side_effect=orig) as spy:
            reader = self.read(path)
        with_starts = spy.call_count
        with mock.patch.object(CR, "_MAX_STARTS", 0), \
                mock.patch.object(CC.ClaudeCodeAdapter, "_parse_tool", autospec=True, side_effect=orig) as spy:
            full = self.read(path)
        self.assertEqual(json.dumps(reader.events), json.dumps(full.events), "memes evenements, memes cles dans le meme ordre")
        ends = [e for e in full.events if e["phase"] in (S.PHASE_END, S.PHASE_FAILURE)]
        self.assertEqual((len(ends), spy.call_count), (8, 9 + 8))
        self.assertEqual(with_starts, 9 + 1, "une seule analyse de l'entree par appel ; c7 (dossier courant change) relue")
        self.assertEqual(list(reader._starts), ["c9"], "seul l'appel encore ouvert reste en memoire")
        by_id = {(e["call_id"], e["phase"]): e for e in reader.events if e.get("call_id")}
        self.assertEqual(by_id[("c5", S.PHASE_FAILURE)]["hook_event_name"], "PostToolUseFailure")
        self.assertIn("tool_input not found again in the transcript", by_id[("c6", S.PHASE_END)]["warnings"])
        self.assertEqual(by_id[("c3", S.PHASE_END)]["params"], by_id[("c3", S.PHASE_START)]["params"])
        self.assertNotIn("SECRET", json.dumps(reader.events))

    def test_end_read_in_a_later_pass_rereads_the_input(self) -> None:
        tx = _session()
        tx.result("c9", "fin", tur={"stdout": "", "stderr": "", "interrupted": False})
        data = tx.text_bytes()
        whole = self.read(self.put(data))
        cut = data.rindex(b"\n", 0, len(data) - 1) + 1
        path = self.put(data[:cut])
        first = self.read(path)
        self.assertIn("c9", first._starts)
        with open(path, "ab") as fh:
            fh.write(data[cut:])
        second = self.read(path, json.loads(json.dumps(first.st)))
        self.assertEqual([e for e in second.events if e.get("call_id") == "c9"],
                         [e for e in whole.events if e.get("call_id") == "c9" and e["phase"] == S.PHASE_END])
        self.assertEqual(second._starts, {})


class AdapterToolEnd(unittest.TestCase):
    """`parse_tool_end` sur le debut adapte = `parse_hook_payload` sur la fin complete."""

    def test_same_event_as_a_full_parse(self) -> None:
        ad = CC.ClaudeCodeAdapter()
        ctx = AdapterContext(load_config(Path(tempfile.gettempdir()) / "agentwatch-absent"), lambda s: P.fingerprint(KEY, s),
                             CWD)
        base = {"session_id": SID, "prompt_id": "p1", "agent_id": None, "agent_type": None, "cwd": CWD, "model": "m",
                "tool_use_id": "c1", "permission_mode": "default", "effort": {"level": "high"}}
        cases = [("Bash", {"command": "ls src | wc -l"}, {"hook_event_name": "PostToolUse",
                                                         "tool_response": {"stdout": "3", "stderr": ""}}),
                 ("mcp__docs__search", {"path": f"{CWD}/d"}, {"hook_event_name": "PostToolUse", "tool_response": "Error: x"}),
                 ("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"},
                  {"hook_event_name": "PostToolUseFailure", "error": "refused", "is_interrupt": False}),
                 ("Agent", {"prompt": "p"}, {"hook_event_name": "PostToolUse",
                                             "tool_response": {"status": "completed", "agentId": "a1"}})]
        drop = ("event_id", "received_time", "received_time_ns")
        for tool, inp, end in cases:
            with self.subTest(tool=tool):
                pre = {**base, "tool_name": tool, "tool_input": inp}
                start = ad.parse_hook_payload({**pre, "hook_event_name": "PreToolUse"}, ctx)
                got = ad.parse_tool_end(start, {**pre, **end}, ctx)
                want = ad.parse_hook_payload({**pre, **end}, ctx)
                self.assertEqual(json.dumps({k: v for k, v in got.items() if k not in drop}),
                                 json.dumps({k: v for k, v in want.items() if k not in drop}))


if __name__ == "__main__":
    unittest.main()
