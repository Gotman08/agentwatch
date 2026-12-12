"""Validite des resultats gardes (index/derived, index/session-rows.json, index des segments) et de `inspect --out`.

# * Relecture du 2026-12-12 : cle des resultats gardes sans le dossier des rollouts Codex (statut de sortie relu fige
#   apres un changement de `health.codex_sessions_dir`) ; vue tronquee par un fichier verrouille gardee pour de bon ;
#   echec interne (MemoryError) fige ; lignes de `sessions` d'un code plus ancien servies indefiniment ; tous les index
#   Claude relus apres la mise a jour ; `inspect --out` qui remplacait un fichier protege ou un lien symbolique.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import cli
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import session as CS
from agentwatch.reports import derived_cache as DC
from agentwatch.reports import trends as TR
from tests.test_derived_cache import _Store
from tests.test_rollouts import ROOT, RolloutBuilder


# ---------------------------------------------------------------------------------------------- emplacements relus
class SourceLocationTests(unittest.TestCase):
    """Le statut de sortie d'un appel Codex est relu dans son rollout : changer de dossier de rollouts recalcule."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.sessions, self.empty = root / "home", root / "sessions", root / "vide"
        day = self.sessions / "2026" / "09" / "20"
        day.mkdir(parents=True)
        self.empty.mkdir()
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(self.sessions)},
                                                           "rollouts": {"background_priority": False, "auto_import": False}}),
                                               encoding="utf-8")
        self.cfg = load_config(self.home)
        # * Code 1 d'une recherche, sortie tronquee : l'erreur n'est visible qu'au debut de la sortie, dans le rollout.
        filler = "\r\n".join(f"Source/f_{i}.cpp:{i}: resultat de recherche ordinaire" for i in range(90))
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Une recherche.")
        b.exec_("r_err", [b.cmd("i_err", "rg motif Source/b.cpp",
                                "rg: Source/b.cpp: The system cannot find the file specified. (os error 2)\r\n" + filler,
                                code=1)])
        b.end_turn("turn-1")
        path = day / f"rollout-2026-09-20T18-00-00-{ROOT}.jsonl"
        path.write_text(b.text(), encoding="utf-8", newline="\n")
        R.import_rollouts(EventStore(self.home, self.cfg), self.cfg, [str(path)])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def errors(self, cfg: dict[str, Any], cache: bool = True) -> int:
        rows, _ = TR._collect_sessions(EventStore(self.home, cfg), cfg, None, None, None, None, {}, cache=cache)
        self.assertEqual(len(rows), 1)
        return rows[0]["errors"]

    def test_codex_sessions_dir_change_recomputes_the_reread_status(self) -> None:
        no_rollouts = copy.deepcopy(self.cfg)
        no_rollouts["health"]["codex_sessions_dir"] = str(self.empty)
        self.assertEqual(self.errors(no_rollouts), 0)            # * source introuvable : indetermine
        fresh = self.errors(self.cfg, cache=False)
        self.assertEqual(fresh, 1)                               # * erreur relue au debut de la sortie
        self.assertEqual(self.errors(self.cfg), fresh)           # * ancien resultat garde : 0
        self.assertEqual(self.errors(self.cfg), fresh)

    def test_only_what_analysis_reads_enters_the_key(self) -> None:
        key = DC.env_key(self.cfg)
        other = copy.deepcopy(self.cfg)
        other["health"]["codex_days"] = 3                         # * reglage de la seule sante : rien a recalculer
        self.assertEqual(DC.env_key(other), key)
        other["health"]["codex_sessions_dir"] = str(self.empty)
        self.assertNotEqual(DC.env_key(other), key)
        other = copy.deepcopy(self.cfg)
        other.setdefault("transcripts", {})["claude_projects_dir"] = str(self.empty)
        self.assertNotEqual(DC.env_key(other), key)
        # * Lecteur zstd installe apres un premier calcul : les rollouts compresses deviennent lisibles.
        with mock.patch.object(RIO, "zstd_support", return_value=(False, "aucun lecteur")):
            self.assertNotEqual(DC.env_key(self.cfg), key)
        self.assertEqual(DC.rows_key(self.cfg), key)


# ---------------------------------------------------------------------------------------------- lignes de sessions
class SessionRowsTests(_Store):
    def rows_doc(self) -> dict[str, Any]:
        return json.loads((self.home / "index" / "session-rows.json").read_text(encoding="utf-8"))

    def test_rows_of_older_code_are_rebuilt(self) -> None:
        ref = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
        doc = self.rows_doc()
        self.assertEqual(doc["v"], CS.ROWS_VERSION)
        self.assertEqual(doc["env"], DC.rows_key(self.cfg))
        # * Lignes ecrites par 1.0.0 (version 1, sans cle) avec un compte d'erreurs d'un code plus ancien.
        doc["v"] = 1
        del doc["env"]
        doc["rows"]["claude-code/p1s1"]["row"]["errors"] = 99
        (self.home / "index" / "session-rows.json").write_text(json.dumps(doc), encoding="utf-8")
        got = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
        self.assertEqual(got, ref)
        # * Meme version, code modifie : recalcul, puis reutilisation.
        doc = self.rows_doc()
        doc["rows"]["claude-code/p1s1"]["row"]["errors"] = 99
        (self.home / "index" / "session-rows.json").write_text(json.dumps(doc), encoding="utf-8")
        with mock.patch.object(DC, "source_digest", return_value="code modifie"), self.loads() as seen:
            got = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
            self.assertEqual(got, ref)
            self.assertEqual(len(seen), 5)
            with self.loads() as again:
                CS.list_sessions(self.store(), self.cfg)
            self.assertEqual(len(again), 0)

    def test_project_prefilter_ignores_rows_of_another_code(self) -> None:
        with self.original():
            ref = (self.mcp(project="proj2"), self.trends(project="proj2"), self.proposals(project="proj2"))
        CS.list_sessions(self.store(), self.cfg)
        doc = self.rows_doc()
        doc["rows"]["claude-code/p2s1"]["row"]["project_dir"] = r"C:\ailleurs"   # * derive par un code plus ancien
        (self.home / "index" / "session-rows.json").write_text(json.dumps(doc), encoding="utf-8")
        with mock.patch.object(DC, "source_digest", return_value="code modifie"):
            got = (self.mcp(project="proj2"), self.trends(project="proj2"), self.proposals(project="proj2"))
        self.assertEqual(got, ref)
        self.assertEqual(got[0]["sessions"], 1)
        argv = ["--home", str(self.home), "compare", "--at", "2027-01-15", "--project", "proj2", "--format", "json"]
        CS.list_sessions(self.store(), self.cfg)
        doc = self.rows_doc()
        doc["rows"]["claude-code/p2s1"]["row"]["project_dir"] = r"C:\ailleurs"
        (self.home / "index" / "session-rows.json").write_text(json.dumps(doc), encoding="utf-8")
        with mock.patch.object(DC, "source_digest", return_value="code modifie"), self.loads() as seen, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(argv), 0)
        self.assertIn(("claude-code", "p2s1"), seen)          # * avant : ecartee d'apres la ligne perimee


if __name__ == "__main__":
    unittest.main()
