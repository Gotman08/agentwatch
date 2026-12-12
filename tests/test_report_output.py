"""Sortie de `agentwatch report` : JSON ecrit en flux (meme texte que json.dumps), texte lisible.

# * Constate le 2026-12-11 (session 01a167f7, rapport JSON de 176 Mo) : json.dumps puis write_text gardaient le texte
#   entier puis sa copie encodee, apres une copie profonde des signalements : 1179 Mo au pic, contre 678 Mo en flux.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import cli
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core.session import load_session
from agentwatch.core.timeslice import parse_when
from agentwatch.reports import inspect as INS
from agentwatch.reports import inspect_claude as INS_CLAUDE
from agentwatch.reports import json_report
from agentwatch.reports import markdown as MD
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


class ReportTextTests(unittest.TestCase):
    """Texte du rapport : aucune representation Python brute, tranche recomptee, « ? » pour une valeur absente.

    # * Constate le 2026-12-11 (session 01a19b14) : « statuts : {'success': 37, 'error': 3} », « Correlation : {...} »,
    #   « periode : None -> None » et « Evenements : 185 » pour une tranche vide ou d'un seul jour, « non mesure »
    #   alors que la session avait 2 824 109 tokens mesures hors de la tranche, et « month must be in 1..12 »."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, sessions = root / "home", root / "sessions"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(sessions)},
                                                           "rollouts": {"background_priority": False}}), encoding="utf-8")
        cfg = load_config(self.home)
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lance le build.")
        b.exec_("call_1", [b.cmd("exec-1", "git status --short", " M a.cpp")])
        b.fn("e1", None, "shell", {"command": "make"}, "make: *** [all] Error 2")
        b.end_turn("turn-1")
        b.t = b.t.replace(day=26)                      # * le fil est repris une semaine plus tard
        b.turn("turn-2", "Reprends.")
        b.exec_("call_2", [b.cmd("exec-2", "git log -1", "abc")])
        b.end_turn("turn-2")
        day = sessions / "2026" / "09" / "19"
        day.mkdir(parents=True)
        p = day / f"rollout-2026-09-19T10-00-00-{ROOT}.jsonl"
        p.write_text(b.text(), encoding="utf-8", newline="\n")
        R.import_rollouts(EventStore(self.home, cfg), cfg, [str(p)])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _report(self, *args: str) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["--home", str(self.home), "report", "--client", "codex", "--session", ROOT,
                                       "--format", "markdown", *args]), 0)
        return buf.getvalue()

    @staticmethod
    def _line(text: str, start: str) -> str:
        return next(line for line in text.splitlines() if line.startswith(start))

    def test_statuses_and_correlation_are_readable(self) -> None:
        text = self._report()
        stats = self._line(text, "- Evenements :")
        self.assertNotIn("{", stats)
        self.assertRegex(stats, r"statuts : (success|error) \d+, (success|error) \d+$")
        corr = self._line(text, "- Correlation :")
        self.assertNotIn("{", corr)
        self.assertIn("doublons ecartes 0", corr)

    def test_a_slice_counts_its_own_events(self) -> None:
        whole = int(self._line(self._report(), "- Evenements :").split()[3])
        first = int(self._line(self._report("--day", "2026-09-19"), "- Evenements :").split()[3])
        later = int(self._line(self._report("--since", "2026-09-20"), "- Evenements :").split()[3])
        self.assertLess(first, whole)
        # * Chaque evenement date tombe dans une seule tranche ; le total du fil (releve de tout le fil) ne se decoupe pas.
        cfg = load_config(self.home)
        view = load_session(EventStore(self.home, cfg), "codex", ROOT, cfg)
        totals = sum(1 for m in view.markers if m.phase == "usage" and (m.meta.get("usage") or {}).get("scope") == "thread")
        self.assertEqual(totals, 1)
        self.assertEqual(first + later, whole - totals)

    def test_empty_slice_says_so_instead_of_none_or_not_measured(self) -> None:
        text = self._report("--day", "2026-01-01")
        self.assertIn("periode : ? -> ?", text)
        self.assertNotIn("None", self._line(text, "- Projet :"))
        self.assertIn("- Evenements : 0 ; appels correles : 0 ; statuts : aucun", text)
        self.assertIn("- Tokens, releves mesures : aucun releve dans la tranche", text)
        self.assertNotIn("non mesure", self._line(text, "- Tokens, releves mesures"))

    def test_bad_day_and_width_are_refused_in_french(self) -> None:
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            cli.main(["--home", str(self.home), "report", "--session", ROOT, "--day", "2026-13-45"])
        self.assertIn("jour illisible", str(ctx.exception.code))
        for width in ("0", "-5", "19"):
            err = io.StringIO()
            with self.subTest(width=width), redirect_stdout(io.StringIO()), redirect_stderr(err), \
                    self.assertRaises(SystemExit) as ctx:
                cli.main(["--home", str(self.home), "report", "--session", ROOT, "--format", "rich", "--width", width,
                          "--out", str(Path(self.tmp.name) / "w.txt")])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("au moins 20 colonnes", err.getvalue())
        self.assertFalse((Path(self.tmp.name) / "w.txt").exists())

    def test_hook_overhead_and_counters_text(self) -> None:
        self.assertEqual(MD.hook_overhead_text({"n": 1404, "median": 23.5, "p90": 33.4, "max": 463.3, "note": "x"}),
                         "mediane 23.5 ms, p90 33.4 ms, max 463.3 ms sur 1404 evenements")
        self.assertTrue(MD.hook_overhead_text({"n": 0}).startswith("aucune mesure"))
        self.assertEqual(MD.counts_text({"success": 37, "error": 3}), "success 37, error 3")
        self.assertEqual(MD.counts_text({}), "aucun")


class InspectPeriodTests(unittest.TestCase):
    """En-tete d'inspect : bornes en heure locale ISO avec decalage, et fuseau des heures d'evenements dit.

    # * Constate le 2026-12-11 : « Periode : a partir de 1793603700000000000 jusqu'a fin (ns UTC) » pour un --since
    #   saisi en heure locale, et des heures d'evenements en UTC sans marque."""

    def test_bounds_are_local_iso_with_offset(self) -> None:
        since, until = parse_when("2026-11-02T08:15"), parse_when("2026-11-03")
        text = INS.period_text(since, until)
        self.assertRegex(text, r"^a partir du 2026-11-02T08:15:00[+-]\d\d:\d\d jusqu'au 2026-11-03T00:00:00[+-]\d\d:\d\d exclu")
        self.assertEqual(INS.period_text(None, None), "depuis le debut jusqu'a la fin (heure locale)")
        self.assertEqual(INS.local_iso(since + 250_000_000)[:23], "2026-11-02T08:15:00.250")

    def test_codex_and_claude_headers_show_no_nanoseconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, sessions, projects = Path(tmp) / "home", Path(tmp) / "sessions", Path(tmp) / "projects"
            home.mkdir()
            (projects / "p").mkdir(parents=True)
            (home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(sessions)},
                                                          "transcripts": {"claude_projects_dir": str(projects)},
                                                          "rollouts": {"background_priority": False}}), encoding="utf-8")
            cfg = load_config(home)
            b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lance le build.")
            b.end_turn("turn-1")
            day = sessions / "2026" / "09" / "19"
            day.mkdir(parents=True)
            (day / f"rollout-2026-09-19T10-00-00-{ROOT}.jsonl").write_text(b.text(), encoding="utf-8", newline="\n")
            (projects / "p" / "c1a0c1a0-0000-4000-8000-000000000001.jsonl").write_text(json.dumps({
                "type": "user", "sessionId": "c1a0c1a0-0000-4000-8000-000000000001", "timestamp": "2026-09-19T10:00:00Z",
                "message": {"role": "user", "content": "Bonjour"}}) + "\n", encoding="utf-8")
            since = parse_when("2026-09-19T09:00")
            for export, session in ((INS.export_session, ROOT), (INS_CLAUDE.export_session, "c1a0c1a0")):
                buf = io.StringIO()
                export(cfg, str(home), session, buf, since=since)
                period = next(line for line in buf.getvalue().splitlines() if line.startswith("- Periode"))
                self.assertNotIn(str(since), period)
                self.assertNotIn("ns UTC", period)
                self.assertRegex(period, r"a partir du 2026-09-19T09:00:00[+-]\d\d:\d\d")
                self.assertIn("heures des evenements ci-dessous en UTC", period)


if __name__ == "__main__":
    unittest.main()
