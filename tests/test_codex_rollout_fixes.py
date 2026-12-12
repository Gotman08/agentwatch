"""Rollouts Codex : pages d'un long fil, echecs d'exec entiers, ancien format de sortie, reglages appliques apres coup.

# * Cas SYNTHETIQUES minimaux, ecrits d'apres le format constate le 2026-12-11 sur 251 rollouts reels (aucune capture
#   reelle) : fichier `rollout-<date>-<fil>_<page>.jsonl` de `history_mode: paginated` ; sortie d'exec "Script failed",
#   "code-mode host is disabled", "aborted by user" ; sortie `{output, metadata: {exit_code, duration_seconds}}` des
#   rollouts de 2025 ; ligne `thread_settings_applied` ecrite des jours apres la derniere activite.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch.collector import rollouts as R
from agentwatch.collector import session_index as SI
from agentwatch.collector.store import EventStore, session_key
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.session import list_sessions, load_session
from agentwatch.core.timeslice import slice_view
from agentwatch.reports.stats import session_tokens
from agentwatch.reports.timing import session_timing
from tests.test_rollouts import RolloutBuilder

ROOT = "01a0bbbb-0000-7000-8000-000000000001"
PAGE = "01a0bbbb-0000-7000-8000-0000000000a1"
PAGE2 = "01a0bbbb-0000-7000-8000-0000000000a2"
OTHER = "01a0bbbb-0000-7000-8000-000000000002"


def page_builder(base: RolloutBuilder, base_id: str, hours: float = 1.0, responses: int = 100) -> RolloutBuilder:
    """Page du fil ROOT : session_meta du FIL (`id` = fil), ordinaux repris a `end_ordinal_exclusive` de la base."""
    b = RolloutBuilder(ROOT)
    b.t = base.t + timedelta(hours=hours)
    b.ordinal = base.ordinal          # * prochain ordinal : celui qui suit la derniere ligne de la base
    b.responses = responses           # * identifiants de reponse distincts de ceux de la base
    b.add("session_meta", {"session_id": ROOT, "id": ROOT, "timestamp": b._ts(0), "cwd": "C:\\proj",
                           "originator": "codex_vscode", "cli_version": "0.160.0", "source": "vscode",
                           "thread_source": "user", "history_mode": "paginated",
                           "history_base": {"thread_id": base_id, "end_ordinal_exclusive": base.ordinal + 1,
                                            "end_byte_offset": 1234}})
    return b


class _Home(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.sessions = root / "sessions"
        self.day = self.sessions / "2026" / "09" / "19"
        self.day.mkdir(parents=True)
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(self.sessions)},
                                                           "rollouts": {"background_priority": False}}), encoding="utf-8")
        self.cfg = load_config(self.home)
        self.store = EventStore(self.home, self.cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, b: RolloutBuilder, page: str | None = None, hour: int = 10) -> Path:
        name = f"rollout-2026-09-19T{hour:02d}-00-00-{b.thread_id}" + (f"_{page}" if page else "") + ".jsonl"
        p = self.day / name
        p.write_text(b.text(), encoding="utf-8", newline="\n")
        return p

    def _keys(self) -> list[str]:
        return sorted(k for _c, k, _ in self.store.iter_sessions())

    def _view(self, sid: str = ROOT) -> Any:
        return load_session(self.store, "codex", session_key(sid), self.cfg)

    def _events(self, sid: str = ROOT) -> list[dict[str, Any]]:
        return self.store.read_session_events("codex", session_key(sid))[0]

    def _raw_store(self) -> str:
        out = []
        for d, _dirs, names in os.walk(self.home):
            for n in names:
                if n.endswith((".jsonl", ".json")):
                    out.append(Path(d, n).read_text(encoding="utf-8", errors="replace"))
        return "\n".join(out)


def base_thread() -> RolloutBuilder:
    b = RolloutBuilder(ROOT).meta().turn("turn-1", "Verifier le build.")
    b.exec_("call_1", [b.cmd("exec-a", "Get-Content a.cpp", "contenu")])
    b.fn("call_2", "collaboration", "send_message", {"target": "/root/x", "message": "bonjour"}, "")
    b.end_turn("turn-1")
    return b


# ---------------------------------------------------------------------------------------------- pages d'un fil
class PaginatedThreadTests(_Home):
    def _import_base_and_page(self) -> tuple[RolloutBuilder, RolloutBuilder, Path, Path]:
        base = base_thread()
        page = page_builder(base, ROOT)
        page.turn("turn-2", "Continuer.")
        page.exec_("call_p1", [page.cmd("exec-p1", "dir", "liste")])
        page.add("compacted", {"message": "resume", "window_number": 1, "replacement_history": []})
        page.fn("call_p2", "collaboration", "send_message", {"target": "/root/x", "message": "suite"}, "")
        page.end_turn("turn-2")
        pb, pp = self._write(base), self._write(page, PAGE, hour=11)
        # * rattrapage : le plus recent d'abord (la page avant sa base) ; l'import lit quand meme la base en premier
        out = R.import_rollouts(self.store, self.cfg, [str(pp), str(pb)])
        self.assertEqual(out["errors"], [])
        return base, page, pb, pp

    def test_file_name_gives_thread_then_page(self) -> None:
        self.assertEqual(R.rollout_ids(f"x/rollout-2026-09-19T10-00-00-{ROOT}_{PAGE}.jsonl.zst"), (ROOT, PAGE))
        self.assertEqual(R.rollout_ids(f"x/rollout-2026-09-19T10-00-00-{ROOT}.jsonl"), (ROOT, None))
        self.assertEqual(R._thread_id_from_path(f"rollout-2026-09-19T10-00-00-{ROOT}_{PAGE}.jsonl"), ROOT)
        self.assertIsNone(R.rollout_ids("notes.jsonl")[0])

    def test_page_joins_its_thread_without_phantom_session(self) -> None:
        self._import_base_and_page()
        self.assertEqual(self._keys(), [session_key(ROOT)])          # * aucune session fantome au nom de la page
        v = self._view()
        calls = {c.call_id for c in v.calls}
        self.assertTrue({"exec-a", "call_2", "exec-p1", "call_p2"} <= calls, calls)
        self.assertEqual(v.counts["duplicate_events"], 0)
        # * la page continue le fil : ni second debut de session ni epoque de contexte de plus (seule la compaction)
        self.assertEqual(sum(1 for m in v.markers if m.phase == S.PHASE_SESSION_START), 1)
        page_marks = [m for m in v.markers if m.meta.get("kind") == "history_page"]
        self.assertEqual([m.meta.get("page_id") for m in page_marks], [PAGE])
        self.assertEqual(page_marks[0].meta.get("base_thread_id"), ROOT)
        self.assertEqual(v.epochs, 2)

    def test_tokens_of_all_pages_are_summed_and_ranks_continue(self) -> None:
        base, page, _pb, _pp = self._import_base_and_page()
        v = self._view()
        tot = session_tokens(v)
        self.assertEqual(tot["requests"], base.responses + page.responses - 100)    # * 4 + 4 releves
        self.assertEqual(len(tot["threads"]), 1)
        evs = self._events()
        # * un total par FICHIER (la page porte son identifiant) : deux totaux de meme forme ne se confondent pas
        totals = [e["usage"] for e in evs if (e.get("usage") or {}).get("scope") == "thread"]
        self.assertEqual(sorted(str(u.get("page_id")) for u in totals), sorted(["None", PAGE]))
        # * rangs des reponses : la page continue ceux de sa base (aucun rang en double dans le fil)
        idx = sorted(e["usage"]["index"] for e in evs if (e.get("usage") or {}).get("scope") == "response")
        self.assertEqual(idx, list(range(len(idx))))
        ids = [e["event_id"] for e in evs]
        self.assertEqual(len(ids), len(set(ids)))

    def test_lines_of_the_base_replayed_in_a_page_are_ignored(self) -> None:
        base = base_thread()
        page = page_builder(base, ROOT)
        start = page.ordinal
        # * ligne de la base recopiee dans la page (ordinal inferieur a son debut) : deja lue dans la base
        page.lines.append(json.dumps({"timestamp": page._ts(), "ordinal": 3, "type": "response_item", "payload": {
            "type": "function_call", "id": "fc_old", "name": "send_message", "namespace": "collaboration",
            "arguments": "{}", "call_id": "call_2"}}))
        page.ordinal = start
        page.turn("turn-2")
        page.end_turn("turn-2")
        R.import_rollouts(self.store, self.cfg, [str(self._write(base)), str(self._write(page, PAGE, hour=11))])
        v = self._view()
        self.assertEqual(sum(1 for c in v.calls if c.call_id == "call_2"), 1)
        self.assertGreater(v.counts["inherited_events"], 0)

    def test_page_of_a_page_continues_the_chain(self) -> None:
        base = base_thread()
        p1 = page_builder(base, ROOT)
        p1.turn("turn-2")
        p1.end_turn("turn-2")
        p2 = page_builder(p1, PAGE, responses=200)
        p2.turn("turn-3")
        p2.end_turn("turn-3")
        paths = [str(self._write(p2, PAGE2, hour=12)), str(self._write(p1, PAGE, hour=11)), str(self._write(base))]
        R.import_rollouts(self.store, self.cfg, paths)
        self.assertEqual(self._keys(), [session_key(ROOT)])
        idx = sorted(e["usage"]["index"] for e in self._events() if (e.get("usage") or {}).get("scope") == "response")
        self.assertEqual(idx, list(range(len(idx))))

    def test_page_waits_for_a_base_read_in_slices(self) -> None:
        base = base_thread()
        page = page_builder(base, ROOT)
        page.turn("turn-2")
        page.end_turn("turn-2")
        paths = [str(self._write(base)), str(self._write(page, PAGE, hour=11))]
        first = R.import_rollouts(self.store, self.cfg, paths, max_bytes=600)
        self.assertEqual((first["more"], first["deferred"]), (1, 1))      # * base lue en partie : la page attend
        for _ in range(50):
            out = R.import_rollouts(self.store, self.cfg, paths, max_bytes=600)
            if not out["more"] and not out["deferred"]:
                break
        idx = sorted(e["usage"]["index"] for e in self._events() if (e.get("usage") or {}).get("scope") == "response")
        self.assertEqual(idx, list(range(len(idx))))

    def test_moved_files_keep_their_own_state(self) -> None:
        files = {R.state_key(f"/a/rollout-2026-09-19T10-00-00-{ROOT}.jsonl"): {"offset": 1, "meta": {"thread_id": ROOT}},
                 R.state_key(f"/a/rollout-2026-09-19T11-00-00-{ROOT}_{PAGE}.jsonl"): {"offset": 2, "meta": {"thread_id": ROOT}}}
        found = [f"/b/rollout-2026-09-19T10-00-00-{ROOT}.jsonl", f"/b/rollout-2026-09-19T11-00-00-{ROOT}_{PAGE}.jsonl"]
        self.assertEqual(R.adopt_moved(files, found), 2)
        self.assertEqual(files[R.state_key(found[0])]["offset"], 1)
        self.assertEqual(files[R.state_key(found[1])]["offset"], 2)


class PhantomPageMigrationTests(_Home):
    """Store construit par une version anterieure : la page y est une session a part (fantome)."""

    def _old_import(self) -> tuple[Path, Path]:
        base = base_thread()
        page = page_builder(base, ROOT)
        page.turn("turn-2")
        page.exec_("call_p1", [page.cmd("exec-p1", "dir", "liste")])
        page.end_turn("turn-2")
        pb, pp = self._write(base), self._write(page, PAGE, hour=11)

        def old_ids(path: str) -> tuple[str | None, str | None]:
            # * ancienne lecture du nom : le DERNIER identifiant, pris pour le fil
            t, p = ORIG(path)
            return (p or t), None
        ORIG = R.rollout_ids
        with mock.patch.object(R, "rollout_ids", old_ids):
            R.import_rollouts(self.store, self.cfg, [str(pb), str(pp)])
        self.assertEqual(self._keys(), sorted([session_key(ROOT), session_key(PAGE)]))
        return pb, pp

    def test_next_import_rereads_the_page_and_retires_the_phantom(self) -> None:
        pb, pp = self._old_import()
        self.assertTrue(R.file_changed(R.load_state(str(self.home))["files"][R.state_key(str(pp))], str(pp)))
        out = R.import_rollouts(self.store, self.cfg, [str(pb), str(pp)])
        self.assertEqual(out["errors"], [])
        self.assertEqual(out.get("retired_sessions"), [PAGE])
        self.assertEqual(self._keys(), [session_key(ROOT)])
        self.assertIn("exec-p1", {c.call_id for c in self._view().calls})
        # * rien n'est supprime : le dossier de la session fantome est deplace, avec ses segments
        moved = self.home / "import" / R.RETIRED_DIRNAME / "codex" / session_key(PAGE)
        self.assertTrue(any(n.endswith("-rollout.jsonl") for n in os.listdir(moved)))
        diags = [n for n in os.listdir(self.home / "diagnostics") if n.endswith("rollout_page_session_retired.json")]
        self.assertEqual(len(diags), 1)
        self.assertNotIn("phantom_pages", R.load_state(str(self.home)))
        # * passage suivant : rien a relire, rien a retirer
        again = R.import_rollouts(self.store, self.cfg, [str(pb), str(pp)])
        self.assertEqual((again["files"], again.get("retired_sessions")), (0, None))

    def test_phantom_folder_with_other_events_is_left_in_place(self) -> None:
        pb, pp = self._old_import()
        seg = self.home / "segments" / "codex" / session_key(PAGE)
        (seg / "segment-00000000000000000001-1.jsonl").write_text("{}\n", encoding="utf-8")
        out = R.import_rollouts(self.store, self.cfg, [str(pb), str(pp)])
        self.assertEqual(out["errors"], [])
        self.assertTrue(seg.is_dir())
        self.assertIn("exec-p1", {c.call_id for c in self._view().calls})
        self.assertFalse((self.home / "import" / R.RETIRED_DIRNAME).exists())


# ---------------------------------------------------------------------------------------------- echecs d'exec entiers
class ExecFailureTests(_Home):
    def _session(self) -> Any:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lancer.")
        b.exec_("call_off", [], output="code-mode host is disabled for this thread")
        b.exec_("call_fail", [], output="Script failed\nTypeError: x is undefined")
        b.exec_("call_abort", [], output="aborted by user after 12s")
        b.exec_("call_inner", [b.cmd("exec-x", "cmake --build build", "error: build failed", code=1)],
                output="Script failed\nError: command exited with code 1")
        b.exec_("call_ok", [], output="Script completed\nok")
        b.exec_("call_run", [], output="Script running with cell ID 3")
        b.end_turn("turn-1")
        out = R.import_rollouts(self.store, self.cfg, [str(self._write(b))])
        self.assertEqual(out["errors"], [])
        return self._view()

    def test_failed_exec_without_failing_action_is_a_call(self) -> None:
        v = self._session()
        calls = {c.call_id: c for c in v.calls}
        self.assertEqual((calls["call_off"].tool_name, calls["call_off"].status), ("exec", "error"))
        self.assertEqual(calls["call_fail"].status, "error")
        self.assertEqual(calls["call_abort"].status, "interrupted")
        self.assertGreater(calls["call_fail"].duration_ms or 0, 0)        # * de la ligne d'appel a la sortie
        # * echec porte par une action : l'action est l'appel, l'exec reste un conteneur (rien de compte deux fois)
        self.assertNotIn("call_inner", calls)
        self.assertEqual(calls["exec-x"].status, "error")
        # * exec qui aboutit, ou rendu avant sa fin : pas un appel
        self.assertNotIn("call_ok", calls)
        self.assertNotIn("call_run", calls)
        ends = {e["call_id"]: e for e in self._events() if e.get("phase") in (S.PHASE_END, S.PHASE_FAILURE)}
        ev = ends["call_off"]["evidence"]
        self.assertEqual((ev["status_basis"], ev["exec_outcome"], ev["exec_actions"]), ("exec_output", "code_mode_disabled", 0))
        # * Preuves portees jusqu'a l'appel (rapport, export JSON) : la cause se lit sans analyser le texte d'erreur.
        got = {cid: tuple(calls[cid].evidence.get(k) for k in ("status_basis", "exec_outcome", "exec_actions"))
               for cid in ("call_off", "call_fail", "call_abort")}
        self.assertEqual(got, {"call_off": ("exec_output", "code_mode_disabled", 0),
                               "call_fail": ("exec_output", "script_failed", 0),
                               "call_abort": ("exec_output", "aborted", 0)})
        self.assertEqual(calls["call_off"].evidence.get("exec_script_chars"), ev["exec_script_chars"])
        self.assertIsInstance(ev["exec_script_chars"], int)
        # * l'exec en echec recoit sa part de tokens, comme un appel de haut niveau
        u = calls["call_off"].usage or {}
        self.assertEqual(u.get("source"), "codex:rollout")
        self.assertNotIn("SECRET JS CODE", self._raw_store())

    def test_exec_failure_heads(self) -> None:
        self.assertEqual(R.exec_failure("Script failed\nboom"), (S.STATUS_ERROR, "script_failed"))
        self.assertEqual(R.exec_failure("  aborted by user after 3s"), (S.STATUS_INTERRUPTED, "aborted"))
        self.assertIsNone(R.exec_failure("Script completed\nScript failed"))
        self.assertIsNone(R.exec_failure("Script running with cell ID 7"))


# ---------------------------------------------------------------------------------------------- ancien format (2025)
class OldFormatOutputTests(_Home):
    def test_metadata_exit_code_and_duration_and_custom_apply_patch(self) -> None:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Corriger.")
        b.fn("call_sh1", None, "shell", {"command": ["bash", "-lc", "make"]},
             json.dumps({"output": "make: *** [all] Error 2", "metadata": {"exit_code": 2, "duration_seconds": 2.5}}))
        b.fn("call_sh0", None, "shell", {"command": ["bash", "-lc", "ls"]},
             json.dumps({"output": "a.cpp", "metadata": {"exit_code": 0, "duration_seconds": 0.25}}))
        patch = "*** Begin Patch\n*** Update File: src/a.cpp\n@@\n-SECRET OLD\n+SECRET NEW\n*** End Patch\n"
        for cid, output in (("call_ap1", json.dumps({"output": "Success. Updated the following files:\nM src/a.cpp\n",
                                                     "metadata": {"exit_code": 0, "duration_seconds": 0.1}})),
                            ("call_ap2", "apply_patch verification failed: Failed to find expected lines in src/a.cpp")):
            b.add("response_item", {"type": "custom_tool_call", "id": "ctc_" + cid, "status": "completed", "call_id": cid,
                                    "name": "apply_patch", "input": patch})
            b.usage(900, 800, 20)
            b.add("response_item", {"type": "custom_tool_call_output", "id": "o_" + cid, "call_id": cid, "output": output})
        b.end_turn("turn-1")
        R.import_rollouts(self.store, self.cfg, [str(self._write(b))])
        calls = {c.call_id: c for c in self._view().calls}
        sh1, sh0 = calls["call_sh1"], calls["call_sh0"]
        self.assertEqual((sh1.status, sh1.exit_code, sh1.duration_ms), ("error", 2, 2500))
        self.assertEqual((sh0.status, sh0.exit_code, sh0.duration_ms), ("success", 0, 250))
        ap1, ap2 = calls["call_ap1"], calls["call_ap2"]
        self.assertEqual((ap1.tool_name, ap1.status, ap1.duration_ms), ("apply_patch", "success", 100))
        self.assertEqual((ap2.tool_name, ap2.status), ("apply_patch", "error"))
        # * apply_patch n'est pas un conteneur `exec` : aucun exec sans action compte
        total = next(e["usage"] for e in self._events() if (e.get("usage") or {}).get("scope") == "thread")
        self.assertEqual(total["execs_without_actions"], 0)
        self.assertNotIn("SECRET OLD", self._raw_store())


# ---------------------------------------------------------------------------------------------- reglages tardifs
class LateSettingsTests(_Home):
    LATE_H = 50

    def _import(self) -> None:
        a = base_thread()
        a.add("event_msg", {"type": "thread_settings_applied",
                            "thread_settings": {"model": "gpt-late", "reasoning_effort": "low"}}, ms=self.LATE_H * 3600 * 1000)
        b = RolloutBuilder(OTHER)
        b.t += timedelta(hours=1)          # * activite reelle plus recente que celle de ROOT, plus ancienne que ses reglages
        b.meta().turn("turn-b", "Autre.")
        b.end_turn("turn-b")
        R.import_rollouts(self.store, self.cfg, [str(self._write(a)), str(self._write(b, hour=11))])

    def test_late_settings_line_does_not_date_the_session(self) -> None:
        self._import()
        v = self._view()
        settings = [m for m in v.markers if m.meta.get("kind") == "settings"]
        self.assertEqual(len(settings), 1)                     # * la ligne reste visible, a son heure
        self.assertEqual(settings[0].meta.get("model"), "gpt-late")
        late = settings[0].ns
        self.assertLess(v.last_ns, late - 3600 * 10**9)
        self.assertTrue(v.last_time.startswith("2026-09-19T10:00"), v.last_time)
        # * le total du fil est date de la derniere activite, pas de la ligne de reglages
        total = next(m for m in v.markers if m.phase == S.PHASE_USAGE and m.meta["usage"].get("scope") == "thread")
        self.assertLessEqual(total.ns, v.last_ns)
        self.assertLess(session_timing(v)["last_ns"], late)
        # * index des segments : tri des sessions, `--latest`, fenetre `--days`
        summary = SI.session_summary(str(self.home), "codex", session_key(ROOT))
        self.assertLess(summary["last_ns"], late - 3600 * 10**9)
        self.assertEqual([r["session_id"] for r in list_sessions(self.store, self.cfg)], [OTHER, ROOT])
        sums = SI.store_summaries(str(self.home))
        self.assertTrue(SI.outside_window(sums, "codex", session_key(ROOT), late - 3 * 3600 * 10**9))
        # * tranche couvrant toute l'activite : le marqueur tardif reste dehors
        part = slice_view(v, v.first_ns, v.last_ns + 1)
        self.assertFalse(any(m.meta.get("kind") == "settings" for m in part.markers))
        self.assertEqual(part.last_ns, v.last_ns)

    def test_old_store_events_do_not_date_either(self) -> None:
        # * store d'une version anterieure : total du fil ecrit a l'heure de la ligne de reglages
        self.assertFalse(S.dates_activity(S.PHASE_ACTIVITY, {"kind": "settings"}))
        self.assertFalse(S.dates_activity(S.PHASE_USAGE, None, {"scope": "thread", "source": "codex:rollout"}))
        self.assertFalse(S.dates_activity(S.PHASE_USAGE, {"usage": {"scope": "thread", "source": "codex:rollout"}}))
        self.assertTrue(S.dates_activity(S.PHASE_USAGE, None, {"scope": "response", "source": "codex:rollout"}))
        self.assertTrue(S.dates_activity(S.PHASE_USAGE, None, {"scope": "session", "source": "claude:transcript"}))
        self.assertTrue(S.dates_activity(S.PHASE_ACTIVITY, {"kind": "reasoning"}))
        self.assertTrue(S.dates_activity(S.PHASE_END, None))
        summary = SI.empty()
        SI.add_event(summary, {"phase": S.PHASE_ACTIVITY, "session_meta": {"kind": "settings"},
                               "received_time_ns": 5 * 10**18, "source": "import", "evidence": {"import_source": "codex:rollout"}})
        self.assertEqual((summary["count"], summary["last_ns"]), (1, None))


if __name__ == "__main__":
    unittest.main()
