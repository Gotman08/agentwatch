"""Store construit par une version anterieure des lecteurs : version du lecteur par fichier, relecture sure
(`agentwatch reimport`), sessions fantomes des pages retirees avant leur relecture, rang de depart d'une page, lignes
de `sessions` et `doctor`.

# * Cas SYNTHETIQUES minimaux reproduisant les cas reels du 2026-12-12 (store de la version 1.0.0 mis a jour) : echecs
#   d'exec Codex absents apres la mise a jour (019a0b05, 01a16dec), reprise Claude lue a l'envers (2cd0fb76 a 0 appel,
#   17cbec2b compte pour les deux), page de fil Codex relue en partie pendant qu'elle restait une session a part
#   (01a0e860), page vue vide puis numerotee depuis 0 (01a0e85f). L'ancienne lecture est simulee en desactivant la
#   correction pendant le premier import, puis en retirant la version du lecteur de l'etat (comme l'ecrivait 1.0.0).
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import cli
from agentwatch.collector import reimport as RI
from agentwatch.collector import rollouts as R
from agentwatch.collector import transcripts as T
from agentwatch.collector.store import EventStore, session_key
from agentwatch.config import load_config, set_hint_home
from agentwatch.core.schema import empty_event
from agentwatch.core.session import load_session
from tests.test_codex_rollout_fixes import PAGE, ROOT, page_builder
from tests.test_collect_claude_lineage import BASE, SID2, SID3, _LineageBase, _lines, _own
from tests.test_collect_claude_transcripts import SID, Tx, _usage
from tests.test_console import Fixture as ConsoleFixture
from tests.test_rollouts import RolloutBuilder

CHILD = "01a0bbbb-0000-7000-8000-0000000000c1"


def _forget_caches() -> None:
    """Comme un nouveau processus : index des transcripts et comptes notes oublies."""
    for cache in (T._INDEX_CACHE, T._SAVED_AT, T._DIRTY, T._HOOK_CACHE):
        cache.clear()
    RI._NOTED.clear()


class _CodexHome(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.sessions = root / "home", root / "sessions"
        self.day = self.sessions / "2026" / "09" / "19"
        self.day.mkdir(parents=True)
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "health": {"codex_sessions_dir": str(self.sessions)}, "rollouts": {"background_priority": False,
                                                                              "auto_import": False},
            "transcripts": {"auto_import": False, "claude_projects_dir": str(root / "projets")}}), encoding="utf-8")
        self.cfg = load_config(self.home)
        self.store = EventStore(self.home, self.cfg)
        _forget_caches()

    def tearDown(self) -> None:
        _forget_caches()
        set_hint_home(None)
        self.tmp.cleanup()

    def write(self, b: RolloutBuilder, page: str | None = None, hour: int = 10) -> str:
        p = self.day / (f"rollout-2026-09-19T{hour:02d}-00-00-{b.thread_id}" + (f"_{page}" if page else "") + ".jsonl")
        p.write_text(b.text(), encoding="utf-8", newline="\n")
        return str(p)

    def main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(cli, "_client_version", return_value=(None, None)), \
                mock.patch("pathlib.Path.home", return_value=Path(self.tmp.name) / "userhome"):
            code = cli.main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def calls(self, sid: str = ROOT) -> dict[str, str]:
        v = load_session(self.store, "codex", session_key(sid), self.cfg)
        return {c.call_id: c.status for c in v.calls}

    def events(self, sid: str = ROOT) -> list[dict[str, Any]]:
        return self.store.read_session_events("codex", session_key(sid))[0]

    def keys(self) -> list[str]:
        return sorted(k for _c, k, _ in self.store.iter_sessions())

    def strip_readers(self) -> None:
        """Etat tel que l'ecrivait la version 1.0.0 : aucune version de lecteur."""
        state = R.load_state(str(self.home))
        for st in state["files"].values():
            st.pop("reader", None)
        R.save_state(str(self.home), state)
        _forget_caches()

    def retired(self, client: str = "codex") -> list[Path]:
        root = Path(RI.retired_root(self.home, client))
        return sorted(root.iterdir()) if root.is_dir() else []


# ---------------------------------------------------------------------------------------------- Codex
class _CodexOld(_CodexHome):
    def old_store(self) -> list[str]:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lancer.")
        b.exec_("call_off", [], output="code-mode host is disabled for this thread")
        b.exec_("call_ok", [b.cmd("exec-a", "dir", "liste")], output="Script completed\nok")
        b.fn("call_fn", None, "view_image", {"path": "x.png"}, '{"error": "not found"}')
        b.end_turn("turn-1")
        child = RolloutBuilder(CHILD, parent=ROOT).meta().turn("turn-c", "Sous-tache.")
        child.exec_("call_c", [], output="Script failed\nTypeError: x")
        child.end_turn("turn-c")
        paths = [self.write(b), self.write(child, hour=11)]
        # * lecture de la version 1.0.0 : echecs d'exec absents, erreur de fonction lue comme un succes (meme identifiant
        #   d'evenement que la lecture corrigee : le premier garde gagne, une relecture sur place ne change rien)
        with mock.patch.object(R, "exec_failure", lambda text: None), \
                mock.patch.object(R, "_function_error", lambda text, tool: (None, None)):
            self.assertEqual(R.import_rollouts(self.store, self.cfg, paths)["errors"], [])
        self.strip_readers()
        # * evenement de hook de la meme session, compacte en segment : jamais deplace ni relu
        ev = empty_event()
        ev.update(client="codex", session_id=ROOT, event_id="hook-1", phase="start", call_id="hook-call",
                  tool_name="Bash", received_time_ns=time.time_ns() - 10**12)
        self.store.write_event(ev)
        self.store.compact_session("codex", session_key(ROOT))
        return paths

    def fresh_calls(self, paths: list[str]) -> dict[str, str]:
        home = Path(self.tmp.name) / "neuf"
        home.mkdir()
        store = EventStore(home, self.cfg)
        R.import_rollouts(store, self.cfg, paths)
        v = load_session(store, "codex", session_key(ROOT), self.cfg)
        return {c.call_id: c.status for c in v.calls}


class CodexReimportTests(_CodexOld):
    def test_incremental_pass_keeps_old_events_and_reimport_fixes_them(self) -> None:
        paths = self.old_store()
        # * le defaut : rien n'est relu, les echecs d'exec restent invisibles
        self.assertEqual(R.import_changed_rollouts(self.store, self.cfg)["files_read"], 0)
        self.assertNotIn("call_off", self.calls())
        self.assertNotEqual(self.calls()["call_fn"], "error")
        self.assertEqual(RI.codex_readers(R.load_state(str(self.home)))["stale"], {ROOT})
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertIn("codex : 1 session(s) relue(s)", out)
        self.assertIn("plus aucune session a relire", out)
        calls = self.calls()
        self.assertEqual((calls["call_off"], calls["call_c"], calls["call_fn"]), ("error", "error", "error"))
        self.assertEqual({k: v for k, v in calls.items() if k != "hook-call"}, self.fresh_calls(paths))
        ids = [e["event_id"] for e in self.events()]
        self.assertEqual(len(ids), len(set(ids)), "aucun evenement en double")
        self.assertIn("hook-1", ids)
        seg = self.home / "segments" / "codex" / session_key(ROOT)
        self.assertTrue(any(n.startswith("segment-") and not n.endswith("-rollout.jsonl") for n in os.listdir(seg)),
                        "segment des hooks garde en place")
        self.assertTrue((seg / RI.MARKER_NAME).is_file())
        # * rien n'est supprime : les anciens segments d'import sont mis de cote, une seule fois
        moved = self.retired()
        self.assertEqual(len(moved), 1)
        self.assertTrue(all(n.endswith("-rollout.jsonl") for n in os.listdir(moved[0])))
        state = R.load_state(str(self.home))
        self.assertEqual({st.get("reader") for st in state["files"].values()}, {R.READER_VERSION})
        self.assertNotIn("reimport", state)
        self.assertEqual(self.main("reimport")[1].splitlines()[-1], "aucune session a relire")

    def test_interrupted_reimport_resumes_without_moving_new_segments(self) -> None:
        paths = self.old_store()
        plan = RI.plan_codex(self.home, self.cfg)
        self.assertEqual(RI.mark_codex(self.home, plan), 2)
        # * interruption apres le premier fichier : le second garde sa marque
        R.import_rollouts(self.store, self.cfg, paths[:1], max_bytes=0)
        state = R.load_state(str(self.home))
        self.assertTrue(state["reimport"][ROOT]["moved"])
        self.assertEqual(sum(1 for st in state["files"].values() if st.get("reimport")), 1)
        self.assertEqual(RI.codex_readers(state)["pending"], {ROOT})
        self.assertIn("pas terminee", RI.notice(RI.stored_counts(self.home)) or "")
        # * un passage du collecteur termine la relecture, quelle que soit la fenetre des fichiers
        old = time.time_ns() - 30 * 86400 * 10**9
        for p in paths:
            os.utime(p, ns=(old, old))
        R.import_changed_rollouts(self.store, self.cfg, days=1)
        self.assertEqual(self.calls()["call_c"], "error")
        self.assertEqual(len(self.retired()), 1, "segments de la relecture jamais deplaces")
        ids = [e["event_id"] for e in self.events()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertNotIn("reimport", R.load_state(str(self.home)))
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))

    def test_session_with_a_missing_file_is_kept_and_counted(self) -> None:
        paths = self.old_store()
        os.unlink(paths[1])
        code, out, _ = self.main("reimport")
        self.assertEqual(code, 0)
        self.assertIn("garde(e)s telle(s) quelle(s) (fichier source absent)", out)
        self.assertEqual(self.retired(), [])
        self.assertNotIn("call_off", self.calls(), "anciennes donnees gardees")
        state = R.load_state(str(self.home))
        self.assertEqual(state["reimport_kept"], [ROOT])
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)), "plus annoncee")
        self.assertIn("gardees telles quelles par reimport", self.main("doctor", "--no-codex-trust")[1])

    def test_missing_rollouts_folder_keeps_every_session_to_reread(self) -> None:
        paths = self.old_store()
        away = self.sessions.with_name("ailleurs")
        os.rename(self.sessions, away)          # * disque non monte, HOME ou CODEX_HOME errone, store d'une autre machine
        code, out, _ = self.main("reimport", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(f"dossier des rollouts absent ({self.sessions}) : rien n'est relu", out)
        self.assertNotIn("garde(e)s", out)
        code, out, _ = self.main("reimport")
        self.assertEqual(code, 0)
        self.assertIn("dossier des rollouts absent", out)
        self.assertNotIn("garde(e)s", out)
        self.assertIn("reste : 1 session(s) importee(s) par une version precedente", out.splitlines()[-1])
        state = R.load_state(str(self.home))
        self.assertNotIn("reimport_kept", state)
        self.assertEqual(RI.codex_readers(state)["stale"], {ROOT}, "toujours annoncee")
        self.assertIn("reimport", self.main("sessions")[2])
        os.rename(away, self.sessions)          # * le dossier revient : relue
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertEqual({k: v for k, v in self.calls().items() if k != "hook-call"}, self.fresh_calls(paths))

    def test_missing_rollouts_folder_leaves_a_started_reimport_waiting(self) -> None:
        paths = self.old_store()
        plan = RI.plan_codex(self.home, self.cfg)
        RI.mark_codex(self.home, plan)
        _forget_caches()
        away = self.sessions.with_name("ailleurs")
        os.rename(self.sessions, away)
        code, out, _ = self.main("reimport")
        self.assertEqual(code, 0)
        self.assertIn("dossier des rollouts absent", out)
        self.assertNotIn("relue(s)", out)
        self.assertIn("pas terminee", out.splitlines()[-1])
        self.assertEqual(self.retired(), [])
        os.rename(away, self.sessions)
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertEqual({k: v for k, v in self.calls().items() if k != "hook-call"}, self.fresh_calls(paths))
        self.assertIn("plus aucune session a relire", out)

    def test_dry_run_changes_nothing(self) -> None:
        self.old_store()
        before = Path(R.state_path(str(self.home))).read_bytes()
        code, out, _ = self.main("reimport", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(ROOT, out)
        self.assertIn("rien n'a ete change", out)
        self.assertEqual(Path(R.state_path(str(self.home))).read_bytes(), before)
        self.assertEqual(self.retired(), [])

    def test_sessions_and_doctor_say_it_in_one_line_only_when_needed(self) -> None:
        self.old_store()
        code, out, err = self.main("sessions")
        self.assertEqual(code, 0)
        lines = [ln for ln in err.splitlines() if "reimport" in ln]
        self.assertEqual(len(lines), 1, err)
        self.assertIn("1 session(s) importee(s) par une version precedente d'AgentWatch (codex 1)", lines[0])
        self.assertIn("Sessions a relire :", self.main("doctor", "--no-codex-trust")[1])
        self.assertEqual(self.main("reimport")[0], 0)
        _forget_caches()
        self.assertNotIn("reimport", self.main("sessions")[2])
        self.assertNotIn("Sessions a relire", self.main("doctor", "--no-codex-trust")[1])

    def test_new_store_is_never_announced(self) -> None:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lancer.")
        b.end_turn("turn-1")
        R.import_rollouts(self.store, self.cfg, [self.write(b)])
        self.assertEqual(json.loads(Path(RI.readers_path(self.home)).read_text())["codex"],
                         {"stale": 0, "pending": 0, "kept": 0})
        self.assertNotIn("reimport", self.main("sessions")[2])


# ---------------------------------------------------------------------------------------------- pages Codex
def _old_ids(orig: Any) -> Any:
    def old(path: str) -> tuple[str | None, str | None]:
        t, p = orig(path)
        return (p or t), None            # * ancienne lecture du nom : le DERNIER identifiant, pris pour le fil
    return old


class PhantomPageTests(_CodexHome):
    def old_phantom(self, responses: int = 1) -> list[str]:
        base = RolloutBuilder(ROOT).meta().turn("turn-1", "Debut.")
        base.exec_("call_1", [base.cmd("exec-a", "dir", "liste")])
        base.end_turn("turn-1")
        page = page_builder(base, ROOT)
        page.turn("turn-2", "Suite.")
        for i in range(responses):
            page.exec_(f"call_p{i}", [page.cmd(f"exec-p{i}", "dir", "liste " * 40)])
        page.end_turn("turn-2")
        paths = [self.write(base), self.write(page, PAGE, hour=11)]
        with mock.patch.object(R, "rollout_ids", _old_ids(R.rollout_ids)):
            R.import_rollouts(self.store, self.cfg, paths)
        self.assertEqual(self.keys(), sorted([session_key(ROOT), session_key(PAGE)]))
        return paths

    def test_phantom_is_retired_before_a_bounded_reread(self) -> None:
        paths = self.old_phantom(responses=12)
        out = R.import_rollouts(self.store, self.cfg, paths, max_bytes=2000)
        self.assertGreaterEqual(out["more"], 1, "page relue en partie")
        # * pendant la relecture, les appels de la page ne sont comptes que dans son fil
        self.assertEqual(self.keys(), [session_key(ROOT)])
        self.assertEqual(out.get("retired_sessions"), [PAGE])
        for _ in range(50):
            if not R.import_rollouts(self.store, self.cfg, paths, max_bytes=2000)["more"]:
                break
        self.assertTrue({f"exec-p{i}" for i in range(12)} <= set(self.calls()))

    def test_refused_retirement_waits_and_is_retried_without_rollout_change(self) -> None:
        paths = self.old_phantom()
        real = R.retire_phantom_session
        with mock.patch.object(R, "retire_phantom_session", return_value=("failed", None)):
            out = R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(out["deferred"], 1)
        # * page non relue : ses appels restent dans la seule session fantome (jamais comptes deux fois)
        self.assertIn("exec-p0", self.calls(PAGE))
        self.assertNotIn("exec-p0", self.calls(ROOT))
        with mock.patch.object(R, "retire_phantom_session", side_effect=real):
            out = R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(out.get("retired_sessions"), [PAGE])
        self.assertEqual(self.keys(), [session_key(ROOT)])
        self.assertIn("exec-p0", self.calls(ROOT))
        self.assertNotIn("phantom_pages", R.load_state(str(self.home)))
        self.assertEqual(len(paths), 2)

    def test_pending_retirement_of_a_page_already_reread_is_done_without_opening_a_rollout(self) -> None:
        paths = self.old_phantom()
        # * etat laisse par la version precedente de la correction : page relue, fantome encore en attente
        with mock.patch.object(R, "_retire", return_value=True):
            R.import_rollouts(self.store, self.cfg, paths)
        state = R.load_state(str(self.home))
        state["phantom_pages"] = {R.state_key(paths[1]): PAGE}
        R.save_state(str(self.home), state)
        boom = AssertionError("rollout ouvert")
        with mock.patch.object(R.RIO, "open_at", side_effect=boom), mock.patch.object(R, "open_rollout", side_effect=boom):
            out = R.import_changed_rollouts(self.store, self.cfg)
            self.assertEqual((out["files_read"], out.get("retired_sessions")), (0, [PAGE]))
            self.assertEqual(self.keys(), [session_key(ROOT)])
            self.assertNotIn("phantom_pages", R.load_state(str(self.home)))
            # * passage sans rien en attente ni de nouveau : l'etat n'est pas reecrit
            stamp = os.stat(R.state_path(str(self.home))).st_mtime_ns
            R.import_changed_rollouts(self.store, self.cfg)
            self.assertEqual(os.stat(R.state_path(str(self.home))).st_mtime_ns, stamp)

    def test_reimport_of_a_session_with_a_phantom_page(self) -> None:
        self.old_phantom()
        self.strip_readers()
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.keys(), [session_key(ROOT)])
        self.assertTrue({"exec-a", "exec-p0"} <= set(self.calls()))
        self.assertTrue((self.home / "import" / "retired-sessions" / "codex" / session_key(PAGE)).is_dir())
        idx = sorted(e["usage"]["index"] for e in self.events() if (e.get("usage") or {}).get("scope") == "response")
        self.assertEqual(idx, list(range(len(idx))))


class PageSeedTests(_CodexHome):
    def base_and_page(self) -> tuple[RolloutBuilder, RolloutBuilder]:
        base = RolloutBuilder(ROOT).meta().turn("turn-1", "Debut.")
        base.exec_("call_1", [base.cmd("exec-a", "dir", "liste")])
        base.end_turn("turn-1")
        page = page_builder(base, ROOT)
        page.turn("turn-2", "Suite.")
        page.exec_("call_p", [page.cmd("exec-p", "dir", "liste")])
        page.add("compacted", {"message": "resume", "window_number": 1, "replacement_history": []})
        page.end_turn("turn-2")
        return base, page

    def indexes(self) -> list[int]:
        return sorted(e["usage"]["index"] for e in self.events() if (e.get("usage") or {}).get("scope") == "response")

    def test_page_seen_empty_first_keeps_the_numbering_of_its_base(self) -> None:
        base, page = self.base_and_page()
        pb = self.write(base)
        pp = self.day / f"rollout-2026-09-19T11-00-00-{ROOT}_{PAGE}.jsonl"
        pp.write_bytes(b"")                       # * Codex vient de creer le fichier, session_meta pas encore ecrit
        R.import_rollouts(self.store, self.cfg, [pb, str(pp)])
        self.write(page, PAGE, hour=11)
        old = time.time_ns() + 10**9
        os.utime(pp, ns=(old, old))
        R.import_rollouts(self.store, self.cfg, [pb, str(pp)])
        st = R.load_state(str(self.home))["files"][R.state_key(str(pp))]
        self.assertEqual(st["index_base"], base.responses)
        self.assertEqual(self.indexes(), list(range(base.responses + page.responses - 100)))

    def test_truncated_page_keeps_its_starting_rank(self) -> None:
        base, page = self.base_and_page()
        pb, pp = self.write(base), self.write(page, PAGE, hour=11)
        R.import_rollouts(self.store, self.cfg, [pb, pp])
        key = R.state_key(pp)
        first = R.load_state(str(self.home))["files"][key]
        lines = Path(pp).read_text(encoding="utf-8").splitlines(keepends=True)
        Path(pp).write_text("".join(lines[:2]), encoding="utf-8")      # * fichier remplace par un plus court
        R.import_rollouts(self.store, self.cfg, [pb, pp])
        st = R.load_state(str(self.home))["files"][key]
        self.assertEqual((st["index_base"], st["window_base"], st["reader"]),
                         (first["index_base"], first["window_base"], first["reader"]))

    def test_restart_state_keeps_only_the_seed_and_the_reader(self) -> None:
        self.assertEqual(R._restart_state({"index_base": 7, "window": 4, "window_base": 2, "offset": 99, "responses": 3}),
                         {"index_base": 7, "window_base": 2, "window": 2})
        self.assertEqual(R._restart_state({"offset": 5, "reader": 2}), {"reader": 2})


# ---------------------------------------------------------------------------------------------- Claude Code
def _reversed(orig: Any) -> Any:
    def wrong(a: dict[str, Any], b: dict[str, Any]) -> bool | None:
        v = orig(a, b)
        return None if v is None else not v      # * sens de la copie lu a l'envers (1.0.0, dates des fichiers)
    return wrong


class _ClaudeHome(_LineageBase):
    def setUp(self) -> None:
        super().setUp()
        _forget_caches()
        self.write_config({"auto_import": False}, health={"codex_sessions_dir": str(Path(self.tmp.name) / "codex")},
                          rollouts={"auto_import": False})

    def tearDown(self) -> None:
        _forget_caches()
        set_hint_home(None)
        super().tearDown()

    def resume(self) -> None:
        parent = Tx(start=BASE)
        parent.prompt("A", "p1")
        parent.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("B", "p2")
        parent.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        own = _own(BASE + timedelta(hours=1), 1000, "C", "r3", 5)
        self.put_lines(SID, _lines(parent, SID))
        self.put_lines(SID2, _lines(parent, SID2) + _lines(own, SID2))

    def strip_readers(self) -> None:
        index = T.load_index(str(self.home))
        for e in index["files"].values():
            e.pop("reader", None)
        T.save_index(str(self.home), index)
        _forget_caches()

    def main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(cli, "_client_version", return_value=(None, None)), \
                mock.patch("pathlib.Path.home", return_value=Path(self.tmp.name) / "userhome"):
            code = cli.main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()


class ClaudeReimportTests(_ClaudeHome):
    def test_reversed_resume_is_fixed_by_reimport(self) -> None:
        self.resume()
        with mock.patch.object(T, "_copy_direction", _reversed(T._copy_direction)):
            self.run_import()
        self.strip_readers()
        # * hook de la session d'origine (segment compacte) : garde en place
        store = EventStore(self.home, self.cfg)
        ev = empty_event()
        ev.update(client="claude-code", session_id=SID, event_id="hook-1", phase="start", call_id="hook-call",
                  tool_name="Bash", received_time_ns=time.time_ns() - 10**12)
        store.write_event(ev)
        store.compact_session("claude-code", session_key(SID))
        self.assertEqual((self.counted(self.home, self.cfg, SID)[0], self.counted(self.home, self.cfg, SID2)[0]),
                         ([], ["r1", "r2", "r3"]), "le defaut reproduit : l'origine a 0 requete")
        self.run_import()                         # * passage incremental : rien n'est relu, rien ne change
        self.assertEqual(self.counted(self.home, self.cfg, SID)[0], [])
        self.assertEqual(RI.claude_readers(T.load_index(str(self.home)))["stale"], {SID, SID2})
        code, out, err = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0, out + err)
        self.assertIn("claude-code : 2 session(s) a relire", out)
        self.assertIn("dont 1 groupe(s) de reprises relu(s) ensemble", out)
        self.assertEqual((self.counted(self.home, self.cfg, SID)[0], self.counted(self.home, self.cfg, SID2)[0]),
                         (["r1", "r2"], ["r3"]))
        evs = store.read_session_events("claude-code", SID)[0]
        ids = [e["event_id"] for e in evs]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("hook-1", ids)
        totals = [e for e in evs if e.get("phase") == "usage" and e["usage"]["scope"] == "session"]
        self.assertEqual(len(totals), 1, "total de session reecrit une fois")
        self.assertEqual(len(os.listdir(RI.retired_root(self.home, "claude-code"))), 2)
        index = T.load_index(str(self.home))
        self.assertEqual({e.get("reader") for e in index["files"].values()}, {T.READER_VERSION})
        self.assertFalse(any("reimport" in (s or {}) for s in index["sessions"].values()))
        self.assertIn("plus aucune session a relire", out)

    def test_resume_group_with_a_deleted_member_is_kept(self) -> None:
        self.resume()
        self.run_import()                         # * sens juste ; seule la version du lecteur manque
        self.strip_readers()
        os.unlink(self.slug / f"{SID}.jsonl")     # * Claude Code a efface l'origine
        self.run_import()
        code, out, _ = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0)
        self.assertIn("(transcript disparu)", out)
        # * la copie relue seule compterait l'historique recopie, deja compte dans l'origine : gardee telle quelle
        self.assertEqual(self.counted(self.home, self.cfg, SID2)[0], ["r3"])
        self.assertFalse(Path(RI.retired_root(self.home, "claude-code")).exists())
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))

    def test_missing_projects_folder_keeps_every_group_to_reread(self) -> None:
        self.resume()
        with mock.patch.object(T, "_copy_direction", _reversed(T._copy_direction)):
            self.run_import()
        self.strip_readers()
        away = self.projects.with_name("ailleurs")
        os.rename(self.projects, away)          # * disque non monte, HOME errone, store d'une autre machine
        code, out, _ = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0)
        self.assertIn(f"dossier des transcripts absent ({self.projects}) : rien n'est relu", out)
        self.assertNotIn("garde(e)s", out)
        self.assertIn("reste : 2 session(s) importee(s) par une version precedente", out.splitlines()[-1])
        index = T.load_index(str(self.home))
        self.assertFalse(any(s.get("reimport_kept") for s in index["sessions"].values()))
        self.assertEqual(RI.claude_readers(index)["stale"], {SID, SID2}, "toujours annoncees")
        os.rename(away, self.projects)          # * le dossier revient : relues
        code, out, err = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0, out + err)
        self.assertEqual((self.counted(self.home, self.cfg, SID)[0], self.counted(self.home, self.cfg, SID2)[0]),
                         (["r1", "r2"], ["r3"]))

    def test_import_session_of_a_new_session_is_not_announced(self) -> None:
        self.resume()
        store = EventStore(self.home, self.cfg)
        ev = empty_event()
        ev.update(client="claude-code", session_id=SID, event_id="hook-1", phase="session_start",
                  received_time_ns=time.time_ns() - 10**12)
        store.write_event(ev)
        self.assertEqual(self.main("import-transcripts", "--session", SID)[0], 0)
        self.run_import()
        self.assertNotIn(SID, RI.claude_readers(T.load_index(str(self.home)))["stale"])


# ---------------------------------------------------------------------------------------------- relecture sure
# * Invariants : un evenement des anciens segments est relu ou reste dans le store (jamais perdu en silence) ; rien
#   n'est compte deux fois ; chaque etape se reprend apres une interruption entre deux ecritures ; une session dont un
#   fichier source manque est gardee telle quelle et comptee ; segments des hooks jamais deplaces.
CHILD2 = "01a0bbbb-0000-7000-8000-0000000000c2"


class CodexSafetyTests(_CodexOld):
    def snapshot(self, sid: str = ROOT) -> dict[str, Any]:
        """Evenements de la session par identifiant (une ligne en double ferait echouer la comparaison)."""
        evs = self.events(sid)
        out = {e["event_id"]: e for e in evs}
        self.assertEqual(len(out), len(evs), "aucun evenement en double")
        return out

    def rollout_segments(self) -> list[str]:
        seg = self.home / "segments" / "codex" / session_key(ROOT)
        return sorted(n for n in os.listdir(seg) if n.endswith("-rollout.jsonl"))

    def mark(self) -> None:
        """`reimport` interrompu juste apres la marque (Ctrl+C, coupure) : etat marque, rien deplace."""
        plan = RI.plan_codex(self.home, self.cfg)
        self.assertEqual(len(plan["units"]), 1)
        RI.mark_codex(self.home, plan)
        _forget_caches()

    def test_subagent_born_after_the_mark_is_read_after_the_set_aside(self) -> None:
        self.old_store()
        old = self.rollout_segments()
        self.mark()
        child = RolloutBuilder(CHILD2, parent=ROOT).meta().turn("turn-n", "Nouvelle sous-tache.")
        child.exec_("call_new", [child.cmd("exec-new", "dir", "liste")], output="Script completed\nok")
        child.end_turn("turn-n")
        now = time.time()
        os.utime(self.write(child, hour=12), (now, now))     # * fil neuf, lu en premier par le collecteur
        R.import_changed_rollouts(self.store, self.cfg, days=7)
        calls = self.calls()
        self.assertIn("exec-new", calls, "evenements du sous-agent ne depuis la marque gardes")
        self.assertEqual(calls["call_off"], "error", "anciens fichiers relus")
        moved = self.retired()
        self.assertEqual(len(moved), 1)
        self.assertEqual(sorted(os.listdir(moved[0])), old, "seuls les anciens segments sont mis de cote")
        self.assertEqual(R.import_changed_rollouts(self.store, self.cfg, days=7)["files_read"], 0)
        self.assertIn("exec-new", self.calls())
        self.snapshot()

    def test_unread_base_of_a_phantom_page_is_read_after_the_set_aside(self) -> None:
        base = RolloutBuilder(ROOT).meta().turn("turn-1", "Debut.")
        base.exec_("call_1", [base.cmd("exec-a", "dir", "liste")])
        base.end_turn("turn-1")
        page = page_builder(base, ROOT)
        page.turn("turn-2", "Suite.")
        page.exec_("call_p0", [page.cmd("exec-p0", "dir", "liste")])
        page.end_turn("turn-2")
        self.write(base)
        pp = self.write(page, PAGE, hour=11)
        with mock.patch.object(R, "rollout_ids", _old_ids(R.rollout_ids)):
            R.import_rollouts(self.store, self.cfg, [pp])      # * ancienne version : la page seule (base hors fenetre)
        self.strip_readers()
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertTrue({"exec-a", "exec-p0"} <= set(self.calls()), "la base lue avant la page est gardee")
        self.snapshot()
        self.assertEqual(self.main("reimport")[1].splitlines()[-1], "aucune session a relire")

    def test_file_deleted_after_the_mark_leaves_the_session_untouched(self) -> None:
        paths = self.old_store()
        before, files = self.snapshot(), R.load_state(str(self.home))["files"]
        self.mark()
        os.unlink(paths[1])                      # * fil archive ou efface avant la reprise
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertIn("relecture annulee", out)
        self.assertEqual(self.snapshot(), before, "anciens evenements gardes, hooks compris")
        state = R.load_state(str(self.home))
        self.assertEqual(state["files"], files, "etat d'avant la marque")
        self.assertNotIn("reimport", state)
        self.assertEqual(state["reimport_kept"], [ROOT])
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))
        self.assertNotIn("reimport", self.main("sessions", "--all")[2])

    def test_every_file_deleted_after_the_mark_ends_the_reimport(self) -> None:
        paths = self.old_store()
        before = self.snapshot()
        self.mark()
        for p in paths:
            os.unlink(p)
        R.import_changed_rollouts(self.store, self.cfg)        # * le collecteur termine (ici : annule) la relecture
        state = R.load_state(str(self.home))
        self.assertNotIn("reimport", state)
        self.assertEqual(state["reimport_kept"], [ROOT])
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))
        self.assertEqual(self.main("reimport")[1].splitlines()[-1], "aucune session a relire")

    def test_file_deleted_during_the_reread_puts_everything_back(self) -> None:
        paths = self.old_store()
        before, files, old = self.snapshot(), R.load_state(str(self.home))["files"], self.rollout_segments()
        self.mark()
        R.import_rollouts(self.store, self.cfg, paths[:1], max_bytes=0)     # * fil principal relu, puis arret
        self.assertNotEqual(self.snapshot(), before)
        os.unlink(paths[1])
        _forget_caches()
        R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(self.snapshot(), before, "anciens segments remis, relecture partielle mise de cote")
        self.assertEqual(self.rollout_segments(), old)
        state = R.load_state(str(self.home))
        self.assertEqual(state["files"], files)
        self.assertNotIn("reimport", state)
        moved = self.retired()
        self.assertEqual([p.name.endswith(RI.UNDONE_SUFFIX) for p in moved], [True])
        self.assertTrue(os.listdir(moved[0]), "relecture partielle gardee, jamais supprimee")
        self.assertEqual(R.import_changed_rollouts(self.store, self.cfg)["files_read"], 0)
        self.assertEqual(self.snapshot(), before)

    def test_file_deleted_between_the_plan_and_the_reread_is_caught_at_the_set_aside(self) -> None:
        paths = self.old_store()
        before, files = self.snapshot(), R.load_state(str(self.home))["files"]
        plan = RI.plan_codex(self.home, self.cfg)
        RI.mark_codex(self.home, plan)
        os.unlink(paths[1])                      # * apres le plan de `reimport`, avant sa relecture
        _forget_caches()
        RI.run_codex(self.store, self.cfg, plan)
        self.assertEqual(self.snapshot(), before, "rien deplace, rien relu")
        state = R.load_state(str(self.home))
        self.assertEqual(state["files"], files)
        self.assertNotIn("reimport", state)
        self.assertEqual(state["reimport_kept"], [ROOT])
        self.assertEqual(self.retired(), [])

    def test_file_deleted_during_the_reimport_is_reported_as_kept_not_reread(self) -> None:
        paths = self.old_store()
        before = self.snapshot()
        real = RI.run_codex

        def run(store: Any, cfg: Any, plan: Any, sink: Any = None) -> Any:
            os.unlink(paths[1])                  # * apres la marque, avant la mise de cote
            return real(store, cfg, plan, sink)

        with mock.patch.object(RI, "run_codex", run):
            code, out, err = self.main("reimport")
        self.assertIn("codex : 0 session(s) relue(s)", out)
        self.assertIn(f"garde(e)s telle(s) quelle(s) (fichier source disparu ou illisible pendant la relecture) : {ROOT}",
                      out)
        self.assertEqual(code, 0, err)
        self.assertNotIn("FileNotFoundError", err, "fichier de la session annulee pas lu : aucune erreur de collecte")
        self.assertFalse(R.load_state(str(self.home)).get("errors"))
        _forget_caches()
        self.assertEqual(self.snapshot(), before)

    def test_refused_set_aside_is_reported_as_not_finished_not_reread(self) -> None:
        self.old_store()
        before = self.snapshot()
        with mock.patch.object(RI, "set_aside", return_value=("failed", "PermissionError: refus")):
            code, out, err = self.main("reimport")
        self.assertEqual(code, 1, out + err)
        self.assertIn("codex : 0 session(s) relue(s)", out)
        self.assertIn(f"relecture pas terminee, reprise par le prochain", out)
        self.assertIn(ROOT, out.split("relecture pas terminee", 1)[1])
        self.assertEqual(len([ln for ln in err.splitlines() if "non deplaces" in ln]), 1, "une fois, pas une par fichier")
        self.assertEqual(len(R.load_state(str(self.home)).get("errors") or []), 1)
        _forget_caches()
        self.assertEqual(self.snapshot(), before, "rien deplace, rien relu")
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertIn("codex : 1 session(s) relue(s)", out)

    def test_refused_undo_without_work_says_what_is_left_and_fails(self) -> None:
        paths = self.old_store()
        self.mark()
        os.unlink(paths[1])
        _forget_caches()
        with mock.patch.object(RI, "move_back", return_value="PermissionError: refus"):
            code, out, err = self.main("reimport")
        self.assertEqual(code, 1, out + err)
        self.assertIn("anciens segments non remis", err)
        self.assertTrue(out.splitlines()[-1].startswith("reste : relecture de 1 session(s) commencee"), out)
        _forget_caches()
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.splitlines()[-1], "aucune session a relire")

    def test_session_filter_ends_on_the_same_rule_with_or_without_work(self) -> None:
        self.old_store()
        other = "01a0cccc-0000-7000-8000-000000000002"
        b = RolloutBuilder(other).meta().turn("turn-x", "Autre.")
        b.exec_("call_x", [b.cmd("exec-x", "dir", "liste")])
        b.end_turn("turn-x")
        R.import_rollouts(self.store, self.cfg, [self.write(b, hour=9)])
        self.strip_readers()
        for _ in range(2):              # * avec relecture, puis sans : la derniere ligne dit la meme chose
            _forget_caches()
            code, out, err = self.main("reimport", "--session", ROOT[:13])
            self.assertEqual(code, 0, out + err)
            self.assertTrue(out.splitlines()[-1].startswith("reste : 1 session(s)"), out)

    def test_undo_cut_right_after_moving_the_partial_reread_is_finished_even_if_the_file_comes_back(self) -> None:
        paths = self.old_store()
        ids = {e["event_id"] for e in self.events()}
        self.mark()
        R.import_rollouts(self.store, self.cfg, paths[:1], max_bytes=0)     # * mise de cote faite, fil principal relu
        saved = Path(paths[1]).read_bytes()
        os.unlink(paths[1])
        _forget_caches()
        real = RI.move_new_aside

        def cut(*a: Any, **k: Any) -> Any:
            real(*a, **k)
            raise KeyboardInterrupt      # * coupure juste apres le premier deplacement de l'annulation

        with mock.patch.object(RI, "move_new_aside", cut), self.assertRaises(KeyboardInterrupt):
            R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(R.load_state(str(self.home))["reimport"][ROOT].get("undo"), "aside", "intention enregistree")
        Path(paths[1]).write_bytes(saved)    # * le fichier revient
        _forget_caches()
        R.import_changed_rollouts(self.store, self.cfg)
        _forget_caches()
        self.assertEqual({e["event_id"] for e in self.events()}, ids, "annulation finie : anciens evenements remis")
        self.assertNotIn("reimport", R.load_state(str(self.home)))
        self.assertEqual(self.main("reimport")[0], 0)
        _forget_caches()
        self.assertEqual({k: v for k, v in self.calls().items() if k != "hook-call"}, self.fresh_calls(paths), "relu")

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, "droits POSIX, hors root")
    def test_marked_file_no_longer_listed_cancels_the_reimport(self) -> None:
        paths = self.old_store()
        before = self.snapshot()
        self.mark()
        folder = os.path.dirname(paths[1])
        os.chmod(folder, 0o311)         # * traversable, pas listable : le fichier existe mais n'est plus trouve
        try:
            code, out, err = self.main("reimport", "--client", "codex")
            self.assertIn("(fichier source illisible pendant la relecture : relecture annulee)", out)
            _forget_caches()
            self.assertEqual(self.snapshot(), before, "anciens evenements remis")
            self.assertNotIn("reimport", R.load_state(str(self.home)))
        finally:
            os.chmod(folder, 0o755)

    def test_interrupted_set_aside_resumes_in_the_same_folder(self) -> None:
        paths = self.old_store()
        self.mark()
        real, moved = os.replace, []

        def cut(src: Any, dst: Any) -> None:
            if "retired-sessions" in os.fspath(dst) and moved:
                raise KeyboardInterrupt          # * coupure entre deux deplacements
            moved.append(dst)
            real(src, dst)

        with mock.patch.object(os, "replace", cut), self.assertRaises(KeyboardInterrupt):
            R.import_rollouts(self.store, self.cfg, paths, max_bytes=0)
        self.assertFalse(R.load_state(str(self.home))["reimport"][ROOT].get("moved"))
        _forget_caches()
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertEqual({k: v for k, v in self.calls().items() if k != "hook-call"}, self.fresh_calls(paths))
        self.snapshot()
        self.assertEqual(len(self.retired()), 1, "un seul dossier : le meme apres la reprise")

    def test_interrupted_undo_resumes(self) -> None:
        paths = self.old_store()
        before = self.snapshot()
        self.mark()
        R.import_rollouts(self.store, self.cfg, paths[:1], max_bytes=0)
        os.unlink(paths[1])
        _forget_caches()
        with mock.patch.object(RI, "move_back", side_effect=KeyboardInterrupt, create=True), self.assertRaises(KeyboardInterrupt):
            R.import_changed_rollouts(self.store, self.cfg)
        self.assertTrue(R.load_state(str(self.home))["reimport"][ROOT].get("undo"), "1re etape enregistree")
        _forget_caches()
        R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn("reimport", R.load_state(str(self.home)))

    def test_phantom_of_a_marked_page_stays_until_the_page_is_reread(self) -> None:
        base = RolloutBuilder(ROOT).meta().turn("turn-1", "Debut.")
        base.exec_("call_1", [base.cmd("exec-a", "dir", "liste")])
        base.end_turn("turn-1")
        page = page_builder(base, ROOT)
        page.turn("turn-2", "Suite.")
        page.exec_("call_p0", [page.cmd("exec-p0", "dir", "liste")])
        page.end_turn("turn-2")
        pb, pp = self.write(base), self.write(page, PAGE, hour=11)
        with mock.patch.object(R, "rollout_ids", _old_ids(R.rollout_ids)):
            R.import_rollouts(self.store, self.cfg, [pb, pp])     # * ancienne version : page lue comme un fil a part
        self.strip_readers()
        plan = RI.plan_codex(self.home, self.cfg)
        RI.mark_codex(self.home, plan)
        _forget_caches()
        R.import_rollouts(self.store, self.cfg, [pb], max_bytes=0)     # * la base relue, la page pas encore
        self.assertIn("exec-p0", self.calls(PAGE), "session fantome gardee tant que sa page n'est pas relue")
        os.unlink(pp)                                                  # * puis la page disparait : relecture annulee
        _forget_caches()
        R.import_changed_rollouts(self.store, self.cfg)
        self.assertIn("exec-p0", self.calls(PAGE))
        self.assertIn("exec-a", self.calls(ROOT))

    def test_page_reread_then_file_deleted_puts_its_phantom_session_back(self) -> None:
        base = RolloutBuilder(ROOT).meta().turn("turn-1", "Debut.")
        base.exec_("call_1", [base.cmd("exec-a", "dir", "liste")])
        base.end_turn("turn-1")
        page = page_builder(base, ROOT)
        page.turn("turn-2", "Suite.")
        page.exec_("call_p0", [page.cmd("exec-p0", "dir", "liste")])
        page.end_turn("turn-2")
        child = RolloutBuilder(CHILD, parent=ROOT).meta().turn("turn-c", "Sous-tache.")
        child.exec_("call_c", [], output="Script failed\nTypeError: x")
        child.end_turn("turn-c")
        pb, pp = self.write(base), self.write(page, PAGE, hour=11)
        pc = self.write(child, hour=12)
        with mock.patch.object(R, "rollout_ids", _old_ids(R.rollout_ids)):
            R.import_rollouts(self.store, self.cfg, [pb, pp, pc])     # * ancienne version : page lue comme un fil a part
        self.strip_readers()
        before, files = {sid: self.snapshot(sid) for sid in (ROOT, PAGE)}, R.load_state(str(self.home))["files"]
        self.assertIn("exec-p0", self.calls(PAGE))
        plan = RI.plan_codex(self.home, self.cfg)
        RI.mark_codex(self.home, plan)
        _forget_caches()
        R.import_rollouts(self.store, self.cfg, [pb, pp], max_bytes=0)     # * base et page relues : fantome retiree
        self.assertNotIn(session_key(PAGE), self.keys())
        os.unlink(pp)              # * puis la page disparait (sous-agent pas encore relu) : relecture annulee
        _forget_caches()
        R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual({sid: self.snapshot(sid) for sid in (ROOT, PAGE)}, before, "session de la page remise, rien perdu")
        state = R.load_state(str(self.home))
        self.assertEqual(state["files"], {k: v for k, v in files.items()})
        self.assertNotIn("reimport", state)
        self.assertNotIn("phantom_pages", state)
        self.assertEqual(R.import_changed_rollouts(self.store, self.cfg)["files_read"], 0)
        self.assertEqual({sid: self.snapshot(sid) for sid in (ROOT, PAGE)}, before)

    def cut_undo_then_file_back(self) -> tuple[list[str], dict[str, Any]]:
        """Annulation coupee apres sa 1re etape (relecture partielle mise de cote), puis le fichier revient."""
        paths = self.old_store()
        before = self.snapshot()
        self.mark()
        R.import_rollouts(self.store, self.cfg, paths[:1], max_bytes=0)
        saved = Path(paths[1]).read_bytes()
        os.unlink(paths[1])
        _forget_caches()
        with mock.patch.object(RI, "move_back", side_effect=KeyboardInterrupt, create=True), self.assertRaises(KeyboardInterrupt):
            R.import_changed_rollouts(self.store, self.cfg)
        Path(paths[1]).write_bytes(saved)              # * le fichier revient (restauration) avant la reprise
        _forget_caches()
        direct = R.import_rollouts(self.store, self.cfg, paths, max_bytes=0)
        self.assertEqual((direct["files"], direct["events"]), (0, 0), "relecture directe : rien lu avant la fin de l'annulation")
        return paths, before

    def test_undo_cut_after_its_first_step_is_ended_by_the_collector_even_if_the_file_comes_back(self) -> None:
        _paths, before = self.cut_undo_then_file_back()
        R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(self.snapshot(), before, "annulation terminee, rien compte deux fois")
        self.assertNotIn("reimport", R.load_state(str(self.home)))

    def test_undo_cut_after_its_first_step_is_ended_by_reimport_even_if_the_file_comes_back(self) -> None:
        _paths, before = self.cut_undo_then_file_back()
        code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertIn("relecture annulee", out)
        self.assertEqual(self.snapshot(), before, "annulation terminee, rien compte deux fois")
        self.assertNotIn("reimport", R.load_state(str(self.home)))

    def test_pass_without_pending_reimport_reads_no_header(self) -> None:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lancer.")
        b.end_turn("turn-1")
        with mock.patch.object(R, "_root_of", side_effect=AssertionError("en-tete lu sans relecture en attente")):
            self.assertEqual(R.import_rollouts(self.store, self.cfg, [self.write(b)])["errors"], [])

    # * Rollout marque compresse par Codex (fil inactif) pendant que la relecture attend, sans decompresseur ici
    #   (Python 3.11 a 3.13 sans le paquet zstandard, ou collecteur lance par un autre interpreteur) : il serait saute a
    #   chaque passage, apres que les anciens segments de toute la session ont ete mis de cote.
    def compress_child(self, path: str) -> None:
        from tests.test_collect_codex_zst import _compress
        child = Path(path)
        Path(str(child) + ".zst").write_bytes(_compress(child.read_bytes()))
        child.unlink()

    def no_zstd(self) -> Any:
        from contextlib import ExitStack
        from agentwatch.collector import rollout_io as RIO
        stack = ExitStack()
        for mod in (R, RIO):
            stack.enter_context(mock.patch.object(mod, "zstd_support", return_value=(False, "aucun decompresseur (test)")))
        return stack

    def child_events(self) -> dict[str, Any]:
        return {i: e for i, e in self.snapshot().items() if CHILD in json.dumps(e)}

    def test_marked_file_compressed_without_zstd_cancels_the_reimport(self) -> None:
        paths = self.old_store()
        before, files, child = self.snapshot(), R.load_state(str(self.home))["files"], self.child_events()
        self.assertTrue(child)
        self.mark()                                     # * `reimport` interrompu apres la marque
        self.compress_child(paths[1])
        with self.no_zstd():
            code, out, err = self.main("reimport")
            code2, out2, _ = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertIn("illisible pendant la relecture : relecture annulee", out)
        self.assertEqual(self.child_events(), child, "evenements du sous-agent compresse gardes")
        self.assertEqual(self.snapshot(), before)
        state = R.load_state(str(self.home))
        self.assertEqual(state["files"], files, "etat d'avant la marque")
        self.assertNotIn("reimport", state)
        self.assertEqual(state["reimport_kept"], [ROOT])
        self.assertEqual(code2, 0)
        self.assertNotIn("pas terminee", out + out2)
        self.assertEqual(out2.splitlines()[-1], "aucune session a relire")
        self.assertEqual([p for p in self.retired() if not p.name.endswith(RI.UNDONE_SUFFIX)], [])

    def test_marked_file_compressed_without_zstd_is_caught_at_the_set_aside(self) -> None:
        paths = self.old_store()
        before = self.snapshot()
        self.mark()
        self.compress_child(paths[1])
        with self.no_zstd():
            R.import_rollouts(self.store, self.cfg, paths[:1], max_bytes=0)     # * le fil principal, lisible
        self.assertEqual(self.snapshot(), before, "rien deplace, rien relu")
        state = R.load_state(str(self.home))
        self.assertNotIn("reimport", state)
        self.assertEqual(state["reimport_kept"], [ROOT])
        self.assertEqual(self.retired(), [])

    def test_marked_file_compressed_without_zstd_after_the_set_aside_is_undone_by_the_collector(self) -> None:
        paths = self.old_store()
        before = self.snapshot()
        self.mark()
        R.import_rollouts(self.store, self.cfg, paths[:1], max_bytes=0)     # * mise de cote faite, fil principal relu
        self.assertTrue(R.load_state(str(self.home))["reimport"][ROOT]["moved"])
        self.compress_child(paths[1])
        _forget_caches()
        with self.no_zstd():
            R.import_changed_rollouts(self.store, self.cfg)
            self.assertEqual(self.snapshot(), before, "anciens segments remis, relecture partielle mise de cote")
            state = R.load_state(str(self.home))
            self.assertNotIn("reimport", state, "travail termine, jamais en attente pour toujours")
            self.assertIsNone(RI.notice(RI.stored_counts(self.home)))
            R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(self.snapshot(), before)


CPAGE = "01a0bbbb-0000-7000-8000-0000000000b1"


def _subagent_page(child: RolloutBuilder) -> RolloutBuilder:
    """Page du fil du sous-agent CHILD (session ROOT)."""
    b = RolloutBuilder(CHILD, parent=ROOT)
    b.t = child.t + timedelta(hours=1)
    b.ordinal = child.ordinal
    b.responses = 100
    src = json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": ROOT, "depth": 1, "agent_path": "/root/t",
                                                     "agent_nickname": "Volta", "agent_role": "worker"}}})
    b.add("session_meta", {"session_id": ROOT, "id": CHILD, "timestamp": b._ts(0), "cwd": "C:\\proj",
                           "originator": "codex_vscode", "cli_version": "0.160.0", "source": src,
                           "thread_source": "subagent", "history_mode": "paginated",
                           "history_base": {"thread_id": CHILD, "end_ordinal_exclusive": child.ordinal + 1,
                                            "end_byte_offset": 1234}})
    return b


class SubagentPhantomPageTests(_CodexOld):
    """Page d'un sous-agent lue par une version anterieure comme une session a part, disparue pendant `reimport` : la
    relecture de son fil est annulee, sa session fantome n'est jamais retiree sans relecture de la page."""

    def build(self) -> list[str]:
        base = RolloutBuilder(ROOT).meta().turn("turn-1", "Debut.")
        base.exec_("call_1", [base.cmd("exec-a", "dir", "liste")])
        base.end_turn("turn-1")
        child = RolloutBuilder(CHILD, parent=ROOT).meta().turn("turn-c", "Sous-tache.")
        child.exec_("call_c", [child.cmd("exec-c", "dir", "liste")])
        child.end_turn("turn-c")
        page = _subagent_page(child)
        page.turn("turn-p", "Suite.")
        page.exec_("call_pg", [page.cmd("exec-pg", "dir", "liste")])
        page.end_turn("turn-p")
        paths = [self.write(base), self.write(child, hour=11), self.write(page, CPAGE, hour=12)]
        with mock.patch.object(R, "rollout_ids", _old_ids(R.rollout_ids)):
            self.assertEqual(R.import_rollouts(self.store, self.cfg, paths)["errors"], [])
        self.strip_readers()
        self.assertIn(session_key(CPAGE), self.keys(), "page lue comme une session a part")
        return paths

    def all_calls(self) -> set[str]:
        return {e["call_id"] for k in self.keys() for e in self.store.read_session_events("codex", k)[0]
                if e.get("call_id")}

    def check(self, change: Any, *patches: Any) -> None:
        paths = self.build()
        calls = self.all_calls()
        real = RI.run_codex

        def run(store: Any, cfg: Any, plan: Any, sink: Any = None) -> Any:
            change(paths[2])                     # * apres la marque, avant la mise de cote
            return real(store, cfg, plan, sink)

        with mock.patch.object(RI, "run_codex", run):
            for p in patches:
                p.start()
            try:
                code, out, err = self.main("reimport")
            finally:
                for p in patches:
                    p.stop()
        self.assertEqual(code, 0, out + err)
        self.assertIn("codex : 0 session(s) relue(s)", out)
        _forget_caches()
        self.assertEqual(self.all_calls(), calls, "appels de la page gardes dans le store actif")
        self.assertIn(session_key(CPAGE), self.keys())
        for _ in range(2):
            R.import_changed_rollouts(self.store, self.cfg)
        self.main("reimport")
        _forget_caches()
        self.assertEqual(self.all_calls(), calls, "rien perdu ensuite")

    def test_phantom_page_of_a_subagent_counts_under_its_session(self) -> None:
        paths = self.build()
        self.assertEqual(RI.codex_readers(R.load_state(str(self.home)))["stale"], {ROOT})
        os.unlink(paths[2])
        state = R.load_state(str(self.home))
        self.assertEqual(R._root_of(paths[2], state), ROOT, "page illisible : session de son fil")

    def test_vanished_page_keeps_its_phantom_session(self) -> None:
        self.check(os.unlink)

    def test_page_compressed_without_decompressor_keeps_its_phantom_session(self) -> None:
        from tests.test_collect_codex_zst import _compress

        def compress(path: str) -> None:       # * Codex compresse le fil inactif ; aucun decompresseur ici
            with open(path, "rb") as fh:
                data = _compress(fh.read())
            with open(path + ".zst", "wb") as fh:
                fh.write(data)
            os.unlink(path)

        self.check(compress, mock.patch.object(R, "zstd_support", return_value=(False, "aucun decompresseur")))


class _Requests:
    def snapshot(self, sid: str) -> dict[str, Any]:
        evs = EventStore(self.home, self.cfg).read_session_events("claude-code", sid)[0]
        out = {e["event_id"]: e for e in evs}
        self.assertEqual(len(out), len(evs), "aucun evenement en double")
        return out

    def agent_calls(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for c in self.view(SID).calls:
            out[c.agent_id or "main"] = out.get(c.agent_id or "main", 0) + 1
        return out

    def old_resume(self) -> dict[str, dict[str, Any]]:
        """Groupe de reprises lu a l'envers par une version anterieure, hook de l'origine ; rend ses evenements."""
        self.resume()
        with mock.patch.object(T, "_copy_direction", _reversed(T._copy_direction)):
            self.run_import()
        self.strip_readers()
        store = EventStore(self.home, self.cfg)
        ev = empty_event()
        ev.update(client="claude-code", session_id=SID, event_id="hook-1", phase="start", call_id="hook-call",
                  tool_name="Bash", received_time_ns=time.time_ns() - 10**12)
        store.write_event(ev)
        store.compact_session("claude-code", session_key(SID))
        return {sid: self.snapshot(sid) for sid in (SID, SID2)}


class ClaudeSafetyTests(_Requests, _ClaudeHome):
    def subagent_session(self) -> None:
        tx = Tx()
        tx.prompt("explore")
        tx.tool("rA", "toolu_AG1", "Agent", {"prompt": "mission un", "subagent_type": "Explore"}, _usage(1, 100, 0, 30))
        tx.result("toolu_AG1", [{"type": "text", "text": "rapport"}], tur={"status": "completed", "agentId": "a1"})
        tx.text("rC", "ok", _usage(1, 50, 200, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        sub = Tx(agent="a1")
        sub.prompt("mission un")
        sub.tool("s1", "toolu_a1_R", "Read", {"file_path": "b.py"}, _usage(2, 300, 0, 8))
        sub.result("toolu_a1_R", "B" * 50)
        sub.tool("s2", "toolu_a1_G", "Grep", {"pattern": "x"}, _usage(2, 300, 0, 8))
        sub.result("toolu_a1_G", "y")
        sub.text("s3", "fini", _usage(0, 60, 300, 12), stop="end_turn")
        self.put(f"{SID}/subagents/agent-a1.jsonl", sub.text_bytes())

    def mark(self) -> None:
        plan = RI.plan_claude(self.home, self.cfg)
        self.assertEqual([u["sessions"] for u in plan["units"]], [[SID, SID2]])
        RI.mark_claude(self.home, plan)
        _forget_caches()

    def test_file_forgotten_by_an_older_version_keeps_the_session(self) -> None:
        self.subagent_session()
        self.run_import()
        self.strip_readers()
        os.unlink(self.slug / SID / "subagents" / "agent-a1.jsonl")
        with mock.patch.object(RI, "_segment_sources", side_effect=AssertionError("segments lus hors du plan"),
                               create=True):
            self.run_import()
            self.main("sessions", "--all")
        index = T.load_index(str(self.home))
        for name in ("forgotten", "forgotten_head", "stale_lost"):
            index["sessions"][SID].pop(name, None)       # * version anterieure : aucune trace du fichier oublie
        T.save_index(str(self.home), index)
        _forget_caches()
        before = self.agent_calls()
        self.assertEqual(before, {"main": 1, "a1": 2})
        code, out, _ = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0)
        self.assertIn("garde(e)s telle(s) quelle(s)", out)
        self.assertIn("agent-a1.jsonl", out)
        self.assertEqual(self.agent_calls(), before, "evenements du fichier oublie gardes")
        self.assertFalse(Path(RI.retired_root(self.home, "claude-code")).exists())
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))

    def test_file_forgotten_under_the_current_reader_is_never_reread_in_part(self) -> None:
        self.subagent_session()
        self.run_import()
        os.unlink(self.slug / SID / "subagents" / "agent-a1.jsonl")
        self.run_import()
        before = self.agent_calls()
        with mock.patch.object(T, "READER_VERSION", T.READER_VERSION + 1):     # * correction suivante du lecteur
            _forget_caches()
            readers = RI.claude_readers(T.load_index(str(self.home)))
            self.assertEqual((readers["stale"], readers["kept"]), (set(), {SID}), "gardee, pas annoncee")
            code, out, _ = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0)
        self.assertIn("(transcript disparu)", out)
        self.assertEqual(self.agent_calls(), before)
        self.assertFalse(Path(RI.retired_root(self.home, "claude-code")).exists())

    def test_origin_deleted_after_the_mark_leaves_the_group_untouched(self) -> None:
        before = self.old_resume()
        self.mark()
        os.unlink(self.slug / f"{SID}.jsonl")     # * Claude Code efface l'origine (cleanupPeriodDays)
        code, out, err = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0, out + err)
        self.assertIn("relecture annulee", out)
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "rien compte deux fois, rien perdu")
        index = T.load_index(str(self.home))
        self.assertFalse(any(isinstance(s.get("reimport"), dict) for s in index["sessions"].values()))
        self.assertTrue(index["sessions"][SID2]["reimport_kept"])
        self.assertNotIn("reimport", self.main("sessions", "--all")[2])
        self.assertEqual(self.main("reimport", "--client", "claude-code")[1].splitlines()[-1], "aucune session a relire")

    def test_every_transcript_deleted_after_the_mark_ends_the_reimport(self) -> None:
        before = self.old_resume()
        self.mark()
        for sid in (SID, SID2):
            os.unlink(self.slug / f"{sid}.jsonl")
        T.import_changed(str(self.home), self.cfg)          # * le collecteur termine (ici : annule) la relecture
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before)
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))

    def test_transcript_deleted_during_the_reread_puts_the_group_back(self) -> None:
        before = self.old_resume()
        files = T.load_index(str(self.home))["files"]
        self.mark()
        T.import_changed(str(self.home), self.cfg, only={SID2})     # * groupe mis de cote, la copie relue, puis arret
        _forget_caches()
        self.assertEqual(self.counted(self.home, self.cfg, SID2)[0], ["r3"])
        os.unlink(self.slug / f"{SID}.jsonl")
        T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "groupe remis comme avant")
        index = T.load_index(str(self.home))
        self.assertEqual({k: e for k, e in index["files"].items()}, {k: e for k, e in files.items() if SID2 in k})
        self.assertEqual(index["sessions"][SID]["forgotten"], 1)
        relu = [p for p in Path(RI.retired_root(self.home, "claude-code")).iterdir() if p.name.endswith(RI.UNDONE_SUFFIX)]
        self.assertEqual(len(relu), 1, "relecture partielle mise de cote, jamais supprimee")
        self.assertEqual(T.import_changed(str(self.home), self.cfg)["files_read"], 0, "etats de lecture remis")
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before)

    def test_transcript_deleted_after_the_listing_is_caught_at_the_set_aside(self) -> None:
        before = self.old_resume()
        self.mark()
        real = T._forget_missing

        def listed_then_deleted(*a: Any, **k: Any) -> int:
            n = real(*a, **k)
            os.unlink(self.slug / f"{SID}.jsonl")    # * efface juste apres la liste des transcripts
            return n

        with mock.patch.object(T, "_forget_missing", listed_then_deleted):
            T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "rien deplace, rien relu")
        index = T.load_index(str(self.home))
        self.assertFalse(any(isinstance(s.get("reimport"), dict) for s in index["sessions"].values()))
        self.assertFalse(Path(RI.retired_root(self.home, "claude-code")).exists())
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))

    def test_interrupted_group_set_aside_resumes_in_the_same_folders(self) -> None:
        self.old_resume()
        self.mark()
        real, done = RI.set_aside, []

        def cut(*a: Any, **k: Any) -> Any:
            if done:
                raise KeyboardInterrupt          # * coupure entre les deux sessions du groupe
            done.append(1)
            return real(*a, **k)

        with mock.patch.object(RI, "set_aside", cut), self.assertRaises(KeyboardInterrupt):
            T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        code, out, err = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0, out + err)
        self.assertEqual((self.counted(self.home, self.cfg, SID)[0], self.counted(self.home, self.cfg, SID2)[0]),
                         (["r1", "r2"], ["r3"]))
        self.assertIn("hook-1", self.snapshot(SID))
        self.snapshot(SID2)
        self.assertEqual(len(os.listdir(RI.retired_root(self.home, "claude-code"))), 2, "un dossier par session")

    def test_interrupted_undo_resumes(self) -> None:
        before = self.old_resume()
        self.mark()
        T.import_changed(str(self.home), self.cfg, only={SID2})
        os.unlink(self.slug / f"{SID}.jsonl")
        _forget_caches()
        with mock.patch.object(RI, "move_back", side_effect=KeyboardInterrupt, create=True), self.assertRaises(KeyboardInterrupt):
            T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before)
        self.assertIsNone(RI.notice(RI.stored_counts(self.home)))

    def test_undo_cut_after_its_first_step_ends_even_if_the_transcript_comes_back(self) -> None:
        before = self.old_resume()
        self.mark()
        T.import_changed(str(self.home), self.cfg, only={SID2})
        origin = self.slug / f"{SID}.jsonl"
        saved = origin.read_bytes()
        os.unlink(origin)
        _forget_caches()
        with mock.patch.object(RI, "move_back", side_effect=KeyboardInterrupt, create=True), self.assertRaises(KeyboardInterrupt):
            T.import_changed(str(self.home), self.cfg)
        origin.write_bytes(saved)                      # * le transcript revient avant la reprise
        _forget_caches()
        T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "annulation terminee, rien perdu")
        index = T.load_index(str(self.home))
        self.assertFalse(any(isinstance(s.get("reimport"), dict) for s in index["sessions"].values()))

    def test_refused_undo_step_reads_nothing_of_the_group(self) -> None:
        before = self.old_resume()
        self.mark()
        T.import_changed(str(self.home), self.cfg, only={SID2})
        os.unlink(self.slug / f"{SID}.jsonl")
        _forget_caches()
        with mock.patch.object(RI, "move_back", return_value="PermissionError: refus", create=True):
            out = T.import_changed(str(self.home), self.cfg)      # * 1re etape faite, la 2e refusee
        self.assertTrue(any("non remis" in e for e in out["errors"]), out["errors"])
        with open(self.slug / f"{SID2}.jsonl", "ab") as fh:
            fh.write(b"\n")                                     # * la copie change entre-temps
        _forget_caches()
        with mock.patch.object(RI, "move_back", return_value="PermissionError: refus", create=True):
            out = T.import_changed(str(self.home), self.cfg)
        self.assertEqual(out["files_read"], 0, "rien relu tant que l'annulation n'est pas finie")
        _forget_caches()
        T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "rien compte deux fois")

    # * `reimport` relance apres une interruption : le plan est fait, puis la phase Codex dure (plusieurs minutes), puis
    #   la marque Claude. Un transcript efface dans cet intervalle (nettoyage de Claude Code) ne doit jamais faire relire
    #   le groupe sans lui : ses evenements ne seraient plus que dans les segments mis de cote.
    def test_transcript_deleted_between_the_plan_and_the_mark_of_a_pending_group_keeps_it(self) -> None:
        before = self.old_resume()
        self.mark()                                   # * `reimport` precedent interrompu apres la marque
        plan = RI.plan_claude(self.home, self.cfg)    # * `reimport` relance : groupe en cours, rien d'absent
        self.assertEqual([(u["sessions"], u["pending"]) for u in plan["units"]], [([SID, SID2], True)])
        os.unlink(self.slug / f"{SID}.jsonl")         # * efface entre le plan et la marque
        _forget_caches()
        RI.mark_claude(self.home, plan)
        self.assertEqual(plan["units"], [], "groupe annule : rien a relire")
        self.assertEqual([k["sessions"] for k in plan["late_kept"]], [[SID, SID2]])
        _forget_caches()
        res = RI.run_claude(EventStore(self.home, self.cfg), self.cfg, plan)
        self.assertEqual((plan["errors"], res["errors"]), ([], []))
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "rien perdu, rien compte deux fois")
        index = T.load_index(str(self.home))
        self.assertFalse(any(isinstance(s.get("reimport"), dict) for s in index["sessions"].values()))
        self.assertFalse(Path(RI.retired_root(self.home, "claude-code")).exists(), "rien deplace")
        self.assertEqual(self.main("reimport", "--client", "claude-code")[1].splitlines()[-1], "aucune session a relire")

    def test_resumed_reimport_keeps_a_group_whose_transcript_vanishes_during_the_codex_phase(self) -> None:
        self.resume()
        self.run_import()                         # * sens juste ; seule la version du lecteur manque
        self.strip_readers()
        before = {sid: self.snapshot(sid) for sid in (SID, SID2)}
        self.mark()                               # * `reimport` interrompu juste apres la marque Claude
        real = RI.mark_codex

        def codex_phase(home: Any, plan: Any) -> int:
            n = real(home, plan)
            os.unlink(self.slug / f"{SID}.jsonl")  # * pendant la phase Codex : Claude Code efface le vieux transcript
            return n

        with mock.patch.object(RI, "mark_codex", codex_phase):
            code, out, err = self.main("reimport")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("relue(s)", out)
        self.assertIn(f"garde(e)s telle(s) quelle(s) (transcript disparu) : {SID}, {SID2}", out)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "evenements de l'origine effacee gardes")
        self.assertEqual(self.counted(self.home, self.cfg, SID2)[0], ["r3"])
        self.assertEqual(self.main("reimport")[1].splitlines()[-1], "aucune session a relire")

    def test_group_undone_at_the_set_aside_is_reported_as_kept_not_reread(self) -> None:
        before = self.old_resume()
        real = RI.mark_codex

        def codex_phase(home: Any, plan: Any) -> int:
            n = real(home, plan)
            os.unlink(self.slug / f"{SID}.jsonl")  # * apres le plan Claude : vu a la mise de cote, groupe remis
            return n

        with mock.patch.object(RI, "mark_codex", codex_phase):
            code, out, err = self.main("reimport")
        self.assertIn("claude-code : 0 session(s) relue(s)", out)
        self.assertIn(f"pendant la relecture) : {SID}, {SID2}", out)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, "droits POSIX, hors root")
    def test_transcript_unreadable_after_the_set_aside_undoes_the_group_at_the_next_reimport(self) -> None:
        before = self.old_resume()
        origin = self.slug / f"{SID}.jsonl"
        real = RI.run_claude

        def run(store: Any, cfg: Any, plan: Any, progress: Any = None) -> Any:
            os.chmod(origin, 0)                  # * apres la marque : la mise de cote ne voit qu'un fichier present
            return real(store, cfg, plan, progress)

        try:
            with mock.patch.object(RI, "run_claude", run):
                code, out, err = self.main("reimport")
            self.assertIn("claude-code : 0 session(s) relue(s)", out)
            self.assertIn("relecture pas terminee", out)
            _forget_caches()
            code, out, err = self.main("reimport")
            self.assertIn(f"(transcript illisible pendant la relecture : relecture annulee) : {SID}, {SID2}", out)
            self.assertNotIn("relue(s)", out)
            _forget_caches()
            self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "groupe remis tel qu'avant")
        finally:
            os.chmod(origin, 0o644)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, "droits POSIX, hors root")
    def test_subagents_folder_unreadable_after_the_mark_undoes_the_group(self) -> None:
        self.subagent_session()
        self.run_import()
        self.strip_readers()
        before = self.agent_calls()
        plan = RI.plan_claude(self.home, self.cfg)
        self.assertEqual([u["sessions"] for u in plan["units"]], [[SID]])
        RI.mark_claude(self.home, plan)
        _forget_caches()
        folder = self.slug / SID / "subagents"
        os.chmod(folder, 0)             # * transcript du sous-agent plus liste : jamais relu, groupe en attente
        try:
            code, out, err = self.main("reimport", "--client", "claude-code")
            self.assertIn("(transcript illisible pendant la relecture : relecture annulee)", out)
            self.assertNotIn("relue(s)", out)
            _forget_caches()
            self.assertEqual(self.agent_calls(), before, "anciens segments remis")
        finally:
            os.chmod(folder, 0o755)
        _forget_caches()
        code, out, err = self.main("reimport", "--client", "claude-code")
        self.assertIn("claude-code : 1 session(s) relue(s)", out)
        _forget_caches()
        self.assertEqual(self.agent_calls(), before)

    def test_resume_born_during_a_started_reimport_ends_with_its_group(self) -> None:
        parent = Tx(start=BASE)
        parent.prompt("A", "p1")
        parent.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("B", "p2")
        parent.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        now = time.time_ns()
        self.put_lines(SID, _lines(parent, SID), now - 5 * 10**9)
        self.run_import()
        self.strip_readers()
        plan = RI.plan_claude(self.home, self.cfg)
        self.assertEqual([u["sessions"] for u in plan["units"]], [[SID]])
        RI.mark_claude(self.home, plan)  # * `reimport` interrompu apres la marque de SID seule
        own = _own(BASE + timedelta(hours=1), 1000, "C", "r3", 5)
        self.put_lines(SID2, _lines(parent, SID2) + _lines(own, SID2), now)     # * reprise nee depuis
        _forget_caches()
        code, out, err = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0, out + err)
        self.assertIn("claude-code : 2 session(s) relue(s)", out)
        self.assertNotIn("pas terminee", out)
        self.assertEqual(out.splitlines()[-1], "plus aucune session a relire")
        _forget_caches()
        sessions = T.load_index(str(self.home))["sessions"]
        self.assertFalse([s for s in (SID, SID2) if isinstance(sessions[s].get("reimport"), dict)], "travaux finis")
        self.assertEqual(self.counted(self.home, self.cfg, SID)[0], ["r1", "r2"])
        self.assertEqual(self.counted(self.home, self.cfg, SID2)[0], ["r3"])

    def test_group_undo_cut_right_after_its_first_move_is_finished_even_if_the_transcript_comes_back(self) -> None:
        before = self.old_resume()
        self.mark()
        T.import_changed(str(self.home), self.cfg, only={SID2})       # * groupe mis de cote, la reprise relue
        origin = self.slug / f"{SID}.jsonl"
        saved = origin.read_bytes()
        os.unlink(origin)
        _forget_caches()
        real = RI.move_new_aside

        def cut(*a: Any, **k: Any) -> Any:
            real(*a, **k)
            raise KeyboardInterrupt

        with mock.patch.object(RI, "move_new_aside", cut), self.assertRaises(KeyboardInterrupt):
            T.import_changed(str(self.home), self.cfg)
        origin.write_bytes(saved)
        _forget_caches()
        T.import_changed(str(self.home), self.cfg)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "annulation finie, groupe remis")
        code, out, err = self.main("reimport", "--client", "claude-code")
        self.assertEqual(code, 0, out + err)
        _forget_caches()
        self.assertEqual(self.counted(self.home, self.cfg, SID)[0], ["r1", "r2"])
        self.assertEqual(self.counted(self.home, self.cfg, SID2)[0], ["r3"])

    def test_transcript_forgotten_before_the_mark_of_another_group_keeps_its_group(self) -> None:
        self.put_lines(SID3, _lines(_own(BASE + timedelta(hours=3), 5000, "Z", "r9", 7), SID3))
        before = self.old_resume()
        plan = RI.plan_claude(self.home, self.cfg, SID3)     # * une autre session en cours de relecture
        RI.mark_claude(self.home, plan)
        _forget_caches()
        plan = RI.plan_claude(self.home, self.cfg)
        self.assertEqual([(u["sessions"], u["pending"]) for u in plan["units"]], [([SID, SID2], False), ([SID3], True)])
        os.unlink(self.slug / f"{SID}.jsonl")         # * efface entre le plan et la marque : oublie en reglant SID3
        _forget_caches()
        RI.mark_claude(self.home, plan)
        self.assertEqual([u["sessions"] for u in plan["units"]], [[SID3]])
        RI.run_claude(EventStore(self.home, self.cfg), self.cfg, plan)
        _forget_caches()
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before, "groupe garde tel quel")
        self.assertEqual(self.counted(self.home, self.cfg, SID3)[0], ["r9"])
        self.assertEqual([p.name[:len(SID3)] for p in Path(RI.retired_root(self.home, "claude-code")).iterdir()],
                         [SID3], "seule la session relue est mise de cote")

    def test_group_with_a_forgotten_file_is_never_marked(self) -> None:
        before = self.old_resume()
        index = T.load_index(str(self.home))
        index["sessions"].setdefault(SID, {})["forgotten"] = 1       # * fichier oublie apres le plan
        T.save_index(str(self.home), index)
        _forget_caches()
        self.assertEqual(T.mark_for_reimport(str(self.home), {SID, SID2}, set(), [[SID, SID2]]), 0)
        index = T.load_index(str(self.home))
        self.assertFalse(any(isinstance(s.get("reimport"), dict) for s in index["sessions"].values()))
        self.assertTrue(index["sessions"][SID2]["reimport_kept"])
        self.assertEqual(T.import_changed(str(self.home), self.cfg)["files_read"], 0)
        self.assertEqual({sid: self.snapshot(sid) for sid in (SID, SID2)}, before)

    def test_session_of_this_reader_stopped_before_the_index_is_saved_is_not_old(self) -> None:
        self.resume()
        with mock.patch.object(T, "_commit_index", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            T.import_changed(str(self.home), self.cfg)      # * premier rattrapage arrete avant l'index
        _forget_caches()
        self.run_import()
        _forget_caches()
        self.assertEqual(RI.claude_readers(T.load_index(str(self.home)))["stale"], set())
        self.assertNotIn("precedente", self.main("sessions", "--all")[2])


class PlanScanTests(_Requests, _ClaudeHome):
    """Plan de `reimport` : sources des evenements deja importes d'un groupe a relire (fichiers oublies par une version
    qui n'en gardait pas trace), lues une fois par segment puis gardees tant que le segment ne change pas."""

    def test_each_segment_is_read_once_until_it_changes(self) -> None:
        self.old_resume()
        seen: list[str] = []
        real = RI._scan_segment

        def counting(path: str) -> Any:
            seen.append(os.path.basename(path))
            return real(path)

        def listed(plan: dict[str, Any]) -> Any:
            return [(u["sessions"], u["pending"]) for u in plan["units"]], [(k["sessions"], k["files"]) for k in plan["kept"]]

        with mock.patch.object(RI, "_scan_segment", counting):
            first = listed(RI.plan_claude(self.home, self.cfg))
            n = len(seen)
            self.assertGreater(n, 0)
            self.assertEqual(listed(RI.plan_claude(self.home, self.cfg)), first)
            self.assertEqual(len(seen), n, "segments inchanges : lus une seule fois (`--dry-run` puis `reimport`)")
            seg = self.home / "segments" / "claude-code" / session_key(SID2)
            name = sorted(n for n in os.listdir(seg) if n.endswith("-transcript.jsonl"))[0]
            with open(seg / name, "ab") as fh:     # * segment change (evenement d'un sous-agent efface et oublie)
                fh.write(b'{"agent_id":"zz","evidence":{"source":{"file":"agent-zz.jsonl","line":1}}}\n')
            third = listed(RI.plan_claude(self.home, self.cfg))
        self.assertEqual(seen[n:], [name], "seul le segment change est relu")
        self.assertEqual(third, ([], [([SID, SID2], ["agent-zz.jsonl"])]))

    def test_scan_reads_every_form_of_line(self) -> None:
        def line(ev: dict[str, Any]) -> str:
            return json.dumps(ev, separators=(",", ":"))

        rows = [line({"agent_id": None, "evidence": {"source": {"file": "main.jsonl", "line": 1}}}),
                line({"agent_id": "a1", "evidence": {"source": {"line": 2, "file": "agent-a1.jsonl"}}}),   # * autre ordre
                line({"agent_id": "a2", "phase": "subagent_start", "evidence": {}}),          # * sans source : son agent
                line({"agent_id": None, "phase": "usage", "evidence": {}}),
                json.dumps({"agent_id": "a3", "evidence": {"source": {"file": "agent-é.jsonl"}}}),  # * nom echappe
                line({"agent_id": "a4", "usage": {"agent_id": "a5", "source": "claude"}}),     # * agent de l'evenement
                "pas du json", "",
                line({"agent_id": "a6", "evidence": {"source": {"file": "dernier.jsonl"}}})]    # * sans fin de ligne
        path = Path(self.tmp.name) / "segment-1-1-transcript.jsonl"
        path.write_text("\n".join(rows), encoding="utf-8")
        want = ({"main.jsonl", "agent-a1.jsonl", "agent-é.jsonl", "dernier.jsonl"}, {"a2", "a4"})
        self.assertEqual(RI._scan_segment(str(path)), want)
        with mock.patch.object(RI, "_SCAN_BLOCK", 7):      # * lignes a cheval sur deux blocs
            self.assertEqual(RI._scan_segment(str(path)), want)


# ---------------------------------------------------------------------------------------------- doctor
class DoctorDiagnosticsTests(_CodexHome):
    def test_retired_phantom_is_not_a_collection_loss(self) -> None:
        self.store.write_diagnostic("rollout_page_session_retired", {"client": "codex", "session": PAGE})
        out = self.main("doctor", "--no-codex-trust")[1]
        self.assertIn("- Incidents de collecte : aucun", out)
        self.assertIn("- Sessions fantomes retirees (pages de fil Codex relues sous leur fil", out)
        self.assertIn(") : 1", out)
        self.store.write_diagnostic("rollout_bad_line", {"client": "codex"})
        out = self.main("doctor", "--no-codex-trust")[1]
        self.assertIn("- Incidents de collecte (pertes comptees, 1 plus recents) : {'rollout_bad_line': 1}", out)


# ---------------------------------------------------------------------------------------------- console
class ConsoleReimportTests(ConsoleFixture):
    def test_reimported_session_is_read_again_from_scratch(self) -> None:
        self.put(call_id="spool-call", received_time_ns=self.ns + 5)
        folder = self.home / "segments" / "codex" / session_key("session")
        folder.mkdir(parents=True, exist_ok=True)
        old = [self.event(event_id="x1", call_id="old"), self.event(event_id="x2", call_id="gone")]
        (folder / "segment-00000000000000000001-1-rollout.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in old), encoding="utf-8")
        while self.reader.step()["read"]:
            pass
        # * relecture : anciens segments deplaces, nouveau segment au meme identifiant, marqueur
        (folder / "segment-00000000000000000001-1-rollout.jsonl").unlink()
        (folder / "segment-00000000000000000002-1-rollout.jsonl").write_text(
            json.dumps(self.event(event_id="x1", call_id="new")) + "\n", encoding="utf-8")
        (folder / "_reimport.json").write_text('{"time_ns": 1}', encoding="utf-8")
        self.reader.full_rescan_s = 0
        for _ in range(5):
            self.reader.step()
        with self.db.connect() as conn:
            rows = dict(conn.execute("SELECT event_id, call_id FROM events").fetchall())
        self.assertEqual(rows.get("x1"), "new")
        self.assertNotIn("x2", rows)
        self.assertEqual(sum(1 for v in rows.values() if v == "spool-call"), 1, "spool de la session relu")
        # * marqueur inchange : la session n'est plus reprise
        with self.db.connect() as conn:
            before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.reader.step()
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], before)


if __name__ == "__main__":
    unittest.main()
