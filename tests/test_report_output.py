"""Sortie de `agentwatch report` : JSON ecrit en flux (meme texte que json.dumps), texte lisible.

# * Constate le 2026-12-11 (session 01a167f7, rapport JSON de 176 Mo) : json.dumps puis write_text gardaient le texte
#   entier puis sa copie encodee, apres une copie profonde des signalements : 1179 Mo au pic, contre 678 Mo en flux.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import cli
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.reports import json_report
from tests.test_rollouts import ROOT, RolloutBuilder


class JsonWriterTests(unittest.TestCase):
    CASES: list[Any] = [
        {}, [], (), "texte", 3, 1.5, None, True,
        {"a": {}, "b": [], "c": [{}], "d": {"e": []}},
        {"txt": "accent é, guillemet \", retour\nligne, tab\t,   et 😀", "n": float("nan")},
        {"cle non chaine": {1: "un", None: 2, True: 3}, 7: "racine a cle entiere"},
        {"tuple": (1, (2, 3)), "liste": [[1, [2, [3, [4]]]]]},
        {"calls": [{"seq": i, "params": {"k": [i, {"x": "y\nz"}]}} for i in range(100)]},
        {"graph": {"nodes": [{"id": i, "deps": list(range(3))} for i in range(80)], "edges": list(range(70))}},
        {"d": {"e": {str(i): {"f": [i, {"g": i}]} for i in range(70)}}},
        [{"x": list(range(100)), "y": {str(i): i for i in range(80)}}],
    ]

    def test_text_equals_json_dumps_indent_2(self) -> None:
        for slice_chars in (cli._JSON_SLICE, 3):
            with mock.patch.object(cli, "_JSON_SLICE", slice_chars):
                for case in self.CASES:
                    with self.subTest(case=str(case)[:60], slice_chars=slice_chars):
                        buf = io.StringIO()
                        cli._write_json(case, buf)
                        self.assertEqual(buf.getvalue(), json.dumps(case, indent=2, ensure_ascii=False))

    def test_writes_in_pieces_never_the_whole_text(self) -> None:
        big = {"calls": [{"seq": i, "texte": "x" * 200} for i in range(2000)], "findings": [{"long": "y" * 3_000_000}]}
        writes: list[int] = []

        class Sink(io.StringIO):
            def write(self, s: str) -> int:
                writes.append(len(s))
                return super().write(s)

        sink = Sink()
        cli._write_json(big, sink)
        self.assertEqual(sink.getvalue(), json.dumps(big, indent=2, ensure_ascii=False))
        self.assertLessEqual(max(writes), cli._JSON_SLICE + 1000)


class ReportJsonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, sessions = root / "home", root / "sessions"
        day = sessions / "2026" / "09" / "19"
        day.mkdir(parents=True)
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(sessions)},
                                                           "rollouts": {"background_priority": False}}), encoding="utf-8")
        cfg = load_config(self.home)
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lance le build et attends-le.")
        for i in range(6):                     # * attentes identiques relancees : des signalements a encoder
            b.fn(f"w{i}", "collaboration", "wait_agent", {"targets": ["w"], "timeout_ms": 30000}, '{"timed_out": true}')
        b.exec_("call_x", [b.cmd("exec-x", "git status --short", " M a.cpp")])
        b.end_turn("turn-1")
        p = day / f"rollout-2026-09-19T10-00-00-{ROOT}.jsonl"
        p.write_text(b.text(), encoding="utf-8", newline="\n")
        R.import_rollouts(EventStore(self.home, cfg), cfg, [str(p)])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _cli(self, *args: str) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["--home", str(self.home), "report", "--client", "codex", "--session", ROOT, *args]), 0)
        return buf.getvalue()

    def test_json_report_is_streamed_with_the_same_text_and_no_finding_copy(self) -> None:
        seen: list[bool] = []
        real = json_report.build_report

        def spy(*a: Any, **kw: Any) -> Any:
            seen.append(kw.get("copy_findings", True))
            return real(*a, **kw)

        out = Path(self.tmp.name) / "r.json"
        with mock.patch.object(json_report, "build_report", spy):
            printed = self._cli("--format", "json")
            self.assertIn("rapport ecrit", self._cli("--format", "json", "--out", str(out)))
            self._cli("--format", "markdown")
        self.assertEqual(seen, [False, False, True])          # * copie des signalements seulement hors JSON
        report = json.loads(printed)
        self.assertTrue(report["findings"])
        self.assertEqual(printed, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        text = out.read_text(encoding="utf-8")
        self.assertEqual(text, json.dumps(json.loads(text), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
