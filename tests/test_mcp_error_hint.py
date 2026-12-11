"""Indice d'erreur MCP : une reponse JSON est lue structurellement, pas au mot pres.

Faux positif reel (2026-09-19) : le serveur romeo repond `{"erreur": null, ...}` quand tout va bien ;
188 attentes d'un job SLURM en file passaient pour 188 pannes (B : "94 echecs identiques", deux fois).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agentwatch import CLIENT_CODEX
from agentwatch.adapters.base import mcp_error_hint, mcp_result_hints
from agentwatch.selftest import Synth


def _resp(obj: object) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(obj) if not isinstance(obj, str) else obj}], "isError": False}


class McpErrorHintTests(unittest.TestCase):
    def test_empty_error_field_is_not_an_error(self) -> None:
        self.assertIsNone(mcp_error_hint(_resp({"job_id": 42, "etat": "PENDING", "raison": "Priority", "erreur": None})))
        self.assertIsNone(mcp_error_hint(_resp({"results": [{"ok": True, "errors": []}]})))

    def test_filled_error_field_or_failed_status_is_an_error(self) -> None:
        self.assertIn("session SSH interrompue", mcp_error_hint(_resp({"erreur": "session SSH interrompue"})) or "")
        self.assertIsNotNone(mcp_error_hint(_resp({"job": {"status": "FAILED", "exit_code": 1}})))

    def test_plain_text_keeps_the_textual_rule(self) -> None:
        self.assertIsNotNone(mcp_error_hint(_resp("Erreur : session SSH interrompue, reconnexion necessaire")))
        self.assertIsNone(mcp_error_hint(_resp("Job 42 en file (Priority), rien a signaler")))

    def test_failed_state_of_the_described_object_is_not_a_call_error(self) -> None:
        # * Cas reel (01a16a04, finding db76228d) : diagnose_job reussit et decrit un job SLURM en echec.
        diag = {"etat": "FAILED", "exit_code": "1:0", "causes": ["oom"], "ok": True, "job_id": "781230"}
        self.assertIsNone(mcp_error_hint(_resp(diag)))
        self.assertEqual(mcp_result_hints(_resp(diag)), (None, "etat: FAILED"))
        self.assertIsNone(mcp_error_hint(_resp({"found": True, "job_id": 7, "state": "FAILED"})))
        # * Recherche reussie dont une source a echoue : echec partiel, pas un echec de l'appel.
        partial = {"ok": True, "results": [{"title": "x"}], "errors": [{"source": "wiki", "error": "timeout"}]}
        self.assertIsNone(mcp_error_hint(_resp(partial)))
        self.assertTrue((mcp_result_hints(_resp(partial))[1] or "").startswith("errors:"))

    def test_success_flag_keeps_a_top_level_error_and_false_flags(self) -> None:
        self.assertIn("quota", mcp_error_hint(_resp({"ok": True, "state": "FAILED", "error": "quota depasse"})) or "")
        # * Lecture echouee (read_remote_file) : ok faux, l'erreur reste une erreur.
        self.assertIn("No such file", mcp_error_hint(_resp({"ok": False, "error": "No such file"})) or "")
        self.assertIsNotNone(mcp_error_hint(_resp({"ok": True, "found": False, "state": "FAILED"})))
        # ! isError faux n'exempte pas : panne SSH rendue comme un resultat normal.
        self.assertIsNotNone(mcp_error_hint(_resp({"erreur": "session SSH interrompue", "etat": "FAILED"})))

    def test_error_status_keys_are_the_intended_set(self) -> None:
        # * `outcome` etait ignore (jeu remplace en silence par celui du detecteur G) ; `phase` en faisait partie.
        self.assertIsNotNone(mcp_error_hint(_resp({"outcome": "failed"})))
        self.assertIsNone(mcp_error_hint(_resp({"phase": "failed", "job_state": "FAILED"})))

    def test_succeeding_job_monitor_is_not_an_error_loop(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            s = Synth(Path(d), client=CLIENT_CODEX, session_id="j")
            s.session_start(); s.user_prompt()
            for i in range(4):
                s.call("mcp__romeo__diagnose_job", {"job_id": str(i)}, _resp({"etat": "FAILED", "ok": True, "job_id": str(i)}))
            self.assertEqual(s.findings(["error_loops"]), [])
            calls = s.view().calls
            self.assertTrue(all(not c.evidence.get("error_hint") for c in calls))
            self.assertEqual({c.evidence.get("payload_failed_state") for c in calls}, {"etat: FAILED"})

    def test_polling_a_pending_job_is_not_an_error_loop(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            s = Synth(Path(d), client=CLIENT_CODEX, session_id="w")
            s.session_start(); s.user_prompt()
            for _ in range(5):
                s.call("mcp__romeo__wait_for_job", {"job_id": "42"}, _resp({"job_id": 42, "etat": "PENDING", "erreur": None}))
            self.assertEqual(s.findings(["error_loops"]), [])
            self.assertTrue(all(c.status == "success" and not c.evidence.get("error_hint") for c in s.view().calls))


if __name__ == "__main__":
    unittest.main()
