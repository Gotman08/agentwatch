"""D.automation_candidates v1.1 : contenu compose par le modele = jugement ; coordination hors des sequences.

Faux positifs reels (session Codex du 2026-09-19) : 30 motifs sur 32 portaient sur des messages entre agents
ou sur des appels MCP dont le modele ecrit le code a chaque fois, classes "mecaniques".
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agentwatch import CLIENT_CODEX
from agentwatch.detectors import automation_candidates as D
from agentwatch.selftest import Synth


class JudgmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _codex(self, sid: str) -> Synth:
        s = Synth(self.home / sid, client=CLIENT_CODEX, session_id=sid)
        s.session_start(); s.user_prompt()
        return s

    def test_messages_between_agents_are_not_automation_steps(self) -> None:
        s = self._codex("coord")
        for i in range(5):
            s.call("collaboration.send_message", {"target": "/root/a", "message": f"rapport numero {i} tres detaille"}, "")
            s.call("mcp__codegraph__codegraph_explore", {"projectPath": "C:/proj", "query": f"question {i}"}, "ok")
            s.call("collaboration.wait_agent", {"timeout_ms": 30000}, '{"message": "", "timed_out": true}')
        self.assertEqual(s.findings(["automation_candidates"]), [])

    def test_code_written_each_time_is_judgment(self) -> None:
        s = self._codex("code")
        for i in range(5):
            s.call("mcp__node_repl__js", {"code": f"const x = {i}; compute(x)"}, "ok")
            s.call("mcp__unreal__unreal_editor_py", {"script": f"import unreal\nstep({i})"}, "ok")
        self.assertEqual(s.findings(["automation_candidates"]), [])

    def test_inline_script_in_shell_is_judgment(self) -> None:
        s = self._codex("inline")
        for i in range(5):
            s.bash(f"@'\nprint({i} * 2)\n'@ | python -", "ok")
            s.call("mcp__unreal__unreal_editor_status", {}, "ok")
        f = s.findings(["automation_candidates"])
        # * seule l'etape de controle reste mecanique : candidat partiel, jamais en confiance haute
        self.assertEqual(len(f), 1)
        kinds = {st["tool"]: st["kind"] for st in f[0].proposal["recipe"]["steps"]}
        self.assertEqual(kinds, {"Bash": "judgment", "mcp__unreal__unreal_editor_status": "mechanical"})
        self.assertNotEqual(f[0].confidence, "high")

    def test_real_mechanical_sequence_is_reported_once(self) -> None:
        s = self._codex("mech")
        for i in range(5):
            s.call("mcp__linear__get_issue", {"id": f"UNE-{i}"}, "ok")
            s.bash(f"Get-Content Saved/Logs/run{i}.log", "ok")
        f = s.findings(["automation_candidates"])
        self.assertEqual(len(f), 1)                  # * A -> B et B -> A : un seul cycle
        self.assertEqual([st["kind"] for st in f[0].proposal["recipe"]["steps"]], ["mechanical", "mechanical"])



class ChosenParametersTests(unittest.TestCase):
    """v1.3 : constate le 2026-12-11 sur des sessions Claude Code reelles. `grep -n motif f` puis `sed -n 700,790p f`, plage
    lue dans le resultat du grep, etait classe « toutes etapes mecaniques » (economie demontree, confiance haute)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _claude(self, sid: str) -> Synth:
        s = Synth(self.home / sid, session_id=sid)
        s.session_start(); s.user_prompt()
        return s

    @staticmethod
    def _kinds(f) -> list[str]:
        return [st["kind"] for st in f.proposal["recipe"]["steps"]]

    def test_grep_then_sed_of_ranges_read_in_the_hits_is_judgment(self) -> None:
        s = self._claude("grep-sed")
        for i, (a, b) in enumerate([(705, 772), (1505, 1538), (620, 790), (378, 630)]):
            s.bash(f"grep -n 'mounted{i}\\|Horse' Source/Patrol{i}.cpp | head -60", f"{a}: x\n{b}: y\n")
            s.bash(f"sed -n {a - 5},{b + 5}p Source/Patrol{i}.cpp", "code")
        self.assertEqual(s.findings(["automation_candidates"]), [], "motif et plage choisis a chaque fois : rien de mecanique")

    def test_same_search_and_same_range_on_other_files_stays_mechanical(self) -> None:
        s = self._claude("grep-sed-same")
        for i in range(4):
            s.bash(f"grep -n 'TODO' src/m{i}.py", "1: x\n")
            s.bash(f"sed -n 1,40p src/m{i}.py", "code")
        f = s.findings(["automation_candidates"])
        self.assertEqual(len(f), 1)
        self.assertEqual(self._kinds(f[0]), ["mechanical", "mechanical"])
        self.assertTrue(f[0].evidence["saving_demonstrated"])

    def test_composed_reads_differ_by_their_ranges_not_by_their_paths(self) -> None:
        s = self._claude("multi")
        s.bash("sed -n 700,790p Source/a.cpp; sed -n 1505,1540p Source/a.cpp", "x")
        s.bash("sed -n 620,790p Source/a.cpp; sed -n 1455,1540p Source/a.cpp", "x")
        s.bash("sed -n 1,40p Source/b.cpp; sed -n 50,90p Source/b.cpp", "x")
        s.bash("sed -n 1,40p Source/c.cpp; sed -n 50,90p Source/c.cpp", "x")
        calls = s.view().calls
        self.assertEqual({c.op for c in calls}, {"read_multi"})
        choice = [D.shell_choice(c) for c in calls]
        self.assertNotEqual(choice[0], choice[1], "plages differentes : choix du modele")
        self.assertEqual(choice[2], choice[3], "memes plages sur un autre fichier : substitution de chemin")

    def test_grep_tool_pattern_is_composed_but_glob_pattern_is_a_target(self) -> None:
        s = self._claude("grep-tool")
        for i in range(4):
            s.grep(f"Pattern{i}Name", "src", filenames=[f"src/g{i}.py"])
            s.read(f"src/g{i}.py", "x")
        f = s.findings(["automation_candidates"])
        self.assertEqual(len(f), 1)
        self.assertEqual(self._kinds(f[0]), ["judgment", "mechanical"])
        self.assertIn("motif de recherche", f[0].proposal["recipe"]["steps"][0]["reason"])
        self.assertFalse(f[0].evidence["saving_demonstrated"])
        g = self._claude("glob-tool")
        for i in range(4):
            g.glob(f"src/mod{i}/*.py", "src", filenames=[f"src/mod{i}/a.py"])
            g.read(f"src/mod{i}/a.py", "x")
        f = g.findings(["automation_candidates"])
        self.assertEqual(len(f), 1)
        self.assertEqual(self._kinds(f[0]), ["mechanical", "mechanical"], "le motif d'un listage designe la cible")

    def test_read_range_that_changes_is_judgment(self) -> None:
        s = self._claude("read-range")
        for i in range(4):
            s.grep("Needle", f"pkg{i}", filenames=[f"pkg{i}/a.py"])
            s.read(f"pkg{i}/a.py", "x", offset=100 * i + 7, limit=40)
        f = s.findings(["automation_candidates"])
        self.assertEqual(len(f), 1)
        self.assertEqual(self._kinds(f[0]), ["mechanical", "judgment"])
        self.assertIn("plage lue", f[0].proposal["recipe"]["steps"][1]["reason"])

    def test_target_picked_among_several_listed_paths_is_judgment(self) -> None:
        s = self._claude("picked")
        for i in range(4):
            s.grep("Needle", f"pkg{i}", filenames=[f"pkg{i}/a.py", f"pkg{i}/b.py", f"pkg{i}/c.py"])
            s.read(f"pkg{i}/b.py", "x")
        f = s.findings(["automation_candidates"])
        self.assertEqual(len(f), 1)
        self.assertEqual(self._kinds(f[0]), ["mechanical", "judgment"])
        self.assertIn("parmi les 3 chemins", f[0].proposal["recipe"]["steps"][1]["reason"])
        one = self._claude("single")
        for i in range(4):
            one.grep("Needle", f"pkg{i}", filenames=[f"pkg{i}/b.py"])
            one.read(f"pkg{i}/b.py", "x")
        self.assertEqual(self._kinds(one.findings(["automation_candidates"])[0]), ["mechanical", "mechanical"],
                         "un seul chemin rendu : aucun choix, un script le reprend tel quel")


class TurnBoundaryTests(unittest.TestCase):
    """v1.3 : constate le 2026-12-11. `no_reply_needed` (fin d'un tour) -> `cat tasks/*.output` (debut du tour suivant,
    7 minutes plus tard, apres un nouveau message) etait compte comme un aller-retour evitable."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sequence_never_spans_two_turns(self) -> None:
        s = Synth(self.home / "turns", session_id="turns")
        s.session_start()
        for i, ext in enumerate(("py", "rs", "go", "ts", "kt")):
            s.user_prompt(f"reveil {i}")
            s.bash(f"cat tasks/t{i}.output", "done")
            s.read(f"src/unique{i}.{ext}", "x")
            s.mcp("hearthbot", "no_reply_needed", {"reason": "nothing_to_add"})
            s.tick(420_000)
        self.assertEqual(s.findings(["automation_candidates"]), [])

    def test_same_sequence_in_several_turns_is_still_counted(self) -> None:
        s = Synth(self.home / "within", session_id="within")
        s.session_start()
        for i in range(4):
            s.user_prompt(f"tour {i}")
            s.bash(f"cat tasks/t{i}.output", "done")
            s.mcp("hearthbot", "no_reply_needed", {"reason": "nothing_to_add"})
        f = s.findings(["automation_candidates"])
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].evidence["occurrences"], 4)
        view = s.view()
        turns = {c.seq: c.turn_index for c in view.calls}
        for occ in f[0].evidence["occurrence_seqs"]:
            self.assertEqual(len({turns[q] for q in occ}), 1, "chaque occurrence dans un seul tour")


if __name__ == "__main__":
    unittest.main()
