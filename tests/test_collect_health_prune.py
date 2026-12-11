"""Heure d'evenement (index des sessions), retention `prune`, etat de la collecte par client (contrat K1),
rotation du journal d'incidents.

# * Tout est date par l'heure des evenements : une copie du store (dates de fichiers neuves) ou un reimport ne doit
#   ni sauver une session de `prune` ni faire dire a la sante que la collecte fonctionne.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import CLIENT_CLAUDE_CODE, CLIENT_CODEX
from agentwatch.collector import health as H
from agentwatch.collector import rollouts as R
from agentwatch.collector import session_index as SI
from agentwatch.collector.store import EventStore, prune_lines, spool_name, spool_name_info
from agentwatch.config import load_config
from agentwatch.core import schema as S

NS = 1_000_000_000
HOUR = 3600 * NS
DAY = 24 * HOUR


def _event(client: str, session: str, ns: int, import_source: str | None = None, plain_import: bool = False) -> dict[str, Any]:
    ev = S.empty_event()
    ev.update({"client": client, "session_id": session, "phase": S.PHASE_START, "received_time_ns": ns,
               "received_time": S.now_iso(ns / 1e9)})
    if import_source or plain_import:
        ev["source"] = S.SOURCE_IMPORT
    if import_source:
        ev["evidence"]["import_source"] = import_source
    return ev


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home, self.projects, self.sessions = self.root / "home", self.root / "projects", self.root / "codex"
        self.home.mkdir()
        self.write_config({})
        self.now = time.time_ns()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_config(self, extra: dict[str, Any]) -> None:
        cfg = {"transcripts": {"claude_projects_dir": str(self.projects)},
               "health": {"codex_sessions_dir": str(self.sessions), "silence_minutes": 30},
               # * tests/__init__ coupe l'import automatique des rollouts : la sante le lit, aucune commande ne l'execute ici
               "rollouts": {"background_priority": False, "auto_import": True}}
        for k, v in extra.items():
            cfg[k] = {**cfg.get(k, {}), **v}
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.cfg = load_config(self.home)
        self.store = EventStore(self.home, self.cfg)

    def seg_dir(self, client: str, session: str) -> Path:
        return self.home / "segments" / client / session

    def transcript(self, project: str, ns: int, name: str = "s.jsonl") -> Path:
        d = self.projects / project
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_text("{}\n", encoding="utf-8")      # * seule la date compte, jamais le contenu
        os.utime(p, ns=(ns, ns))
        return p


class SpoolNameTests(unittest.TestCase):
    def test_origin_is_in_the_name_and_hooks_keep_the_old_format(self) -> None:
        ns = 1_789_000_000_123_456_789
        hook = spool_name(_event("codex", "s", ns), ns)
        self.assertEqual(hook.count("-"), 2, "le chemin chaud du hook garde le meme format de nom")
        self.assertEqual(spool_name_info(hook), (ns, "hooks"))
        cases = {"claude:transcript": "transcripts", "codex:rollout": "rollouts", None: "import"}
        for source, origin in cases.items():
            name = spool_name(_event("codex", "s", ns, source, plain_import=True), ns)
            self.assertEqual(spool_name_info(name), (ns, origin), name)

    def test_legacy_and_foreign_names(self) -> None:
        self.assertEqual(spool_name_info("01789553145654343900-38620-20f4ff.json"), (1789553145654343900, "hooks"))
        self.assertEqual(spool_name_info("notes.json")[0], None)
        self.assertEqual(spool_name_info("0178955314565434390x-1-a.json")[0], None)


class SessionIndexTests(_Base):
    def test_compaction_and_import_segments_are_indexed_by_event_time(self) -> None:
        for i in range(3):
            self.store.write_event(_event("codex", "c1", self.now - (10 - i) * HOUR))
        self.store.write_event(_event("codex", "c1", self.now, plain_import=True))   # * date de l'import seulement
        self.assertEqual(self.store.compact_session("codex", "c1"), 4)
        self.store.write_import_events("codex", "c1", [_event("codex", "c1", self.now - 5 * HOUR, "codex:rollout")], "-rollout")
        index = json.loads((self.seg_dir("codex", "c1") / SI.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(len(index["segments"]), 2)
        summary = SI.session_summary(str(self.home), "codex", "c1")
        self.assertEqual((summary["count"], summary["first_ns"], summary["last_ns"], summary["import_last_ns"]),
                         (5, self.now - 10 * HOUR, self.now - 5 * HOUR, self.now))
        self.assertEqual(summary["origins"], {"hooks": self.now - 8 * HOUR, "rollouts": self.now - 5 * HOUR})
        self.assertTrue(summary["complete"])

    def test_old_segments_are_read_once_then_served_from_the_index(self) -> None:
        d = self.seg_dir("codex", "old")
        d.mkdir(parents=True)
        lines = [json.dumps(_event("codex", "old", self.now - h * HOUR)) for h in (3, 1, 2)]
        (d / "segment-00000000000000000001-1.jsonl").write_text("\n".join(lines) + "\nnot json\n", encoding="utf-8")
        first = SI.session_summary(str(self.home), "codex", "old")
        self.assertEqual((first["count"], first["last_ns"]), (3, self.now - HOUR))
        self.assertTrue((d / SI.INDEX_NAME).is_file(), "index construit paresseusement, une fois")
        with mock.patch.object(SI, "_read_segment", side_effect=AssertionError("segment relu")):
            self.assertEqual(SI.session_summary(str(self.home), "codex", "old")["last_ns"], self.now - HOUR)

    def test_index_drops_missing_segments_and_rereads_changed_ones(self) -> None:
        a = self.store.write_import_events("codex", "s", [_event("codex", "s", self.now - 2 * HOUR)], "")["path"]
        time.sleep(0.002)
        b = self.store.write_import_events("codex", "s", [_event("codex", "s", self.now - HOUR)], "")["path"]
        os.unlink(b)
        self.assertEqual(SI.session_summary(str(self.home), "codex", "s")["last_ns"], self.now - 2 * HOUR)
        index = json.loads((self.seg_dir("codex", "s") / SI.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(list(index["segments"]), [os.path.basename(a)])
        Path(a).write_text(json.dumps(_event("codex", "s", self.now - 30 * 60 * NS)) + "\n", encoding="utf-8")
        self.assertEqual(SI.session_summary(str(self.home), "codex", "s")["last_ns"], self.now - 30 * 60 * NS)

    def test_corrupt_index_and_lost_update_are_rebuilt(self) -> None:
        self.store.write_import_events("codex", "s", [_event("codex", "s", self.now - HOUR)], "")
        (self.seg_dir("codex", "s") / SI.INDEX_NAME).write_text("{oops", encoding="utf-8")
        self.assertEqual(SI.session_summary(str(self.home), "codex", "s")["last_ns"], self.now - HOUR)
        with mock.patch.object(SI, "_save_index"):        # * deux ecrivains : la mise a jour de l'un est perdue
            self.store.write_import_events("codex", "s", [_event("codex", "s", self.now)], "")
        SI._KNOWN.clear()                                  # * lu par un autre processus : seul le disque compte
        self.assertEqual(SI.session_summary(str(self.home), "codex", "s")["last_ns"], self.now)

    def test_this_process_does_not_reopen_an_index_it_just_wrote(self) -> None:
        self.store.write_import_events("codex", "s", [_event("codex", "s", self.now - HOUR)], "")
        self.store.write_import_events("codex", "s", [_event("codex", "s", self.now)], "")
        with mock.patch.object(SI, "_load_index", side_effect=AssertionError("index relu")):
            self.assertEqual(SI.session_summary(str(self.home), "codex", "s")["count"], 2)
        other = self.seg_dir("codex", "s") / "segment-99999999999999999999-1.jsonl"   # * ecrit par un autre processus
        other.write_text(json.dumps(_event("codex", "s", self.now + HOUR)) + "\n", encoding="utf-8")
        self.assertEqual(SI.session_summary(str(self.home), "codex", "s")["last_ns"], self.now + HOUR)

    def test_merged_rollout_segments_replace_their_index_entries(self) -> None:
        for h in (4, 3, 2, 1):
            R.write_events(self.store, "m", [_event("codex", "m", self.now - h * HOUR, "codex:rollout")])
            time.sleep(0.002)
        self.assertEqual(R.merge_segments(self.store, "m", max_segments=2), 4)
        d = self.seg_dir("codex", "m")
        index = json.loads((d / SI.INDEX_NAME).read_text(encoding="utf-8"))
        self.assertEqual(list(index["segments"]), [p.name for p in d.glob("segment-*.jsonl")])
        entry = next(iter(index["segments"].values()))
        self.assertEqual((entry["count"], entry["last_ns"]), (4, self.now - HOUR))

    def test_reimport_does_not_change_event_times(self) -> None:
        ev = _event("codex", "r", self.now - 3 * DAY, "codex:rollout")
        R.write_events(self.store, "r", [ev])
        R.write_events(self.store, "r", [dict(ev)])      # * reimport : memes evenements, nouveau segment
        summary = SI.session_summary(str(self.home), "codex", "r")
        self.assertEqual((summary["count"], summary["last_ns"]), (2, self.now - 3 * DAY))

    def test_store_wide_cache_rereads_only_changed_sessions(self) -> None:
        for name in ("a", "b"):
            self.store.write_import_events("codex", name, [_event("codex", name, self.now - HOUR, "codex:rollout")], "")
            old = time.time() - 60
            os.utime(self.seg_dir("codex", name), (old, old))   # * dossier stable (hors du delai de stabilisation)
        first = SI.store_summaries(str(self.home))
        self.assertTrue((self.home / SI.CACHE_DIRNAME / SI.CACHE_NAME).is_file())
        with mock.patch.object(SI, "session_summary", side_effect=AssertionError("session relue")):
            self.assertEqual(SI.store_summaries(str(self.home)), first)
        self.store.write_import_events("codex", "b", [_event("codex", "b", self.now, "codex:rollout")], "")
        shutil.rmtree(self.seg_dir("codex", "a"))
        seen: list[str] = []
        real = SI.session_summary

        def spy(home: str, client: str, skey: str, write: bool = True) -> dict[str, Any]:
            seen.append(skey)
            return real(home, client, skey, write)

        with mock.patch.object(SI, "session_summary", side_effect=spy):
            now = SI.store_summaries(str(self.home))
        self.assertEqual((seen, list(now), now[("codex", "b")]["last_ns"]), (["b"], [("codex", "b")], self.now))

    def test_index_holds_no_content(self) -> None:
        ev = _event("codex", "p", self.now)
        ev["target"] = "SECRET-PATH"
        self.store.write_import_events("codex", "p", [ev], "")
        self.assertNotIn("SECRET", (self.seg_dir("codex", "p") / SI.INDEX_NAME).read_text(encoding="utf-8"))
        SI.store_summaries(str(self.home))
        self.assertNotIn("SECRET", (self.home / SI.CACHE_DIRNAME / SI.CACHE_NAME).read_text(encoding="utf-8"))


class PruneTests(_Base):
    def test_prune_uses_event_time_not_file_dates(self) -> None:
        self.store.write_event(_event("codex", "old", self.now - 40 * DAY))
        self.store.write_import_events("codex", "old", [_event("codex", "old", self.now - 45 * DAY, "codex:rollout")], "")
        self.store.write_event(_event("claude-code", "recent", self.now - DAY))
        for p in (self.home / "spool" / "claude-code" / "recent").iterdir():
            os.utime(p, (time.time() - 90 * 86400,) * 2)   # * fichier tres ancien, evenement recent
        rows = self.store.prune(30, dry_run=True)
        self.assertEqual([(r["client"], r["session"]) for r in rows], [("codex", "old")])
        self.assertEqual(rows[0]["last_event_iso"], S.now_iso((self.now - 40 * DAY) / 1e9))
        self.assertTrue((self.home / "spool" / "codex" / "old").is_dir(), "dry-run : rien n'est supprime")
        lines = prune_lines(rows, 30, dry_run=True)
        self.assertIn("1 session(s) a supprimer (dry-run", lines[0])
        self.assertEqual(lines[1], f"  codex/old : dernier evenement {rows[0]['last_event_iso']}")
        self.assertEqual(self.store.prune(30), rows)
        self.assertEqual([(c, k) for c, k, _ in self.store.iter_sessions()], [("claude-code", "recent")])
        self.assertFalse(self.seg_dir("codex", "old").exists())

    def test_copied_store_is_pruned_like_the_original(self) -> None:
        self.store.write_import_events("codex", "old", [_event("codex", "old", self.now - 40 * DAY, "codex:rollout")], "")
        copy = self.root / "copy"
        shutil.copytree(self.home, copy)                  # * dates de fichiers neuves
        (copy / "segments" / "codex" / "old" / SI.INDEX_NAME).unlink()
        rows = EventStore(copy, self.cfg).prune(30, dry_run=True)
        self.assertEqual([r["session"] for r in rows], ["old"])

    def test_import_dated_sessions_and_uncertain_sessions(self) -> None:
        self.store.write_event(_event("codex", "usage-only", self.now - 40 * DAY, plain_import=True))
        self.store.write_import_events("codex", "unreadable", [_event("codex", "unreadable", self.now - 40 * DAY)], "")
        (self.home / "spool" / "codex" / "empty").mkdir(parents=True)
        SI._KNOWN.clear()                                  # * prune lance par un autre processus (CLI)
        with mock.patch.object(SI, "_load_index", return_value={}), mock.patch.object(SI, "_read_segment", return_value=None):
            rows = self.store.prune(30, dry_run=True)
        self.assertEqual([r["session"] for r in rows], ["usage-only"], "illisible ou sans heure : session gardee")


class CollectionStatusTests(_Base):
    def rows(self) -> dict[str, dict[str, Any]]:
        return {r["client"]: r for r in H.collection_status(self.home, self.cfg)}

    def silence_codes(self) -> list[str]:
        return [w["code"] for w in H.check_collection(self.home, self.cfg) if w["code"] in H._WARN_CODES]

    def install(self, client: str, **meta: Any) -> None:
        p = H.install_meta_path(self.home, client)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"client": client, "configured_at": "2026-01-01T00:00:00Z", **meta}), encoding="utf-8")

    def test_row_shape_and_nothing_configured(self) -> None:
        rows = self.rows()
        self.assertEqual(set(rows), {CLIENT_CLAUDE_CODE, CLIENT_CODEX})
        for row in rows.values():
            self.assertTrue({"client", "state", "last_event_ns", "last_event_iso", "source", "detail_fr", "fix_fr"} <= set(row))
        # * Reglages par defaut du produit (import automatique actif ; coupe par tests/__init__) : rien encore a lire
        self.write_config({"transcripts": {"auto_import": True}, "rollouts": {"auto_import": True}})
        rows = self.rows()
        self.assertEqual((rows[CLIENT_CLAUDE_CODE]["state"], rows[CLIENT_CLAUDE_CODE]["code"],
                          rows[CLIENT_CLAUDE_CODE]["source"]), ("ok", "no_activity", "transcripts"))
        self.assertEqual((rows[CLIENT_CODEX]["state"], rows[CLIENT_CODEX]["code"]), ("ok", "no_activity"))
        self.write_config({"collector": {"sources": ["codex", "spool"]}})     # * ni source claude ni auto_import
        row = self.rows()[CLIENT_CLAUDE_CODE]
        self.assertEqual((row["state"], row["source"]), ("off", "transcripts"))
        self.assertIn("agentwatch start", row["fix_fr"])

    def test_transcripts_ok_then_stale_and_a_copied_store_stays_stale(self) -> None:
        self.transcript("C--proj", self.now - 2 * 60 * NS)
        self.store.write_import_events(CLIENT_CLAUDE_CODE, "t1", [_event(CLIENT_CLAUDE_CODE, "t1", self.now - 60 * NS, "claude:transcript")], "")
        row = self.rows()[CLIENT_CLAUDE_CODE]
        self.assertEqual((row["state"], row["source"]), ("ok", "transcripts"))
        self.assertEqual(row["last_event_iso"], S.now_iso((self.now - 60 * NS) / 1e9))
        self.transcript("C--proj", self.now + 2 * HOUR)    # * Claude ecrit encore, plus rien n'arrive
        row = self.rows()[CLIENT_CLAUDE_CODE]
        self.assertEqual((row["state"], row["code"]), ("stale", "silent_since_activity"))
        self.assertIn("collecteur", row["fix_fr"])
        copy = self.root / "copy"
        shutil.copytree(self.home, copy)                   # * cp -r : fichiers du store tout neufs
        copied = {r["client"]: r for r in H.collection_status(copy, self.cfg)}[CLIENT_CLAUDE_CODE]
        self.assertEqual(copied["state"], "stale")
        self.store.write_import_events(CLIENT_CLAUDE_CODE, "t1",       # * reimport : memes heures d'evenement
                                       [_event(CLIENT_CLAUDE_CODE, "t1", self.now - 60 * NS, "claude:transcript")], "")
        self.assertEqual(self.rows()[CLIENT_CLAUDE_CODE]["state"], "stale")

    def test_import_dated_events_are_not_activity(self) -> None:
        self.install(CLIENT_CLAUDE_CODE, scope="user")
        self.transcript("C--proj", self.now - 2 * HOUR)
        self.store.write_event(_event(CLIENT_CLAUDE_CODE, "s", self.now, plain_import=True))   # * ancien import d'usage
        row = self.rows()[CLIENT_CLAUDE_CODE]
        self.assertEqual((row["state"], row["code"], row["last_event_ns"]), ("stale", "never_received", None))

    def test_hooks_for_one_project_is_partial_not_broken(self) -> None:
        self.write_config({"collector": {"sources": ["codex", "spool"]}})     # * hooks seuls, transcripts non lus
        root = self.root / "work" / "simplexe"
        self.install(CLIENT_CLAUDE_CODE, scope="local", config_path=str(root / ".claude" / "settings.local.json"))
        hooked = H.claude_hook_roots(H.read_install_meta(self.home, CLIENT_CLAUDE_CODE))[0]
        self.transcript(hooked, self.now - 5 * 60 * NS)
        self.store.write_event(_event(CLIENT_CLAUDE_CODE, "h", self.now - 4 * 60 * NS))
        self.assertEqual(self.rows()[CLIENT_CLAUDE_CODE]["state"], "ok")
        self.transcript("C--ailleurs", self.now)          # * autre projet, hors de la portee des hooks
        row = self.rows()[CLIENT_CLAUDE_CODE]
        self.assertEqual((row["state"], row["code"], row["source"]), ("partial", "outside_hook_scope", "hooks"))
        self.assertIn("--scope user", row["fix_fr"])
        self.assertIn("pas une panne", row["detail_fr"])
        self.assertEqual(self.silence_codes(), ["outside_hook_scope"])
        self.transcript(hooked, self.now + 2 * HOUR)       # * le projet couvert ecrit, les hooks se taisent : panne
        row = self.rows()[CLIENT_CLAUDE_CODE]
        self.assertEqual((row["state"], row["code"]), ("stale", "silent_since_activity"))
        self.assertEqual(self.silence_codes(), ["silent_since_activity"])

    def test_transcript_reading_covers_every_project(self) -> None:
        root = self.root / "work" / "simplexe"
        self.install(CLIENT_CLAUDE_CODE, scope="project", config_path=str(root / ".claude" / "settings.json"))
        self.transcript("C--ailleurs", self.now - 60 * NS)
        self.store.write_event(_event(CLIENT_CLAUDE_CODE, "h", self.now - 2 * DAY))
        self.store.write_import_events(CLIENT_CLAUDE_CODE, "t", [_event(CLIENT_CLAUDE_CODE, "t", self.now - 30 * NS, "claude:transcript")], "")
        row = self.rows()[CLIENT_CLAUDE_CODE]
        self.assertEqual((row["state"], row["source"]), ("ok", "mixed"))

    def test_codex_rollouts_stale_until_imported(self) -> None:
        day = self.sessions.joinpath(*time.strftime("%Y %m %d", time.localtime()).split())
        day.mkdir(parents=True)
        p = day / "rollout-x.jsonl"
        p.write_text("{}\n", encoding="utf-8")
        row = self.rows()[CLIENT_CODEX]
        self.assertEqual((row["state"], row["code"], row["source"]), ("stale", "never_received", "rollouts"))
        self.assertIn("agentwatch start", row["fix_fr"])
        self.assertEqual(H.check_collection(self.home, self.cfg), [], "ni hooks installes ni evenement : rien a surveiller")
        R.write_events(self.store, "x", [_event(CLIENT_CODEX, "x", self.now, "codex:rollout")])
        self.assertEqual(self.rows()[CLIENT_CODEX]["state"], "ok")

    def test_resumed_thread_older_than_the_window_counts_when_tracked_by_the_import(self) -> None:
        from agentwatch.collector import rollout_io as RIO
        old_day = self.sessions.joinpath(*time.strftime("%Y %m %d", time.localtime(time.time() - 45 * 86400)).split())
        old_day.mkdir(parents=True)
        p = old_day / "rollout-repris.jsonl"
        p.write_text("{}\n", encoding="utf-8")                  # * date de modification : maintenant (fil repris)
        self.assertIsNone(H.client_activity_mtime(CLIENT_CODEX, self.cfg), "hors fenetre et jamais importe : ignore")
        state = {"files": {RIO.state_key(str(p)): {"sig": [1, 1], "last_ns": self.now - 50 * DAY}}}
        self.assertAlmostEqual(H.client_activity_mtime(CLIENT_CODEX, self.cfg, state) or 0, time.time(), delta=60)

    def test_codex_off_without_hooks_or_rollout_reading(self) -> None:
        self.write_config({"rollouts": {"auto_import": False}})
        row = self.rows()[CLIENT_CODEX]
        self.assertEqual((row["state"], row["code"]), ("off", "not_collected"))
        self.assertIn("rollouts.auto_import", row["fix_fr"])

    def test_status_is_event_time_based_and_fast_on_many_sessions(self) -> None:
        for i in range(300):
            self.store.write_import_events(CLIENT_CODEX, f"s{i}", [_event(CLIENT_CODEX, f"s{i}", self.now - i * HOUR, "codex:rollout")], "")
        H.collection_status(self.home, self.cfg)
        t = time.perf_counter()
        row = {r["client"]: r for r in H.collection_status(self.home, self.cfg)}[CLIENT_CODEX]
        elapsed = time.perf_counter() - t
        self.assertEqual(row["last_event_ns"], self.now)
        self.assertLess(elapsed, 1.5, "garde-fou large (machine de test chargee) ; mesure reelle dans le rapport")


class DiagnosticsRotationTests(_Base):
    def test_rotation_keeps_the_newest_and_counts_the_dropped(self) -> None:
        cfg = dict(self.cfg, max_diagnostics_files=5)
        store = EventStore(self.home, cfg)
        for i in range(12):
            self.assertIsNotNone(store.write_diagnostic("drop", {"n": i}))
            time.sleep(0.001)
        items = store.read_diagnostics()
        self.assertLessEqual(len(items), 5)
        self.assertEqual(items[0]["n"], 11, "le plus recent est toujours garde")
        self.assertEqual(store.diagnostics_dropped() + len(items), 12)
        stats = store.stats()
        self.assertEqual((stats["diagnostics"], stats["diagnostics_dropped"]), (len(items), store.diagnostics_dropped()))
        self.assertTrue(all("kind" in d for d in items), "le compteur n'est pas lu comme un incident")


if __name__ == "__main__":
    unittest.main()
