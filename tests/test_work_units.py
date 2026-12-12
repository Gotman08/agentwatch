"""Tests des unites de travail : meme tache par des outils differents, relances sans changement,
traduction conservatrice des commandes shell, section du rapport, compatibilite du schema 1.0."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from agentwatch import CLIENT_CODEX, cli
from agentwatch.core import intent as I
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, build_session
from agentwatch.selftest import Synth


class IntentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Synth(Path(self.tmp.name), session_id="it")
        self.s.session_start(); self.s.user_prompt()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _ops(self) -> list:
        return [(c.tool_name, c.op, c.op_target, c.op_params, c.op_key) for c in self.s.view().calls]

    def test_read_tool_and_shell_forms_share_a_work_unit(self) -> None:
        self.s.read("src/a.py", "X")
        self.s.bash("cat src/a.py", "X")
        self.s.bash("Get-Content src/a.py", "X")
        self.s.bash("sed -n '1,5p' src/a.py", "X")
        self.s.bash("cat src/a.py | mystery-filter", "X")
        ops = self._ops()
        self.assertEqual(ops[0][1], I.OP_READ)
        self.assertEqual(ops[0][4], ops[1][4], "Read et cat : meme unite de travail")
        self.assertEqual(ops[1][4], ops[2][4], "cat et Get-Content : meme unite de travail")
        self.assertEqual((ops[3][1], ops[3][3].get("range")), (I.OP_READ, [1, 5]))
        self.assertNotEqual(ops[3][4], ops[0][4], "une plage est un parametre different")
        self.assertEqual(ops[4][1], I.OP_UNKNOWN, "un filtre inconnu dans le tube n'est pas traduit")

    def test_cd_prefix_sets_effective_cwd(self) -> None:
        self.s.read("src/a.py", "X")
        self.s.bash('cd src && cat a.py', "X")
        self.s.bash('cd "src" && python -m pytest -q', "ok")
        self.s.bash("cd src && cd .. && cat src/a.py", "X")
        ops = self._ops()
        self.assertEqual(ops[0][4], ops[1][4], "cd src && cat a.py == Read src/a.py")
        self.assertEqual((ops[2][1], ops[2][3]["cwd"].replace("\\", "/").endswith("/src")), (I.OP_RUN_TESTS, True))
        self.assertEqual(ops[3][4], ops[0][4], "cd src && cd .. remet le dossier initial")

    def test_search_list_tests_forms(self) -> None:
        self.s.grep("TODO", "src", ["src/a.py"])
        self.s.bash("rg TODO src", "src/a.py")
        self.s.bash("pytest tests/test_x.py -q", "ok")
        self.s.bash("python -m pytest tests/test_x.py -q", "ok")
        self.s.bash("git status", "clean")
        self.s.bash("python build.py --release", "ok")
        self.s.bash("weird-tool --do things", "?")
        ops = self._ops()
        self.assertEqual((ops[0][1], ops[1][1]), (I.OP_SEARCH, I.OP_SEARCH))
        self.assertEqual(ops[0][2], ops[1][2], "meme dossier cible")
        self.assertEqual(ops[2][4], ops[3][4], "pytest et python -m pytest : meme execution")
        self.assertEqual(ops[4][1], I.OP_VCS_READ)
        self.assertEqual((ops[5][1], ops[5][3]["args"]), (I.OP_RUN_SCRIPT, ["--release"]))
        self.assertEqual(ops[6][1], I.OP_UNKNOWN)


class CrossToolRedundancyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_same_file_read_by_two_tools_is_flagged_with_content_proof(self) -> None:
        s = Synth(self.home, session_id="ct1")
        s.session_start(); s.user_prompt()
        s.read("cfg.toml", "a = 1\nb = 2\n")
        s.bash("git status", "clean")
        s.bash("cat cfg.toml", "a = 1\r\nb = 2\r\n")   # CRLF : meme contenu normalise
        f = s.findings(["redundant_reads"])
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].kind, "repeated_read_cross_tool")
        self.assertEqual(f[0].confidence, "high")
        self.assertEqual(f[0].evidence["tools_used"], ["Bash", "Read"])
        self.assertIn("contenu", f[0].evidence["same_result_basis"][0])

    def test_different_content_is_not_flagged(self) -> None:
        s = Synth(self.home, session_id="ct2")
        s.session_start(); s.user_prompt()
        s.read("cfg.toml", "a = 1\n")
        s.bash("cat cfg.toml", "a = 2\n")   # modification externe non observee, mais contenu different
        self.assertEqual(s.findings(["redundant_reads"]), [])

    def test_repeated_run_without_change(self) -> None:
        s = Synth(self.home, session_id="rr1")
        s.session_start(); s.user_prompt()
        for _ in range(3):
            s.bash("python -m pytest -q", "3 passed\n")
        f = s.findings(["redundant_reads"])
        self.assertEqual([x.kind for x in f], ["repeated_run"])
        self.assertEqual(f[0].confidence, "medium")
        self.assertEqual(len(f[0].calls), 3)
        # relance apres une edition : pas de signalement ; echec puis succes : progres, pas de signalement
        s2 = Synth(self.home, session_id="rr2")
        s2.session_start(); s2.user_prompt()
        s2.bash("pytest -q", "1 failed\n", fail="Exit code 1: 1 failed")
        s2.edit("src/a.py", "x", "y")
        s2.bash("pytest -q", "3 passed\n")
        s2.bash("pytest -q", "3 passed\n")
        f2 = s2.findings(["redundant_reads"])
        self.assertEqual([x.kind for x in f2], ["repeated_run"], "seules les deux relances identiques apres l'edition")
        self.assertEqual(len(f2[0].calls), 2)

    def test_work_units_section_in_report(self) -> None:
        s = Synth(self.home, session_id="wu")
        s.session_start(); s.user_prompt()
        s.read("a.py", "A"); s.bash("cat a.py", "A"); s.bash("type a.py", "A")
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["--home", str(self.home), "report", "--session", "wu", "--format", "json"]), 0)
        js = json.loads(buf.getvalue())
        wu = js["stats"]["work_units"][0]
        self.assertEqual((wu["op"], wu["calls"], wu["tools"], wu["distinct_contents"]), ("read", 3, ["Bash", "Read"], 1))
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["--home", str(self.home), "report", "--session", "wu"])
        self.assertIn("Unites de travail refaites", buf.getvalue())
        self.assertIn("| read | a.py | 3 | Bash, Read | 1 | 1 |", buf.getvalue())

    def test_mcp_read_tools_are_comparable_with_capped_confidence(self) -> None:
        s = Synth(self.home, session_id="mcp1")
        s.session_start(); s.user_prompt()
        s.mcp("romeo", "romeo_status", {}, "cluster ok")
        s.read("a.py", "A")
        s.mcp("romeo", "romeo_status", {}, "cluster ok")
        s.mcp("romeo", "submit_job", {"script": "x"}, "queued")
        s.mcp("romeo", "submit_job", {"script": "x"}, "queued")
        f = s.findings(["redundant_reads"])
        self.assertEqual(len(f), 1, "submit_job n'est pas une lecture : jamais compare")
        self.assertEqual((f[0].evidence["operation"], f[0].confidence), ("mcp_read", "medium"))
        self.assertIn("MCP", f[0].confidence_rationale)

    def test_mcp_read_ignores_local_writes_but_degrades_on_same_server_effects(self) -> None:
        s = Synth(self.home, session_id="mcp2")
        s.session_start(); s.user_prompt()
        for _ in range(4):
            s.mcp("romeo", "romeo_status", {}, "cluster ok")
            s.edit("src/a.c", "x", "y")                  # ecriture locale : sans effet sur le cluster
            s.bash("make", "built")
        f = s.findings(["redundant_reads"])
        self.assertEqual(len(f), 1)
        self.assertEqual((f[0].evidence["operation"], len(f[0].calls), f[0].confidence), ("mcp_read", 4, "medium"))
        s2 = Synth(self.home, session_id="mcp3")
        s2.session_start(); s2.user_prompt()
        s2.mcp("romeo", "romeo_status", {}, "idle")
        s2.mcp("romeo", "submit_job", {"script": "x"}, "queued")   # effet possible sur le meme serveur
        s2.mcp("romeo", "romeo_status", {}, "idle")
        f2 = s2.findings(["redundant_reads"])
        self.assertEqual(len(f2), 1)
        self.assertEqual(f2[0].confidence, "medium")
        self.assertTrue(any("effet possible sur le meme serveur" in r for v in f2[0].evidence["pair_verdicts"] for r in v["reasons"]))

    def test_mcp_failure_returned_as_success_is_an_error_loop_not_a_redundancy(self) -> None:
        s = Synth(self.home, session_id="mcpfail")
        s.session_start(); s.user_prompt()
        for _ in range(4):
            s.mcp("romeo", "romeo_status", {}, "session SSH interrompue : aucun message")   # isError=false, texte de panne
            s.bash("make", "built")
        fa = s.findings(["redundant_reads"])
        fb = s.findings(["error_loops"])
        self.assertTrue(all(f.kind == "repeated_run" for f in fa), "une reponse decrivant une panne n'est pas une lecture reussie a reutiliser (seuls les make repetes restent)")
        self.assertEqual(len(fb), 1)
        self.assertEqual((fb[0].kind, fb[0].confidence, len(fb[0].calls)), ("persistent_probable", "medium", 4))
        self.assertTrue(any("ssh" in h.lower() or "session" in h.lower() for h in fb[0].proposal["hypotheses"]))
        self.assertTrue(fb[0].proposal["tooling"], "recommandation cote serveur MCP")
        self.assertIn("isError=false", fb[0].confidence_rationale)

    def test_redundancy_reports_triggers(self) -> None:
        s = Synth(self.home, session_id="trig")
        s.session_start(); s.user_prompt()
        s.read("a.py", "A")
        s.bash("python check.py", fail="Exit code 1: boom")
        s.read("a.py", "A")
        s.read("a.py", "A")
        f = s.findings(["redundant_reads"])
        self.assertEqual(len(f), 1)
        kinds = [t["kind"] for t in f[0].evidence["triggers"]]
        self.assertEqual(kinds, ["after_failure", "immediate_repeat"])
        self.assertTrue(any("motif valable" in c for c in f[0].counter_indications))

    def test_low_confidence_only_is_not_an_opportunity(self) -> None:
        s = Synth(self.home, session_id="low1")
        s.session_start(); s.user_prompt()
        for i, name in enumerate(("m1", "m2", "m3")):
            s.read(f"src/{name}.py", f"code{i}"); s.edit(f"src/{name}.py", f"code{i}", f"fixed{i}"); s.bash(f"pytest tests/test_{name}.py", "ok", fail=("failed" if i == 1 else None))
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["--home", str(self.home), "report", "--session", "low1", "--format", "json"])
        js = json.loads(buf.getvalue())
        self.assertTrue(js["findings"], "un motif a faible confiance existe")
        self.assertTrue(all(f["confidence"] == "low" for f in js["findings"]))
        self.assertEqual(js["top_findings"], [])
        self.assertIn("Aucune opportunite demontree", js["no_issue_statement"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["--home", str(self.home), "report", "--session", "low1"])
        self.assertIn("Aucune opportunite demontree", buf.getvalue())
        self.assertIn("## Autres signalements", buf.getvalue())

    def test_adapter_failure_keeps_call_identity(self) -> None:
        from unittest import mock
        from agentwatch.collector.ingest import ingest_payload
        from agentwatch.config import load_config
        from agentwatch.collector.store import EventStore
        cfg = load_config(self.home)
        with mock.patch("agentwatch.adapters.claude_code.ClaudeCodeAdapter.parse_hook_payload", side_effect=NameError("boom")):
            for hook in ("PreToolUse", "PostToolUse"):
                path, inc = ingest_payload({"session_id": "af", "hook_event_name": hook, "tool_name": "Read", "tool_use_id": "t1",
                                            "tool_input": {"file_path": "x"}, "tool_response": {"content": "secret"}}, "claude-code", self.home, cfg)
                self.assertTrue(path and not inc)
        store = EventStore(self.home, cfg)
        events, _ = store.read_session_events("claude-code", "af")
        self.assertEqual({e["phase"] for e in events}, {"start", "end"})
        self.assertTrue(all(e["call_id"] == "t1" and e["tool_name"] == "Read" and "adapter error" in e["warnings"][0] for e in events))
        self.assertNotIn("secret", json.dumps(events), "le repli ne conserve aucun contenu")
        v = build_session(events, cfg)
        self.assertEqual((len(v.calls), v.calls[0].status), (1, "unknown"))

    def test_schema_1_0_events_still_accepted(self) -> None:
        ev = {"schema_version": "1.0", "event_id": "e1", "client": "codex", "phase": "turn_end", "received_time": "2026-01-01T00:00:00Z",
              "received_time_ns": 1, "params": {}, "warnings": [], "evidence": {}}
        v = build_session([ev], {})
        self.assertEqual(v.counts["invalid_events"], 0)
        self.assertEqual(v.markers[0].phase, "turn_end")



class McpReadVerbTests(unittest.TestCase):
    """Constate le 2026-12-11 (Codex, codex_apps) : `sites.deploy_private_site_version` et `sites.save_site_version`,
    readOnlyHint false, etaient des lectures a cause de leur `_version` final ; un second deploiement apres une mise a jour
    des variables d'environnement etait signale comme une lecture repetee (« reutiliser le dernier etat »)."""

    @staticmethod
    def _call(tool: str, hint: bool | None = None) -> Call:
        c = Call(key=tool, client=CLIENT_CODEX, session_id="s", tool_name=f"mcp__srv__{tool}", category=S.CAT_MCP,
                 mcp_server="srv", mcp_tool=tool)
        if hint is not None:
            c.evidence["read_only_hint"] = hint
        return c

    def test_leading_mutating_verb_or_read_only_hint_false_is_not_a_read(self) -> None:
        for tool in ("sites.deploy_private_site_version", "sites.save_site_version", "publish_version", "edit_version",
                     "set_status"):
            self.assertFalse(I.mcp_is_read(self._call(tool)), tool)
            self.assertEqual(I.derive(self._call(tool)).op, I.OP_MCP, tool)
        self.assertFalse(I.mcp_is_read(self._call("get_status", hint=False)), "readOnlyHint false : jamais une lecture")

    def test_read_tools_stay_reads(self) -> None:
        for tool in ("job_efficiency", "get_run_status", "list_start_targets", "romeo_status", "github.get_commit_combined_status",
                     "read_remote_file", "job_output"):
            self.assertTrue(I.mcp_is_read(self._call(tool)), tool)
        self.assertTrue(I.mcp_is_read(self._call("mcp_update_check", hint=True)), "readOnlyHint true : le nom suffit")
        self.assertFalse(I.mcp_is_read(self._call("js", hint=True)), "readOnlyHint true seul ne fait pas une lecture (REPL)")

    def test_update_check_and_status_nouns_are_reads_without_hint(self) -> None:
        # * Constate le 2026-12-12 : romeo `mcp_update_check` (readOnlyHint true sur ses 79 fins Codex) et
        #   `mcp_update_status` devenaient des actions dans les sessions Claude Code, qui ne portent aucun readOnlyHint.
        for tool in ("mcp_update_check", "mcp_update_status", "update_check", "romeo.mcp_update_check"):
            self.assertTrue(I.mcp_is_read(self._call(tool)), tool)
            self.assertEqual(I.derive(self._call(tool)).op, I.OP_MCP_READ, tool)
        # * Les actions restent des actions : verbe qui modifie suivi d'un objet, ou readOnlyHint false.
        for tool in ("sites.deploy_private_site_version", "sites.save_site_version", "update_status", "update_job_status",
                     "update_check_run", "set_update_status"):
            self.assertFalse(I.mcp_is_read(self._call(tool)), tool)
        self.assertFalse(I.mcp_is_read(self._call("mcp_update_check", hint=False)), "readOnlyHint false : jamais une lecture")

    def test_repeated_deploy_is_not_a_repeated_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = Synth(Path(tmp), client=CLIENT_CODEX, session_id="deploy")
            s.session_start(); s.user_prompt()
            args = {"project_id": "p1", "version_id": "v1"}
            s.mcp("codex_apps", "sites.deploy_private_site_version", args, "deployment d1")
            s.mcp("codex_apps", "sites.update_environment_variables", {"project_id": "p1", "set_values": "K=V"}, "ok")
            s.mcp("codex_apps", "sites.deploy_private_site_version", args, "deployment d1")
            self.assertEqual(s.findings(["redundant_reads"]), [])


if __name__ == "__main__":
    unittest.main()
