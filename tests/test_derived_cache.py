"""Vues multi-sessions (trends, proposals, mcp, compare) : resultats gardes par session, filtre --project avant
chargement, appels gardes par trends et libelles distincts."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from agentwatch import CLIENT_CODEX, cli
from agentwatch.collector import session_index as SI
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import session as CS
from agentwatch.detectors.base import Finding
from agentwatch.reports import derived_cache as DC
from agentwatch.reports import mcp_report as MR
from agentwatch.reports import proposals as PR
from agentwatch.reports import trends as TR
from agentwatch.reports.feedback import load_feedback, set_feedback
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
            s.mcp("docs", "search", {"query": f"q{i}"}, text="r")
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
        s.mcp("docs", "search", {"query": "q"}, text="r")
        s.stop()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def store(self) -> EventStore:
        return EventStore(self.home, self.cfg)

    # ------------------------------------------------------------------ rapports
    def trends(self, **kw: Any) -> dict[str, Any]:
        kw.setdefault("days", 0)
        return TR.build_trends(self.store(), self.cfg, load_feedback(self.home), now_ns=NOW, **kw)

    def proposals(self, **kw: Any) -> dict[str, Any]:
        report = PR.build_proposals(self.store(), self.cfg, now_ns=NOW, min_sessions=2, **kw)
        report.pop("duration_ms")
        return report

    def mcp(self, **kw: Any) -> dict[str, Any]:
        return MR.mcp_rollup_parts(cli._mcp_parts(self.cfg, self.store(), **kw), self.cfg)

    @contextlib.contextmanager
    def original(self) -> Iterator[None]:
        """Comportement d'avant : ni resultats gardes, ni lignes de session-rows.json."""
        with mock.patch.object(DC, "env_key", return_value=None), mock.patch.object(DC, "cached_rows", return_value={}):
            yield

    @contextlib.contextmanager
    def loads(self) -> Iterator[Counter]:
        """Sessions chargees (client, cle) pendant le bloc."""
        seen: Counter = Counter()
        real = CS.load_session

        def spy(store: Any, client: str, skey: str, cfg: dict[str, Any]) -> Any:
            seen[(client, skey)] += 1
            return real(store, client, skey, cfg)
        with mock.patch.object(CS, "load_session", side_effect=spy):
            yield seen

    def entries(self) -> list[Path]:
        return sorted((self.home / "index" / "derived").glob("*/*.json"))

    def add_event(self, sid: str, cwd: str = r"C:\proj1") -> None:
        s = Synth(self.home, session_id=sid, cwd=cwd)
        s.t, s.n = T0 + 3_600 * 1_000_000_000, 900
        s.user_prompt(); s.read("late.py", "y"); s.stop()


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


class DerivedCacheTests(_Store):
    """Resultats derives gardes par session sous <home>/index/derived : memes rapports, sessions inchangees non relues."""

    def test_warm_runs_read_no_session_and_give_the_same_reports(self) -> None:
        with self.original():
            ref = (self.trends(), self.proposals(), self.mcp(), TR.render_trends_markdown(self.trends()))
        with self.loads() as cold:
            first = (self.trends(), self.proposals(), self.mcp())
        self.assertEqual(len(cold), 5)
        self.assertEqual(len(self.entries()), 5)
        with self.loads() as warm:
            second = (self.trends(), self.proposals(), self.mcp(), TR.render_trends_markdown(self.trends()))
        self.assertEqual(sum(warm.values()), 0)
        self.assertEqual(first, ref[:3])
        self.assertEqual(second, ref)
        self.assertGreater(ref[0]["findings"], 0)
        self.assertGreater(ref[2]["sessions_with_mcp"], 0)

    def test_new_event_rebuilds_only_that_session(self) -> None:
        self.trends(); self.mcp()
        self.add_event("p1s2")
        with self.original():
            ref = (self.trends(), self.mcp())
        with self.loads() as seen:
            got = (self.trends(), self.mcp())
        self.assertEqual(set(seen), {("claude-code", "p1s2")})
        self.assertEqual(got, ref)

    def test_config_and_code_changes_rebuild_everything(self) -> None:
        self.trends()
        self.cfg["detectors"]["redundant_reads"]["batch_min"] = 4
        with self.loads() as seen:
            self.trends()
        self.assertEqual(len(seen), 5)
        with mock.patch.object(DC, "source_digest", return_value="code modifie"), self.loads() as seen:
            self.trends()
        self.assertEqual(len(seen), 5)
        self.trends()
        # * Sections de la seule collecte : rien n'est recalcule.
        self.cfg["console"]["live_window_s"] = 1
        with self.loads() as seen:
            self.trends()
        self.assertEqual(len(seen), 0)

    def test_damaged_entry_is_a_miss(self) -> None:
        with self.original():
            ref = self.proposals()
        self.proposals()
        first, second = self.entries()[:2]
        first.write_bytes(b"{pas du json")
        doc = json.loads(second.read_text(encoding="utf-8"))
        doc["parts"]["shapes"] = doc["parts"]["shapes"][:-8] + "AAAAAAA="
        second.write_text(json.dumps(doc), encoding="utf-8")
        with self.loads() as seen:
            self.assertEqual(self.proposals(), ref)
        self.assertEqual(len(seen), 2)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "droits POSIX non appliques")
    def test_read_only_cache_dir_never_fails_a_command(self) -> None:
        with self.original():
            ref = self.trends()
        derived = self.home / "index" / "derived"
        derived.mkdir(parents=True)
        derived.chmod(0o500)
        try:
            self.assertEqual(self.trends(), ref)
            self.assertEqual(self.entries(), [])
        finally:
            derived.chmod(0o700)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "droits POSIX non appliques")
    def test_session_with_an_unreadable_file_is_not_kept(self) -> None:
        # * Lecture incomplete (fichier illisible) : resultat recalcule a chaque appel, jamais garde tel quel.
        spool = sorted((self.home / "spool" / "claude-code" / "p1s1").glob("*.json"))
        self.assertTrue(spool)
        with mock.patch.object(self.store().__class__, "maybe_compact", return_value=0):
            spool[0].chmod(0)
            try:
                with self.original():
                    ref = self.mcp()
                self.assertEqual(self.mcp(), ref)
                self.assertNotIn("p1s1", [p.stem for p in self.entries()])
                self.assertEqual(len(self.entries()), 4)
            finally:
                spool[0].chmod(0o600)

    def test_entries_of_removed_sessions_are_pruned(self) -> None:
        self.mcp()
        self.assertEqual(len(self.entries()), 5)
        self.store()._remove_session("claude-code", "p1s3")
        self.mcp()
        self.assertEqual([p.stem for p in self.entries()].count("p1s3"), 0)
        self.assertEqual(len(self.entries()), 4)

    def test_false_positive_mark_recomputes_the_session_union(self) -> None:
        r = self.trends()
        fid = next(e["finding_id"] for row in r["recurring"] if row["pattern_key"].startswith("B|") for e in row["examples"])
        set_feedback(self.home, fid, "false-positive")
        with self.original():
            ref = self.trends()
        with self.loads() as seen:
            self.assertEqual(self.trends(), ref)
        self.assertEqual(len(seen), 1)

    def test_session_changing_during_the_read_is_not_kept(self) -> None:
        real = CS.load_session

        def racing(store: Any, client: str, skey: str, cfg: dict[str, Any]) -> Any:
            view = real(store, client, skey, cfg)
            if skey == "p2s1":
                self.add_event("p2s1", r"C:\proj2")     # * un hook ecrit pendant la lecture
            return view
        with mock.patch.object(CS, "load_session", side_effect=racing):
            self.mcp()
        self.assertNotIn("p2s1", [p.stem for p in self.entries()])
        self.assertEqual(len(self.entries()), 4)

    def test_importer_reads_retained_sessions_without_kept_results(self) -> None:
        # * --import-transcripts : import puis relecture de chaque session retenue, comme avant ; rien n'est garde.
        with self.original():
            ref = self.trends(project="proj2")
        seen: list[tuple[str, str]] = []
        got = TR.build_trends(self.store(), self.cfg, {}, days=0, project="proj2", now_ns=NOW,
                              importer=lambda c, k: seen.append((c, k)))
        self.assertEqual(got, ref)
        self.assertEqual(seen, [("claude-code", "p2s1")])
        self.assertEqual(self.entries(), [])

    def test_only_plain_json_parts_are_kept(self) -> None:
        self.assertTrue(DC.plain({"a": [1, 2.5, None, True, "x", {"b": []}]}))
        for bad in ((1, 2), {1: "a"}, {"a": {1, 2}}, Counter(a=1), {"a": [("x",)]}):
            self.assertFalse(DC.plain(bad), bad)
        dc = DC.DerivedCache(str(self.home), self.cfg)
        sig = DC.session_sig(str(self.home), "claude-code", "p1s1")
        base = {"empty": False, "last_ns": 1, "project_dir": "x"}
        dc.save("claude-code", "p1s1", sig, base, {"ok": {"a": [1]}, "tuple": {"a": (1,)}}, None)
        entry = dc.lookup("claude-code", "p1s1")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.values(("ok", "tuple"), None), {"ok": {"a": [1]}})


class ProjectPrefilterTests(_Store):
    """--project juge avant chargement d'apres les lignes en cache, avec les memes sessions et les memes comptes."""

    def rows(self) -> None:
        CS.list_sessions(self.store(), self.cfg)          # * ecrit index/session-rows.json (agentwatch sessions)

    def test_cached_rows_follow_list_sessions(self) -> None:
        self.rows()
        rows = DC.cached_rows(str(self.home), SI.store_summaries(str(self.home)), self.cfg)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[("claude-code", "p2s1")]["project_dir"], r"C:\proj2")

    def test_mcp_and_proposals_load_only_matching_sessions(self) -> None:
        with self.original():
            ref = (self.mcp(project="proj2"), self.proposals(project="proj2"))
        self.rows()
        with mock.patch.object(DC, "env_key", return_value=None), self.loads() as seen:
            got = (self.mcp(project="proj2"), self.proposals(project="proj2"))
        self.assertEqual(got, ref)
        self.assertEqual(set(seen), {("claude-code", "p2s1")})
        self.assertEqual(got[1]["sessions_skipped"]["project_filter"], 4)

    def test_window_keeps_the_counted_reason_exact(self) -> None:
        # * Avec une fenetre, la ligne ne dit pas l'heure exacte du dernier evenement de la vue : la session est chargee
        #   (un ecart compte "hors fenetre" ne devient jamais "projet"). Ensuite la base gardee suffit.
        with self.original():
            ref = self.trends(days=7, project="proj2")
        self.rows()
        with self.loads() as seen:
            self.assertEqual(self.trends(days=7, project="proj2"), ref)
        self.assertEqual(len(seen), 5)
        with self.loads() as seen:
            self.assertEqual(self.trends(days=7, project="proj2"), ref)
        self.assertEqual(len(seen), 0)
        with self.original():
            ref1 = self.trends(days=7, project="proj1")
        with self.loads() as seen:
            self.assertEqual(self.trends(days=7, project="proj1"), ref1)
        self.assertNotIn(("claude-code", "p2s1"), seen)          # * ecartee d'apres sa base, sans chargement
        self.assertEqual(ref1["sessions_skipped"]["project_filter"], 1)

    def test_stale_or_incomplete_rows_fall_back_to_loading(self) -> None:
        self.rows()
        self.add_event("p1s1")                              # * ligne de p1s1 perimee (resume change)
        path = self.home / "index" / "session-rows.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        del doc["rows"]["claude-code/p1s2"]["row"]["project_dir"]
        path.write_text(json.dumps(doc), encoding="utf-8")
        with self.original():
            ref = self.mcp(project="proj2")
        with mock.patch.object(DC, "env_key", return_value=None), self.loads() as seen:
            self.assertEqual(self.mcp(project="proj2"), ref)
        self.assertEqual(set(seen), {("claude-code", "p1s1"), ("claude-code", "p1s2"), ("claude-code", "p2s1")})

    def test_compare_loads_only_matching_sessions(self) -> None:
        self.rows()
        argv = ["--home", str(self.home), "compare", "--at", "2027-01-15", "--project", "proj2", "--format", "json"]
        with self.loads() as seen, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(argv), 0)
        self.assertEqual(set(seen), {("claude-code", "p2s1")})
        self.assertEqual(json.loads(out.getvalue())["client"], "tous")


def _d_finding(pattern: list[str], recipe: str) -> Finding:
    return Finding(rule_id="D.automation_candidates", rule_version="1", kind="automation_candidate", title="t",
                   confidence="high", confidence_rationale="", calls=["k1"], call_refs=[], evidence={"pattern": pattern},
                   explanation="", counter_indications=[], missing_data=[], observed_cost={},
                   proposal={"recipe": {"name": recipe}}, validation_protocol=[])


class DistinctLabelsTests(unittest.TestCase):
    """Tableaux multi-sessions : deux lignes differentes ne se lisent jamais pareil (essai reel : 35 projets sur 49 au
    meme chemin tronque, `sequence Read -> Edit` aux rangs 6, 11 et 28, deux consignes au meme libelle)."""

    def test_sequence_label_comes_from_operation_and_target_class(self) -> None:
        md = TR.pattern_key(_d_finding(["read|path.md|limit,offset", "edit|path.md|"], "Read -> Edit"))
        py = TR.pattern_key(_d_finding(["read|path.py|limit,offset", "edit|path.py|"], "Read -> Edit"))
        self.assertNotEqual(md[0], py[0])
        self.assertEqual(md[1], "sequence read *.md -> edit *.md")
        self.assertEqual(py[1], "sequence read *.py -> edit *.py")
        shell = TR.pattern_key(_d_finding(["Bash|shell|cmd:git/status:read|", "Bash|shell|cmd:pytest:run_tests|"], "Bash -> Bash"))
        self.assertEqual(shell[1], "sequence shell git status (read) -> shell pytest (run_tests)")

    def test_colliding_labels_get_a_short_fingerprint(self) -> None:
        patterns = {k: {"pattern_key": k, "label": "sequence read *.md -> edit *.md"}
                    for k in ("D|read|path.md|limit,offset\x1fedit|path.md|", "D|read|path.md|\x1fedit|path.md|")}
        patterns["A|x"] = {"pattern_key": "A|x", "label": "autre"}
        added = TR._distinct_labels(patterns)
        self.assertEqual(set(added), set(patterns) - {"A|x"})
        labels = [p["label"] for p in patterns.values()]
        self.assertEqual(len(set(labels)), 3)
        self.assertEqual(patterns["A|x"]["label"], "autre")
        self.assertRegex(labels[0], r"^sequence read \*\.md -> edit \*\.md \[[0-9a-f]{6}\]$")

    def test_table_cells_cut_to_the_same_text_are_told_apart(self) -> None:
        head = "outil en echec `" + "x" * 100
        rows = [{"pattern_key": "B|a", "label": head + "a`"}, {"pattern_key": "B|b", "label": head + "b`"},
                {"pattern_key": "C|c", "label": "court"}]
        cells = TR._label_cells(rows)
        self.assertEqual(len(set(cells)), 3)
        self.assertEqual(cells[2], "court")
        self.assertTrue(all(c.endswith("]") and len(c) <= 93 for c in cells[:2]))
        self.assertTrue(TR._cell("y" * 120 + " [abc123]").endswith("... [abc123]"))

    def test_project_paths_keep_their_distinguishing_tail(self) -> None:
        base = "C:\\Users\\nicol\\AppData\\Roaming\\Claude\\scratch-workspaces\\5c587efe-b2e0-4b6c-9f2f-2c7d1b8a9e01\\"
        paths = [base + f"scratch-2026-12-0{i}-efd48e" for i in range(1, 10)]
        cells = TR._path_cells(paths + ["C:\\court"], 70)
        self.assertEqual(len(set(cells.values())), 10)
        self.assertEqual(cells["C:\\court"], "C:\\court")
        for p in paths:
            self.assertLessEqual(len(cells[p]), 70)
            self.assertTrue(cells[p].startswith("C:\\Users\\nicol\\"))
            self.assertTrue(cells[p].endswith(p.rsplit("\\", 1)[1]))
        # * Meme debut et meme fin, milieu different : la fin du dossier coupe, puis une empreinte, les separent.
        ws = [f"~/Documents/Codex/2026-10-23/work/engine-study-r3/{n}/worker/conversations/{n}abcdef0123456789/workspace"
              for n in ("776290", "775815")]
        cells = TR._path_cells(ws, 50)
        self.assertEqual(len(set(cells.values())), 2)
        self.assertTrue(all(c.endswith("/workspace") and len(c) <= 50 for c in cells.values()))
        same = TR._path_cells(["/a/" + "m" * 80 + "1/z", "/a/" + "m" * 80 + "2/z"], 30)
        self.assertEqual(len(set(same.values())), 2)

    def test_markdown_tables_show_distinct_project_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = load_config(home)
            base = "C:\\Users\\nicol\\AppData\\Roaming\\Claude\\scratch-workspaces\\5c587efe-b2e0-4b6c-9f2f\\"
            for i in range(3):
                s = Synth(home, session_id=f"w{i}", cwd=base + f"scratch-2026-12-0{i + 1}-efd48e")
                s.n = i * 100
                _read_twice_and_fail(s)
            report = TR.build_trends(EventStore(home, cfg), cfg, {}, days=0, now_ns=NOW)
            md = TR.render_trends_markdown(report)
        part = md.split("## Par projet", 1)[1].split("\n\n", 2)[1]
        rows = [line.split("|")[1].strip() for line in part.splitlines()[2:] if line.startswith("| `")]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(set(rows)), 3)
        self.assertTrue(all("efd48e" in r for r in rows))

    def test_proposals_labels_are_distinct_and_usable_with_draft(self) -> None:
        def shape(sid: str) -> dict[str, Any]:
            cmd = {"op": "run_script", "label": "python script.py", "n": 2, "rt": 2, "st": 1, "chars": 400,
                   "sv": PR._pack({"uncached_low": 10, "uncached_high": 20, "total_low": 10, "total_high": 20})}
            return {"version": PR.SHAPES_VERSION, "client": "codex", "session_id": sid, "project": "/p", "model": "m",
                    "first_ns": None, "last_ns": None, "first_time": "2026-12-01T08:00:00Z",
                    "last_time": "2026-12-01T09:00:00Z", "calls": 10, "shapes": [], "tools": {}, "sequences": [],
                    "chains": [], "commands": [dict(cmd, h="aaaa"), dict(cmd, h="bbbb")], "paragraphs": [],
                    "delegations": [], "dropped": {}, "error": None}
        patterns = PR.mine_patterns([shape(f"s{i}") for i in range(3)], 3)
        labels = [p["label"] for p in patterns]
        self.assertEqual(len(labels), 2)
        self.assertEqual(len(set(labels)), 2)
        for p in patterns:
            fp = p["label"].rsplit("[", 1)[1].rstrip("]")
            self.assertTrue(p["label"].startswith("commande run_script : python script.py ["))
            self.assertIs(PR.select_pattern(patterns, fp), p)


if __name__ == "__main__":
    unittest.main()
