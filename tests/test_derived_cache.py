"""Vues multi-sessions (trends, proposals, mcp, compare) : resultats gardes par session, filtre --project avant
chargement, appels gardes par trends et libelles distincts."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agentwatch import CLIENT_CODEX
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.reports import trends as TR
from agentwatch.reports.feedback import load_feedback
from agentwatch.selftest import Synth

T0 = 1_800_000_000_000_000_000
NOW = T0 + 86_400 * 1_000_000_000


def _read_twice_and_fail(s: Synth) -> None:
    s.session_start(); s.user_prompt()
    s.read("a.py", "x"); s.read("a.py", "x")
    for _ in range(3):
        s.bash("python run.py", fail="Exit code 1: ModuleNotFoundError: No module named 'x'")
    s.stop()


class _Store(unittest.TestCase):
    """Trois sessions d'un projet avec la meme relecture et la meme boucle d'erreur, une session Codex du meme projet,
    une session d'un second projet."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = load_config(self.home)
        for i, sid in enumerate(("p1s1", "p1s2", "p1s3"), 1):
            s = Synth(self.home, session_id=sid, cwd=r"C:\proj1")
            s.n = i * 100
            _read_twice_and_fail(s)
        cx = Synth(self.home, client=CLIENT_CODEX, session_id="thr_p1", cwd=r"C:\proj1")
        cx.session_start(); cx.user_prompt()
        cx.bash("cat notes.txt", "N", exit_code=0); cx.bash("cat notes.txt", "N", exit_code=0)
        cx.stop()
        s = Synth(self.home, session_id="p2s1", cwd=r"C:\proj2")
        s.n = 500
        s.session_start(); s.user_prompt()
        s.read("a.py", "x"); s.read("a.py", "x")
        s.glob("src/*.py", filenames=["src/a.py", "src/b.py", "src/c.py"])
        s.read("src/a.py", "A"); s.read("src/b.py", "B"); s.read("src/c.py", "C")
        s.stop()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def store(self) -> EventStore:
        return EventStore(self.home, self.cfg)


class TrendsCallIndexTests(_Store):
    def test_only_calls_cited_by_findings_are_kept(self) -> None:
        # * Retenir tous les appels de chaque session de la fenetre jusqu'a la fin coutait ~2,5 Ko par appel
        #   (+80 Mo sur 30 jours reels) alors que seuls les appels cites par un signalement sont relus.
        rows, _ = TR._collect_sessions(self.store(), self.cfg, None, None, None, None, {})
        self.assertTrue(rows)
        dropped = 0
        for r in rows:
            cited = {k for f in r["findings"] for k in f.calls}
            self.assertEqual(set(r["call_index"]), cited)
            dropped += r["calls"] - len(cited)
        self.assertGreater(dropped, 0)
        report = TR.build_trends(self.store(), self.cfg, load_feedback(self.home), days=0, now_ns=NOW)
        self.assertGreater(report["finding_cost_union"]["observed_cost"]["calls"], 0)
        self.assertTrue(all(u["unresolved_call_keys"] == [] for u in report["finding_cost_union"]["by_session"]))


if __name__ == "__main__":
    unittest.main()
