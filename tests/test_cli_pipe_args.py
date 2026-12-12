"""Arguments contradictoires refuses et sortie coupee par son lecteur (`| head`) sans trace ni code 120.

# * Constate le 2026-12-11 : `report --session 01a19b14 --latest` rapportait une autre session (3cf06b60) avec le code
#   0 ; `report --latest | head -1` finissait sur « Exception ignored on flushing sys.stdout: BrokenPipeError » et le
#   code 120.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from agentwatch import cli

REPO = Path(__file__).resolve().parent.parent


class ExclusiveArgsTests(unittest.TestCase):
    def test_session_and_latest_together_are_refused(self) -> None:
        for command in ("report", "import-transcripts"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as home:
                err = io.StringIO()
                with redirect_stderr(err), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                    cli.main(["--home", home, command, "--session", "01a19b14", "--latest"])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("not allowed with argument --session", err.getvalue())


class ClosedPipeTests(unittest.TestCase):
    def test_reader_gone_before_the_output_is_flushed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "config.json").write_text(json.dumps({
                "health": {"codex_sessions_dir": str(Path(tmp) / "codex")},
                "transcripts": {"claude_projects_dir": str(Path(tmp) / "claude"), "auto_import": False},
                "rollouts": {"auto_import": False}}), encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": str(REPO), "AGENTWATCH_HOME": str(home)}
            env.pop("AGENTWATCH_DEBUG", None)
            proc = subprocess.Popen([sys.executable, "-m", "agentwatch", "--home", str(home), "sessions"], cwd=str(REPO),
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert proc.stdout is not None and proc.stderr is not None
            proc.stdout.close()                       # * le lecteur s'en va avant la premiere ecriture (comme `head`)
            err = proc.stderr.read().decode("utf-8", "replace")
            proc.stderr.close()
            self.assertEqual(proc.wait(timeout=120), 0, err)
            self.assertNotIn("BrokenPipeError", err)
            self.assertNotIn("Exception ignored", err)


if __name__ == "__main__":
    unittest.main()
