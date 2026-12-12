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
import os
import pathlib
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from agentwatch import cli
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector import session_index as SI
from agentwatch.collector.store import EventStore, ReadFailure, read_failed
from agentwatch.config import load_config
from agentwatch.core import session as CS
from agentwatch.reports import derived_cache as DC
from agentwatch.reports import proposals as PR
from agentwatch.reports import savings as SV
from agentwatch.reports import trends as TR
from agentwatch.selftest import Synth
from tests.test_derived_cache import _Store
from tests.test_rollouts import ROOT, RolloutBuilder

_POSIX_RIGHTS = os.name != "nt" and not (hasattr(os, "geteuid") and os.geteuid() == 0)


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
        # * Les lignes de `sessions` suivent les memes emplacements (cle restreinte : tests/test_session_rows.py).
        rows = DC.rows_key(self.cfg)
        other = copy.deepcopy(self.cfg)
        other["health"]["codex_sessions_dir"] = str(self.empty)
        self.assertNotEqual(DC.rows_key(other), rows)
        other = copy.deepcopy(self.cfg)
        other.setdefault("transcripts", {})["claude_projects_dir"] = str(self.empty)
        self.assertNotEqual(DC.rows_key(other), rows)


# ---------------------------------------------------------------------------------------------- lectures empechees
class _Locked(_Store):
    @contextlib.contextmanager
    def locked(self, skey: str, kind: str) -> Iterator[None]:
        """Fichier `kind` (segment, spool) de la session verrouille comme par un antivirus sous Windows : l'ouverture
        echoue (PermissionError) alors que `os.access` le dit lisible."""
        real_open, real_read = pathlib.Path.open, pathlib.Path.read_text

        def hit(path: Path) -> bool:
            return path.parent.name == skey and (path.name.startswith("segment-") if kind == "segment"
                                                 else path.name.endswith(".json"))

        def open_(path: Path, *a: Any, **kw: Any) -> Any:
            if hit(path):
                raise PermissionError(13, "The process cannot access the file because it is being used by another process")
            return real_open(path, *a, **kw)

        def read_text(path: Path, *a: Any, **kw: Any) -> str:
            if hit(path):
                raise PermissionError(13, "being used by another process")
            return real_read(path, *a, **kw)
        with mock.patch.object(pathlib.Path, "open", open_), mock.patch.object(pathlib.Path, "read_text", read_text):
            yield


class ReadFailureTests(_Locked):
    def test_locked_segment_view_is_not_kept(self) -> None:
        self.store().compact_session("claude-code", "p1s1")
        with self.original():
            ref = (self.mcp(), self.trends())
        with self.locked("p1s1", "segment"):
            partial = (self.mcp(), self.trends())
        self.assertNotEqual(partial, ref)
        self.assertNotIn("p1s1", [p.stem for p in self.entries()])
        self.assertEqual(len(self.entries()), 4)
        self.assertEqual((self.mcp(), self.trends()), ref)       # * avant : la vue tronquee, pour de bon
        self.assertIn("p1s1", [p.stem for p in self.entries()])

    def test_locked_spool_file_is_not_kept_but_bad_json_is(self) -> None:
        with mock.patch.object(EventStore, "maybe_compact", return_value=0):
            with self.original():
                ref = self.mcp()
            with self.locked("p2s1", "spool"):
                self.mcp()
            self.assertNotIn("p2s1", [p.stem for p in self.entries()])
            self.assertEqual(self.mcp(), ref)
            # * Ligne JSON illisible : la meme a chaque lecture, la vue reste gardee.
            bad = self.home / "spool" / "claude-code" / "p1s2" / "00000000000000000001-1-abcdef.json"
            bad.write_text("{pas du json", encoding="utf-8")
            self.mcp()
            self.assertIn("p1s2", [p.stem for p in self.entries()])

    def test_warnings_keep_their_text(self) -> None:
        self.store().compact_session("claude-code", "p1s1")
        with self.locked("p1s1", "segment"):
            events, warnings = self.store().read_session_events("claude-code", "p1s1")
        self.assertEqual(events, [])
        self.assertTrue(read_failed(warnings))
        self.assertIsInstance(warnings[0], ReadFailure)
        self.assertRegex(warnings[0], r"^segment-.*: lecture impossible \(\[Errno 13\]")
        self.assertEqual(json.loads(json.dumps(warnings)), [str(w) for w in warnings])
        self.assertFalse(read_failed(["x.json: evenement illisible ignore (JSONDecodeError)"]))

    def test_session_row_of_a_locked_read_is_not_kept(self) -> None:
        with mock.patch.object(EventStore, "maybe_compact", return_value=0):
            ref = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
            (self.home / "index" / "session-rows.json").unlink()
            with self.locked("p1s1", "spool"):
                partial = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
            self.assertEqual(partial["p1s1"]["events"], 0)
            rows = json.loads((self.home / "index" / "session-rows.json").read_text(encoding="utf-8"))["rows"]
            self.assertNotIn("claude-code/p1s1", rows)
            self.assertEqual({r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}, ref)


# ---------------------------------------------------------------------------------------------- echecs internes
class InternalFailureTests(_Store):
    def once(self, target: Any, name: str, skey: str, error: Any) -> Any:
        """Remplace `target.name` : leve (ou rend) `error` pour la session `skey`, l'appel reel sinon."""
        real = getattr(target, name)

        def fake(view: Any, *a: Any, **kw: Any) -> Any:
            if view.session_id == skey:
                if isinstance(error, BaseException):
                    raise error
                return error
            return real(view, *a, **kw)
        return mock.patch.object(target, name, fake)

    def test_failed_shapes_are_not_kept(self) -> None:
        with self.original():
            ref = (self.proposals(), self.trends())
        with self.once(PR, "_sequences", "p1s2", MemoryError()):
            failed = self.proposals()
            self.trends()
        self.assertEqual(failed["sessions_with_errors"], 1)
        self.assertEqual((self.proposals(), self.trends()), ref)  # * avant : formes vides et 1 session en erreur
        self.assertEqual(self.proposals()["sessions_with_errors"], 0)

    def test_failed_savings_are_not_kept(self) -> None:
        with self.original():
            ref = self.trends()
        with self.once(SV, "plan_finding", "p1s1", MemoryError()):
            failed = self.trends()
        self.assertNotEqual(failed, ref)
        self.assertEqual(self.trends(), ref)

    def test_failed_composition_estimate_is_reported_and_not_kept(self) -> None:
        s = Synth(self.home, session_id="long1", cwd=r"C:\proj1")
        s.n = 700
        s.session_start(); s.user_prompt()
        for _ in range(2):
            s.bash("python scripts/build_assets.py --target release --platform linux --verbose --output dist/assets", "ok")
        s.stop()
        with self.original():
            ref = self.proposals()
        # * estimate_composition ne leve jamais : un echec interne rend une estimation vide qui le dit.
        broken = SV._empty("erreur interne (MemoryError)", SV.Plan())
        with self.once(SV, "estimate_composition", "long1", broken):
            failed = self.proposals()
            shapes = PR.session_shapes(CS.load_session(self.store(), "claude-code", "long1", self.cfg), self.cfg)
        self.assertEqual(shapes["error"], "erreur interne (MemoryError)")
        self.assertTrue(shapes["commands"])                      # * le reste des formes est la
        self.assertEqual(failed["sessions_with_errors"], 1)
        self.assertEqual(self.proposals(), ref)
        self.assertEqual(ref["sessions_with_errors"], 0)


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


# ---------------------------------------------------------------------------------------------- index par client
class IndexVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = load_config(self.home)
        for client, sid in (("claude-code", "cl1"), ("codex", "cx1")):
            s = Synth(self.home, client=client, session_id=sid)
            s.session_start(); s.user_prompt(); s.bash("ls", "a"); s.stop()
            store = EventStore(self.home, self.cfg)
            store.compact_session(client, store.session_dir(client, sid).name)
        self.dirs = {c: next((self.home / "segments" / c).iterdir()) for c in ("claude-code", "codex")}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_version_1_index_stays_valid_outside_codex(self) -> None:
        for d in self.dirs.values():
            SI._KNOWN.clear()
            SI.segments_summary(str(d))
            doc = json.loads((d / SI.INDEX_NAME).read_text(encoding="utf-8"))
            doc["v"] = 1
            (d / SI.INDEX_NAME).write_text(json.dumps(doc), encoding="utf-8")
        SI._KNOWN.clear()
        reads: list[str] = []
        real = SI._read_segment

        def spy(path: str) -> Any:
            reads.append(Path(path).parent.parent.name)
            return real(path)
        with mock.patch.object(SI, "_read_segment", spy):
            for d in self.dirs.values():
                SI.segments_summary(str(d))
        self.assertEqual(reads, ["codex"])                       # * heures Codex recalculees, index Claude garde
        self.assertEqual(json.loads((self.dirs["codex"] / SI.INDEX_NAME).read_text(encoding="utf-8"))["v"], 2)
        # * Changement de version suivant : l'index 1 n'est plus valable nulle part, sauf a mettre le tableau a jour.
        self.assertTrue(SI._load_index(str(self.dirs["claude-code"])))
        with mock.patch.object(SI, "INDEX_VERSION", 3):
            self.assertEqual(SI._load_index(str(self.dirs["claude-code"])), {})

    def test_version_1_store_cache_keeps_claude_entries_only(self) -> None:
        SI._KNOWN.clear()
        SI.store_summaries(str(self.home))
        path = self.home / "index" / "sessions.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(doc["sessions"]), 2)
        doc["v"] = 1
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual([k.split("/")[0] for k in SI._load_cache(str(path))], ["claude-code"])
        doc["v"] = 0
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(SI._load_cache(str(path)), {})


# ---------------------------------------------------------------------------------------------- inspect --out
class WriteReplacingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        for p in self.root.rglob("*"):
            if not p.is_symlink():
                p.chmod(0o700)
        self.tmp.cleanup()

    def leftovers(self, d: Path) -> list[str]:
        return sorted(p.name for p in d.iterdir() if p.name.endswith(".tmp"))

    @unittest.skipUnless(_POSIX_RIGHTS, "droits POSIX non appliques")
    def test_write_protected_file_is_refused_and_kept(self) -> None:
        out = self.root / "export.md"
        out.write_text("ancien\n", encoding="utf-8")
        out.chmod(0o444)
        calls: list[int] = []
        with self.assertRaises(PermissionError):
            cli._write_replacing(out, lambda fh: calls.append(fh.write("nouveau\n")))
        self.assertEqual(calls, [])                              # * refuse avant tout travail
        self.assertEqual(out.read_text(encoding="utf-8"), "ancien\n")
        self.assertEqual(self.leftovers(self.root), [])

    def test_symlink_is_written_through(self) -> None:
        target_dir = self.root / "ailleurs"
        target_dir.mkdir()
        target = target_dir / "cible.md"
        target.write_text("ancien\n", encoding="utf-8")
        link = self.root / "lien.md"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("liens symboliques indisponibles")
        self.assertEqual(cli._write_replacing(link, lambda fh: fh.write("nouveau\n")), len("nouveau\n"))
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "nouveau\n")
        self.assertEqual(self.leftovers(self.root) + self.leftovers(target_dir), [])

    @unittest.skipUnless(_POSIX_RIGHTS, "droits POSIX non appliques")
    def test_writable_file_in_a_read_only_folder_is_written_in_place(self) -> None:
        folder = self.root / "lecture-seule"
        folder.mkdir()
        out = folder / "export.md"
        out.write_text("ancien\n", encoding="utf-8")
        folder.chmod(0o500)

        def broken(fh: Any) -> None:
            fh.write("debut\n")
            raise ValueError("journal illisible")
        with self.assertRaises(ValueError):
            cli._write_replacing(out, broken)
        self.assertEqual(out.read_text(encoding="utf-8"), "ancien\n")
        cli._write_replacing(out, lambda fh: fh.write("nouveau\n"))
        self.assertEqual(out.read_text(encoding="utf-8"), "nouveau\n")

    @unittest.skipUnless(_POSIX_RIGHTS, "droits POSIX non appliques")
    def test_read_only_temporary_file_is_removed_after_a_failure(self) -> None:
        # * Sous Windows : copymode rend le temporaire lecture seule, os.replace echoue, et un fichier lecture seule ne
        #   se supprime pas. Simule ici : suppression refusee tant que le fichier n'est pas inscriptible.
        out = self.root / "export.md"
        out.write_text("ancien\n", encoding="utf-8")
        real_unlink = os.unlink

        def windows_unlink(path: Any, *a: Any, **kw: Any) -> None:
            if not os.access(path, os.W_OK):
                raise PermissionError(13, "acces refuse")
            real_unlink(path, *a, **kw)
        with mock.patch.object(cli.shutil, "copymode", side_effect=lambda src, dst: os.chmod(dst, 0o444)), \
                mock.patch.object(os, "replace", side_effect=PermissionError(13, "acces refuse")), \
                mock.patch.object(os, "unlink", windows_unlink):
            with self.assertRaises(PermissionError):
                cli._write_replacing(out, lambda fh: fh.write("nouveau\n"))
        self.assertEqual(out.read_text(encoding="utf-8"), "ancien\n")
        self.assertEqual(self.leftovers(self.root), [])


if __name__ == "__main__":
    unittest.main()
