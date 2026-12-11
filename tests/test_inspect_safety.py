"""inspect : session resolue avant toute ecriture, sortie remplacee seulement en cas de succes, client deduit.

# * Constate le 2026-12-11 : `inspect --session typo --out keep.md` vidait keep.md (ouvert en ecriture avant la
#   recherche de la session) ; sans --out, un fichier vide restait dans <donnees>/exports ; un identifiant Claude Code
#   sans --client recevait « aucun rollout pour la session » (defaut codex).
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
from agentwatch.reports import inspect as INS
from tests.test_rollouts import ROOT, RolloutBuilder

CLAUDE_ID = "5f0c1d2e-0000-4000-8000-00000000c1a0"


class InspectSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home, sessions, projects = self.root / "home", self.root / "sessions", self.root / "projects"
        day = sessions / "2026" / "09" / "19"
        day.mkdir(parents=True)
        (projects / "synthetic-project").mkdir(parents=True)
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "health": {"codex_sessions_dir": str(sessions)}, "transcripts": {"claude_projects_dir": str(projects)},
            "rollouts": {"background_priority": False, "auto_import": False}}), encoding="utf-8")
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Construis le jeu.")
        b.exec_("call_1", [b.cmd("exec-a", "git status --short", " M a.cpp")])
        b.end_turn("turn-1")
        (day / f"rollout-2026-09-19T10-00-00-{ROOT}.jsonl").write_text(b.text(), encoding="utf-8", newline="\n")
        (projects / "synthetic-project" / f"{CLAUDE_ID}.jsonl").write_text(json.dumps({
            "type": "assistant", "sessionId": CLAUDE_ID, "requestId": "r1", "timestamp": "2026-09-24T00:00:00Z",
            "message": {"id": "m1", "model": "synthetic", "content": [{"type": "text", "text": "Resultat synthetique"}],
                        "usage": {"input_tokens": 2, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4,
                                  "output_tokens": 5}}}) + "\n", encoding="utf-8")
        self.keep = self.root / "keep.md"
        self.keep.write_text("precieux\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _main(self, *args: str) -> tuple[int | str | None, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            try:
                return cli.main(["--home", str(self.home), "inspect", *args]), buf.getvalue()
            except SystemExit as exc:
                return exc.code, buf.getvalue()

    def _leftovers(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if p.name.endswith(".tmp"))

    def test_unknown_or_ambiguous_session_leaves_the_output_untouched(self) -> None:
        for session, client in (("typo", None), ("typo", "codex"), ("typo", "claude-code")):
            with self.subTest(session=session, client=client):
                code, _ = self._main("--session", session, "--out", str(self.keep), *(["--client", client] if client else []))
                self.assertIsInstance(code, str)
                self.assertEqual(self.keep.read_text(encoding="utf-8"), "precieux\n")
        other = ROOT[:-1] + "9"                       # * second fil racine de meme prefixe : identifiant ambigu
        day = self.root / "sessions" / "2026" / "09" / "19"
        b = RolloutBuilder(other).meta().turn("turn-1", "Autre.")
        b.end_turn("turn-1")
        (day / f"rollout-2026-09-19T11-00-00-{other}.jsonl").write_text(b.text(), encoding="utf-8", newline="\n")
        code, _ = self._main("--session", ROOT[:20], "--out", str(self.keep))
        self.assertIn("ambigu", str(code))
        self.assertEqual(self.keep.read_text(encoding="utf-8"), "precieux\n")
        code, _ = self._main("--session", "typo")                                   # * sans --out : rien dans le store
        self.assertIn("aucun rollout Codex ni transcript Claude Code", str(code))
        self.assertFalse((self.home / "exports").exists())
        self.assertEqual(self._leftovers(), [])

    def test_failure_during_the_export_keeps_the_previous_file(self) -> None:
        def broken(cfg: Any, home: str, session: str, out: Any, **kw: Any) -> dict[str, Any]:
            out.write("debut d'export\n")
            raise ValueError("journal illisible")

        with mock.patch.object(INS, "export_session", broken):
            code, _ = self._main("--session", ROOT[:13], "--client", "codex", "--out", str(self.keep))
        self.assertEqual(code, "journal illisible")
        self.assertEqual(self.keep.read_text(encoding="utf-8"), "precieux\n")
        self.assertEqual(self._leftovers(), [])
        code, out = self._main("--session", ROOT[:13], "--out", str(self.keep))   # * succes : fichier remplace
        self.assertEqual(code, 0)
        self.assertIn("export ecrit", out)
        self.assertIn("export detaille d'une session Codex", self.keep.read_text(encoding="utf-8"))
        self.assertEqual(self._leftovers(), [])

    def test_client_is_inferred_and_the_other_client_is_named(self) -> None:
        out = self.root / "claude.jsonl"
        code, printed = self._main("--session", CLAUDE_ID[:8], "--format", "jsonl", "--out", str(out))
        self.assertEqual(code, 0, printed)
        self.assertIn("Resultat synthetique", out.read_text(encoding="utf-8"))
        code, _ = self._main("--session", ROOT[:13], "--out", str(self.root / "codex.md"))
        self.assertEqual(code, 0)
        self.assertIn("session Codex", (self.root / "codex.md").read_text(encoding="utf-8"))
        code, _ = self._main("--session", CLAUDE_ID[:8], "--client", "codex", "--out", str(self.keep))
        self.assertIn("aucun rollout Codex", str(code))
        self.assertIn("--client claude-code", str(code))
        code, _ = self._main("--session", ROOT[:13], "--client", "claude-code", "--out", str(self.keep))
        self.assertIn("--client codex", str(code))
        self.assertEqual(self.keep.read_text(encoding="utf-8"), "precieux\n")

    def test_claude_only_filters_follow_the_inferred_client(self) -> None:
        code, _ = self._main("--session", CLAUDE_ID[:8], "--kind", "message", "--out", str(self.root / "c.md"))
        self.assertEqual(code, 0)                                   # * session Claude Code deduite : filtre valable
        code, _ = self._main("--session", ROOT[:13], "--kind", "message", "--out", str(self.keep))
        self.assertIn("concernent --client claude-code (session codex)", str(code))
        self.assertEqual(self.keep.read_text(encoding="utf-8"), "precieux\n")


if __name__ == "__main__":
    unittest.main()
