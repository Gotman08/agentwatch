"""Collecteur unifie (contrat K1) : passages incrementaux, rattrapage par tranches, boucle continue, verrou, arret,
battement, compaction du spool, etat du collecteur.

# * Dossiers sources TEMPORAIRES passes au constructeur : aucun test ne lit ~/.claude ni ~/.codex. Rollouts et
#   transcripts synthetiques (memes fabriques que test_rollouts et test_collect_claude_transcripts).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import cli
from agentwatch.collector import claude_reader as CR
from agentwatch.collector import daemon as D
from agentwatch.collector import follow as F
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector import transcripts as T
from agentwatch.collector.store import EventStore, longpath
from agentwatch.config import load_config
from agentwatch.core import schema as S
from tests.test_collect_claude_transcripts import CWD, SID, Tx, _usage
from tests.test_collect_codex_zst import _compress, _main
from tests.test_rollout_items import item
from tests.test_rollouts import ROOT, RolloutBuilder

_SCOPED = ("session", "thread", "agent")


def _transcript(requests: int = 6) -> Tx:
    """Fil principal Claude : `requests` requetes, chacune un appel Read et son resultat."""
    tx = Tx()
    tx.prompt("SECRET PROMPT : lis les fichiers")
    for i in range(requests):
        tx.tool(f"r{i}", f"toolu_{i}", "Read", {"file_path": os.path.join(CWD, f"f{i}.py")}, _usage(3, 100, 1000 * i, 40))
        tx.result(f"toolu_{i}", "x" * (300 + 50 * i))
    tx.text(f"r{requests}", "SECRET REPLY fini", _usage(0, 50, 2000, 20), stop="end_turn")
    return tx


class _Base(unittest.TestCase):
    collector_cfg: dict[str, Any] = {"background_priority": False}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.projects, self.sessions = root / "home", root / "projects", root / "sessions"
        self.day = self.sessions / "2026" / "09" / "19"
        for d in (self.home, self.projects, self.day):
            d.mkdir(parents=True)
        self.slug = self.projects / T.project_slug(CWD)
        self.write_config()

    def tearDown(self) -> None:
        RIO.close_parked()
        shutil.rmtree(longpath(self.tmp.name), ignore_errors=True)
        self.tmp.cleanup()

    def write_config(self, home: Path | None = None, **collector: Any) -> None:
        cfg = {"collector": {**self.collector_cfg, **collector}, "rollouts": {"background_priority": False}}
        ((home or self.home) / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.cfg = load_config(home or self.home)

    def collector(self, home: Path | None = None, **kw: Any) -> D.Collector:
        home = home or self.home
        return D.Collector(home, load_config(home), claude_projects_dir=self.projects, codex_sessions_dir=self.sessions, **kw)

    def put_transcript(self, tx: Tx, sid: str = SID) -> Path:
        self.slug.mkdir(parents=True, exist_ok=True)
        path = self.slug / f"{sid}.jsonl"
        path.write_bytes(tx.text_bytes())
        return path

    def put_rollout(self, b: RolloutBuilder, compressed: bool = False) -> Path:
        plain = self.day / f"rollout-2026-09-19T10-00-00-{b.thread_id}.jsonl"
        if compressed:
            path = Path(str(plain) + ".zst")
            path.write_bytes(_compress(b.text().encode("utf-8")))
            return path
        plain.write_text(b.text(), encoding="utf-8")
        return plain

    def events(self, home: Path | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for f in ((home or self.home) / "segments").rglob("segment-*.jsonl"):
            out += [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
        for f in ((home or self.home) / "spool").rglob("*.json"):
            if not f.name.startswith("_"):
                out.append(json.loads(f.read_text(encoding="utf-8")))
        return out

    @staticmethod
    def stable_ids(events: list[dict[str, Any]]) -> set[str]:
        """Identifiants des evenements hors totaux de session ou de fil (reecrits a chaque passage qui les change)."""
        return {e["event_id"] for e in events
                if not (e.get("phase") == S.PHASE_USAGE and (e.get("usage") or {}).get("scope") in _SCOPED)}


class RunOnce(_Base):
    def test_one_pass_reads_both_sources_then_only_what_changed(self) -> None:
        self.put_transcript(_transcript())
        self.put_rollout(_main())
        col = self.collector()
        out = col.run_once()
        for source in ("codex", "claude", "spool"):
            self.assertTrue({"files_checked", "files_read", "events_written", "errors", "duration_ms"} <= set(out[source]),
                            f"cles du contrat K1 pour {source}")
        self.assertEqual((out["codex"]["files_read"], out["claude"]["files_read"], out["errors"]), (1, 1, []))
        self.assertGreater(out["codex"]["events_written"], 0)
        self.assertGreater(out["claude"]["events_written"], 0)
        self.assertEqual(out["pending"], 0)
        again = col.run_once()
        self.assertEqual((again["files_read"], again["events_written"]), (0, 0), "rien de neuf : aucun fichier ouvert")
        self.assertNotIn("SECRET", json.dumps(self.events()))

    def test_source_directories_come_from_the_constructor_without_touching_the_config(self) -> None:
        cfg = load_config(self.home)
        col = D.Collector(self.home, cfg, claude_projects_dir=self.projects, codex_sessions_dir=self.sessions)
        self.assertEqual((col.claude_dir, col.codex_dir), (os.path.abspath(self.projects), os.path.abspath(self.sessions)))
        self.assertIsNone(cfg["transcripts"]["claude_projects_dir"], "configuration de l'appelant inchangee")
        self.assertIsNone(cfg["health"]["codex_sessions_dir"])
        only = D.Collector(self.home, cfg, claude_projects_dir=self.projects, codex_sessions_dir=self.sessions,
                           sources=("claude", "bogus"))
        self.assertEqual(only.sources, ("claude",))
        self.assertNotIn("codex", only.run_once())

    def test_settings_fall_back_to_defaults_on_invalid_values(self) -> None:
        got = D.settings({"collector": {"chunk_bytes": "abc", "idle_interval_s": -3, "sources": ["claude", "x"],
                                        "pass_budget_s": "1.5"}})
        self.assertEqual((got["chunk_bytes"], got["idle_interval_s"], got["sources"], got["pass_budget_s"]),
                         (D.DEFAULTS["chunk_bytes"], D.DEFAULTS["idle_interval_s"], ("claude",), 1.5))

    def test_a_held_lock_makes_a_pass_refuse_to_read(self) -> None:
        self.put_transcript(_transcript())
        lock = F.FollowLock(str(self.home))
        self.assertTrue(lock.acquire())
        try:
            out = self.collector().run_once()
        finally:
            lock.release()
        self.assertTrue(out["busy"])
        self.assertEqual(out["files_read"], 0)
        self.assertFalse((self.home / "segments").exists())


class Slices(_Base):
    """Lecture par tranches bornees : memes evenements qu'une lecture d'un seul tenant, sans doublon."""

    def whole_and_sliced(self, compressed: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        self.put_transcript(_transcript(requests=12))
        builder = _main()
        for i in range(8):
            builder.exec_(f"call_x{i}", [builder.cmd(f"exec-x{i}", f"rg TODO src/m{i}", "SECRET OUT " * 20)])
        self.put_rollout(builder, compressed=compressed)
        whole = self.home.parent / "whole"
        whole.mkdir()
        self.write_config(whole, chunk_bytes=64 * 1024 * 1024)
        self.assertEqual(self.collector(whole).run_once()["pending"], 0)
        self.write_config(chunk_bytes=1500)
        col = self.collector()
        passes = 0
        while True:
            out = col.run_once()
            self.assertEqual(out["errors"], [])
            passes += 1
            if not out["pending"]:
                break
            self.assertLess(passes, 200)
        return self.events(whole), self.events(), passes

    def check(self, compressed: bool) -> None:
        whole, sliced, passes = self.whole_and_sliced(compressed)
        self.assertGreater(passes, 5, "tranches de 1500 octets : plusieurs passages")
        self.assertEqual(self.stable_ids(sliced), self.stable_ids(whole))
        ids = [e["event_id"] for e in sliced]
        self.assertEqual(len(ids), len(set(ids)), "aucun doublon")
        # * Totaux de session : le plus complet (contrat C3) est celui d'une lecture d'un seul tenant.
        for client in ("codex", "claude-code"):
            def best(evs: list[dict[str, Any]]) -> dict[str, Any]:
                scoped = [e["usage"] for e in evs if e.get("client") == client and e.get("phase") == S.PHASE_USAGE
                          and (e.get("usage") or {}).get("scope") in _SCOPED]
                return max(scoped, key=lambda u: int(u.get("requests") or u.get("responses") or 0))
            self.assertEqual(best(sliced).get("total_tokens"), best(whole).get("total_tokens"), client)

    def test_plain_files(self) -> None:
        self.check(compressed=False)

    def test_compressed_rollout_resumes_its_parked_stream(self) -> None:
        opened = []
        real = RIO.open_at

        def counting(path: str, offset: int) -> Any:
            opened.append(offset)
            return real(path, offset)
        with mock.patch.object(RIO, "open_at", counting):
            self.check(compressed=True)
        self.assertLessEqual(len([o for o in opened if o]), 1,
                             "chaque tranche reprend le flux mis de cote, sans redecompresser depuis le debut")

    def test_a_slice_boundary_never_splits_a_message_from_its_double(self) -> None:
        """Element UserMessage puis sa ligne response_item de meme texte, separes par la fin d'une tranche : un seul
        message. Le fil est ancien (inactif), mais une tranche n'est pas la fin du fichier."""
        b = RolloutBuilder(ROOT).meta().turn("turn-1")
        item(b, {"type": "UserMessage", "id": "um-1", "content": [{"type": "text", "text": "SECRET demande", "text_elements": []}]})
        cut = len(("\n".join(b.lines) + "\n").encode("utf-8"))
        b.add("response_item", {"type": "message", "id": "msg_u1", "role": "user",
                                "content": [{"type": "input_text", "text": "SECRET demande"}]})
        path = str(self.put_rollout(b))
        store = EventStore(self.home, self.cfg)
        state, events, summ = R.import_rollout(store, self.cfg, b"k" * 32, path, None, max_bytes=cut)
        self.assertTrue(summ["more"])
        state, rest, summ = R.import_rollout(store, self.cfg, b"k" * 32, path, state, max_bytes=cut)
        self.assertFalse(summ["more"])
        users = [e for e in events + rest if e["phase"] == S.PHASE_MESSAGE and e["session_meta"].get("role") == "user"]
        self.assertEqual(len(users), 1)

    def test_claude_reader_stops_at_a_line_boundary_and_keeps_the_request_open(self) -> None:
        path = self.put_transcript(_transcript(requests=3))
        info = {"session_id": SID, "agent_id": None, "agent_type": None, "spawn_depth": None, "parent_tool_use_id": None,
                "rel": path.name, "path": str(path), "spawned": {}}
        reader = CR.TranscriptReader(info, b"k" * 32, self.cfg)
        got = reader.read_new_lines(max_bytes=400)
        self.assertTrue(got["more"])
        self.assertTrue(reader.st["tail_partial"], "tranche : la derniere requete reste ouverte")
        self.assertEqual(path.read_bytes()[reader.st["offset"] - 1:reader.st["offset"]], b"\n")
        reader.finish_pass(time.time_ns(), 1)
        self.assertTrue(reader.is_open())


class Ordering(_Base):
    def test_rollouts_live_first_then_slices_then_newest_history(self) -> None:
        paths = [str(self.day / f"rollout-2026-09-{d:02d}T10-00-00-x{d}.jsonl") for d in (10, 12, 11)]
        for p in paths:
            Path(p).write_text("{}\n", encoding="utf-8")
        old = time.time_ns() - 3600 * 10**9
        for p in paths:
            os.utime(p, ns=(old, old))
        live = str(self.day / "rollout-2026-09-01T10-00-00-live.jsonl")
        Path(live).write_text("{}\n", encoding="utf-8")       # * jamais lu mais modifie a l'instant
        grown, sliced = str(self.day / "rollout-a-grown.jsonl"), str(self.day / "rollout-b-sliced.jsonl")
        state = {"files": {RIO.state_key(grown): {"sig": [1, 1]}, RIO.state_key(sliced): {"sig": None}}}
        order = R.live_first([*paths, sliced, live, grown], state)
        self.assertEqual(order[:3], [live, grown, sliced])
        self.assertEqual([os.path.basename(p)[16:18] for p in order[3:]], ["12", "11", "10"])

    def test_transcripts_live_sessions_first(self) -> None:
        now = time.time_ns()
        rows = {"old-new": [{"key": "a", "mtime_ns": now - 10**13}], "old-known": [{"key": "b", "mtime_ns": now - 10**13}],
                "grown": [{"key": "c", "mtime_ns": now - 10**13}], "fresh": [{"key": "d", "mtime_ns": now}],
                "older-new": [{"key": "e", "mtime_ns": now - 10**14}]}
        files = {"b": {"sig": None}, "c": {"sig": [1, 2]}}
        todo = {sid: {r[0]["key"]} for sid, r in rows.items()}
        order = T.live_first(todo, rows, files, now)
        self.assertEqual(order[:2], ["fresh", "grown"])
        self.assertEqual(order[2:], ["old-known", "old-new", "older-new"])

    def test_a_deadline_defers_files_but_always_reads_one(self) -> None:
        for i in range(3):
            self.put_transcript(_transcript(requests=2), sid=f"{SID[:-1]}{i}")
            self.put_rollout(_main(thread=ROOT[:-1] + str(i)))
        past = time.monotonic() - 1
        tx = T.import_changed(str(self.home), dict(self.cfg, transcripts={"claude_projects_dir": str(self.projects)}),
                              deadline=past)
        self.assertEqual((tx["files_read"], tx["deferred"]), (1, 2))
        cfg = dict(self.cfg, health={"codex_sessions_dir": str(self.sessions)})
        ro = R.import_changed_rollouts(EventStore(self.home, cfg), cfg, deadline=past)
        self.assertEqual((ro["files"], ro["deferred"]), (1, 2))


class Backfill(_Base):
    def test_backfill_reads_everything_reports_progress_and_records_its_end(self) -> None:
        self.write_config(chunk_bytes=2000)
        self.put_transcript(_transcript(requests=10))
        self.put_rollout(_main(), compressed=True)
        seen: list[dict[str, Any]] = []
        out = self.collector().backfill(progress=seen.append)
        self.assertTrue(out["complete"])
        self.assertEqual(out["reason"], "rattrapage termine")
        self.assertGreater(out["passes"], 1)
        self.assertEqual((out["codex"]["files_read"] > 0, out["claude"]["files_read"] > 0), (True, True))
        self.assertEqual({p["source"] for p in seen} >= {"codex", "claude", "pass"}, True)
        hb = F.read_json(F.collector_status_path(str(self.home)))
        self.assertEqual((hb["mode"], hb["stopped"]["reason"], hb["backfill"]["done"]), ("rattrapage", "rattrapage termine", True))
        st = D.collector_status(self.home)
        self.assertEqual((st["state"], st["alive"]), ("stopped", False))
        self.assertIn("rattrapage termine", st["detail_fr"])
        self.assertEqual(self.collector().run_once()["files_read"], 0)


class Loop(_Base):
    def start(self, col: D.Collector, interval: float = 0.5) -> tuple[threading.Event, threading.Thread, dict[str, Any]]:
        stop = threading.Event()
        result: dict[str, Any] = {}
        th = threading.Thread(target=lambda: result.update(col.run_forever(stop, interval_s=interval)), daemon=True)
        th.start()
        return stop, th, result

    def wait_for(self, cond: Any, timeout: float = 10.0) -> float:
        t0 = time.monotonic()
        while not cond():
            if time.monotonic() - t0 > timeout:
                self.fail("delai depasse")
            time.sleep(0.02)
        return time.monotonic() - t0

    def test_lines_appended_reach_the_store_within_seconds_and_the_stop_is_recorded(self) -> None:
        tx = _transcript(requests=2)
        path = self.put_transcript(tx)
        col = self.collector()
        stop, th, result = self.start(col, interval=0.5)
        try:
            self.wait_for(lambda: any(e.get("call_id") == "toolu_1" for e in self.events()))
            self.assertTrue(D.collector_status(self.home)["alive"])
            time.sleep(2.5)                          # * plus rien : l'attente s'allonge (0,5 -> 1 -> 2 s)
            tx.tool("r9", "toolu_live", "Grep", {"pattern": "x"}, _usage(3, 10, 3000, 5))
            with open(path, "ab") as fh:
                fh.write((tx.lines[-1] + "\n").encode("utf-8"))
            latency = self.wait_for(lambda: any(e.get("call_id") == "toolu_live" for e in self.events()), timeout=5)
            self.assertLess(latency, 3.0, "fichier actif surveille : relu sans attendre la fin de l'attente")
        finally:
            stop.set()
            th.join(timeout=15)
        self.assertFalse(th.is_alive())
        self.assertEqual((result["started"], result["reason"]), (True, "arret demande par le programme hote"))
        self.assertFalse(F.is_running(str(self.home)), "verrou rendu")
        st = D.collector_status(self.home)
        self.assertEqual(st["state"], "stopped")
        self.assertIn("collecteur arrete : arret demande par le programme hote",
                      Path(F.log_path(str(self.home), F.COLLECTOR_LOG_FILENAME)).read_text(encoding="utf-8"))

    def test_stop_follow_stops_the_collector_and_reports_its_reason(self) -> None:
        stop, th, result = self.start(self.collector(), interval=1.0)
        try:
            self.wait_for(lambda: D.collector_status(self.home)["alive"])
            self.assertEqual(cli.main(["--home", str(self.home), "import-rollouts", "--stop-follow", "--reason", "mise a jour"]), 0)
            th.join(timeout=15)
        finally:
            stop.set()
            th.join(timeout=15)
        self.assertEqual(result["reason"], "arret demande : mise a jour")
        self.assertIsNone(F.stop_requested(str(self.home)), "demande consommee")
        self.assertEqual(F.read_status(str(self.home))["stopped"]["reason"], "arret demande : mise a jour")
        lines = cli._follow_state_lines(self.home)
        self.assertTrue(lines[0].startswith("suivi continu : ARRETE"))
        self.assertIn("arret demande : mise a jour", lines[0])

    def test_a_second_collector_waits_or_gives_up(self) -> None:
        stop, th, _ = self.start(self.collector())
        try:
            self.wait_for(lambda: D.collector_status(self.home)["alive"])
            got = self.collector().run_forever(threading.Event(), standby=False)
            self.assertEqual(got["started"], False)
            self.assertEqual(D.run_follow(self.home, load_config(self.home), out=lambda s: None, err=lambda s: None), 3)
        finally:
            stop.set()
            th.join(timeout=15)

    def test_a_failing_source_never_stops_the_loop(self) -> None:
        self.put_transcript(_transcript())
        self.put_rollout(_main())
        col = self.collector()
        with mock.patch.object(R, "import_changed_rollouts", side_effect=RuntimeError("panne simulee")):
            stop, th, result = self.start(col, interval=0.5)
            try:
                self.wait_for(lambda: (F.read_json(F.collector_status_path(str(self.home))).get("ticks") or 0) >= 3)
            finally:
                stop.set()
                th.join(timeout=15)
        self.assertEqual(result["started"], True)
        hb = F.read_json(F.collector_status_path(str(self.home)))
        self.assertEqual((hb["last_error"]["source"], hb["last_error"]["error"]), ("codex", "RuntimeError: panne simulee"))
        self.assertGreater(hb["totals"]["claude"]["events_written"], 0, "l'autre source continue")
        log = Path(F.log_path(str(self.home), F.COLLECTOR_LOG_FILENAME)).read_text(encoding="utf-8")
        self.assertEqual(log.count("! codex : RuntimeError: panne simulee"), 1, "une meme erreur une fois par 10 min")
        self.assertIn("pile d'appels (codex)", log)

    def test_the_wait_grows_when_idle_and_resets_on_activity(self) -> None:
        col = self.collector()
        col.status = {"totals": {}, "backfill": {"done": True}}
        idle = {"files_read": 0, "events_written": 0, "pending": 0, "errors": []}
        delays = []
        with mock.patch.object(col, "_pass", return_value=idle), mock.patch.object(col, "_write_status"):
            interval = 2.0
            for _ in range(4):
                interval = col._tick(2.0, interval, 10.0)
                delays.append(interval)
            with mock.patch.object(col, "_pass", return_value={**idle, "files_read": 1, "events_written": 3}):
                delays.append(col._tick(2.0, interval, 10.0))
            with mock.patch.object(col, "_pass", return_value={**idle, "pending": 2}):
                delays.append(col._tick(2.0, 2.0, 10.0))
        self.assertEqual(delays, [4.0, 8.0, 10.0, 10.0, 2.0, D.BACKLOG_PAUSE_S])

    def test_run_follow_prints_codex_activity(self) -> None:
        self.put_rollout(_main())
        cfg = load_config(self.home)
        cfg["transcripts"]["claude_projects_dir"], cfg["health"]["codex_sessions_dir"] = str(self.projects), str(self.sessions)
        lines: list[str] = []
        stop = threading.Event()
        th = threading.Thread(target=lambda: lines.append(str(D.run_follow(self.home, cfg, 0.5, out=lines.append,
                                                                            err=lines.append, stop_event=stop))), daemon=True)
        th.start()
        try:
            self.wait_for(lambda: any("Codex :" in s for s in lines))
        finally:
            stop.set()
            th.join(timeout=15)
        self.assertEqual(lines[-1], "0")
        self.assertIn("collecteur arrete", lines[-2])


class Spool(_Base):
    def put_spool(self, store: EventStore, session: str, n: int, ns: int) -> None:
        for i in range(n):
            ev = S.empty_event()
            ev.update({"client": "claude-code", "session_id": session, "phase": S.PHASE_START, "call_id": f"c{i}",
                       "event_id": f"{session}-{i}", "received_time_ns": ns + i})
            store.write_event(ev)

    def test_idle_sessions_are_compacted_and_busy_ones_left_alone(self) -> None:
        store = EventStore(self.home, self.cfg)
        old_ns = time.time_ns() - 3600 * 10**9
        self.put_spool(store, "idle", 5, old_ns)
        for f in (self.home / "spool" / "claude-code" / "idle").iterdir():
            os.utime(f, ns=(old_ns, old_ns))
        self.put_spool(store, "busy", 3, time.time_ns())
        before = {e["event_id"] for e in self.events()}
        out = self.collector().run_once()["spool"]
        self.assertEqual((out["files_read"], out["sessions_compacted"], out["events_written"]), (5, 1, 0))
        self.assertEqual(list((self.home / "spool" / "claude-code" / "idle").iterdir()), [])
        self.assertEqual(len(list((self.home / "spool" / "claude-code" / "busy").iterdir())), 3)
        self.assertEqual({e["event_id"] for e in self.events()}, before, "aucun evenement perdu")

    def test_an_overfull_session_is_compacted_even_when_active(self) -> None:
        self.write_config(spool_max_files=4)
        store = EventStore(self.home, self.cfg)
        self.put_spool(store, "flood", 6, time.time_ns())
        out = self.collector().run_once()["spool"]
        self.assertEqual(out["files_read"], 6)

    def test_a_file_that_cannot_be_removed_stays_and_is_deduplicated(self) -> None:
        store = EventStore(self.home, self.cfg)
        old_ns = time.time_ns() - 3600 * 10**9
        self.put_spool(store, "held", 2, old_ns)
        for f in (self.home / "spool" / "claude-code" / "held").iterdir():
            os.utime(f, ns=(old_ns, old_ns))
        real_unlink = Path.unlink

        def held_open(path: Path, *a: Any, **k: Any) -> None:
            if path.name.endswith(".json"):
                raise PermissionError("ouvert par un autre processus")
            real_unlink(path, *a, **k)
        with mock.patch.object(Path, "unlink", held_open):
            self.collector().run_once()
        events, _ = store.read_session_events("claude-code", "held")
        self.assertEqual(len(events), 4, "segment + fichiers restes : doublons")
        self.assertEqual({e["event_id"] for e in events}, {"held-0", "held-1"})


class Status(_Base):
    def test_states_from_lock_and_heartbeat(self) -> None:
        home = str(self.home)
        self.assertEqual(D.collector_status(home)["state"], "never")
        pid = os.getpid()
        lock = F.FollowLock(home)
        self.assertTrue(lock.acquire())
        try:
            self.assertEqual(D.collector_status(home)["state"], "busy", "import ponctuel")
            os.remove(F.holder_path(home))
            self.assertEqual(D.collector_status(home)["state"], "busy", "verrou sans trace ni battement : import suppose")
        finally:
            lock.release()
        lock = F.FollowLock(home, "follow")
        self.assertTrue(lock.acquire())
        try:
            now = time.time()
            F.write_status(home, {"pid": pid, "started": "x", "last_tick_epoch": now - 5, "interval_s": 30, "stopped": None})
            st = D.collector_status(home, now=now)
            self.assertEqual((st["state"], st["alive"], st["pid"], st["sources"]), ("follow", True, pid, ["codex"]))
            os.remove(F.status_path(home))
        finally:
            lock.release()
        lock = F.FollowLock(home, "collector")
        self.assertTrue(lock.acquire())
        try:
            atomic = {"kind": "collector", "mode": "continu", "pid": pid, "started_epoch": now - 400, "last_tick_epoch": now - 300,
                      "interval_s": 10, "stopped": None, "sources": ["codex", "claude"]}
            os.makedirs(self.home / "import", exist_ok=True)
            (self.home / "import" / "collector.json").write_text(json.dumps(atomic), encoding="utf-8")
            st = D.collector_status(home, now=now)
            self.assertEqual((st["state"], st["alive"], st["pid"]), ("stalled", False, pid))
            self.assertIn("bloque", st["detail_fr"])
            self.assertEqual(D.collector_status(home, now=now - 280)["state"], "running")
            (self.home / "import" / "collector.json").write_text(json.dumps({**atomic, "pid": 9}), encoding="utf-8")
            st = D.collector_status(home, now=now)
            self.assertEqual((st["state"], st["pid"]), ("starting", pid), "battement d'un autre processus : il demarre")
        finally:
            lock.release()
        st = D.collector_status(home, now=time.time())
        self.assertEqual((st["state"], st["running"], st["pid"]), ("stopped", False, None))
        self.assertIn("arret non consigne", st["detail_fr"])

    def test_follow_state_reads_the_most_recent_of_both_status_files(self) -> None:
        home = str(self.home)
        F.write_status(home, {"pid": 1, "started": "a", "last_tick_epoch": 100.0, "stopped": {"reason": "ancien"}})
        (self.home / "import" / "collector.json").write_text(json.dumps({"kind": "collector", "pid": 2, "last_tick_epoch": 200.0}),
                                                             encoding="utf-8")
        self.assertEqual(F.read_status(home)["pid"], 2)
        d = F.describe(home)
        self.assertTrue(d["log"].endswith("collector.log"))
        self.assertTrue(d["status_file"].endswith("collector.json"))
        F.write_status(home, {"pid": 3, "started": "b", "last_tick_epoch": 300.0})
        self.assertEqual(F.read_status(home)["pid"], 3)
        self.assertTrue(F.describe(home)["log"].endswith("follow.log"))


class Plumbing(_Base):
    def _age(self, path: Path, seconds: float = 30.0) -> None:
        t = time.time() - seconds
        os.utime(path, (t, t))

    def test_watch_sees_a_grown_file_and_a_new_file(self) -> None:
        f = self.home / "a.jsonl"
        f.write_text("x\n", encoding="utf-8")
        self._age(self.projects)
        w = D.Watch()
        w.rebuild([str(f)], [str(self.projects)], time.monotonic())
        self.assertFalse(w.changed())
        with open(f, "a", encoding="utf-8") as fh:
            fh.write("y\n")
        self.assertTrue(w.changed())
        w.rebuild([], [str(self.projects)], time.monotonic())
        self.assertFalse(w.changed())
        (self.projects / "new-project").mkdir()
        self.assertTrue(w.changed())
        w.rebuild([], [], time.monotonic() + D.HOT_S + 1)
        self.assertEqual(w.hot, {}, "fichier inactif depuis HOT_S : plus surveille")

    def test_history_read_by_a_backfill_is_not_watched(self) -> None:
        old, live = self.home / "old.jsonl", self.home / "live.jsonl"
        for p in (old, live):
            p.write_text("x\n", encoding="utf-8")
        self._age(old, D.HOT_S + 60)
        w = D.Watch()
        w.rebuild([str(old), str(live), str(self.home / "gone.jsonl")], [], time.monotonic())
        self.assertEqual(set(w.hot), {str(live)}, "seul un fichier ecrit depuis moins de HOT_S est surveille")

    def test_a_folder_changed_in_the_same_clock_tick_is_checked_again(self) -> None:
        (self.projects / "p1").mkdir()
        w = D.Watch()
        w.rebuild([], [str(self.projects)], time.monotonic())
        self.assertEqual(w.sigs[str(self.projects)], D.UNSETTLED)
        self.assertTrue(w.changed(), "dossier modifie a l'instant : un second passage le relit")
        self._age(self.projects)
        w.rebuild([], [str(self.projects)], time.monotonic())
        self.assertFalse(w.changed(), "dossier stable : plus de passage en trop")
        self.assertIsNone(D._dir_sig(str(self.projects / "absent"), time.time_ns()))

    def test_parked_streams_resume_only_at_their_offset(self) -> None:
        a, b, c = (self.home / f"{n}.bin" for n in "abc")
        for p in (a, b, c):
            p.write_bytes(b"0123456789")
        fa = open(a, "rb")
        fa.read(4)
        RIO.park(str(a), [10, 1], 4, fa)
        self.assertIsNone(RIO.resume_at(str(a), 5, [10, 1]), "autre octet : flux ferme")
        self.assertTrue(fa.closed)
        fb, fc, fd = open(b, "rb"), open(c, "rb"), open(a, "rb")
        RIO.park(str(b), [1, 1], 0, fb)
        RIO.park(str(c), [1, 1], 0, fc)
        RIO.park(str(a), [1, 1], 0, fd)
        self.assertTrue(fb.closed, "deux flux au plus : le plus ancien est ferme")
        self.assertIs(RIO.resume_at(str(c), 0, [1, 1]), fc)
        fc.close()
        RIO.close_parked()
        self.assertTrue(fd.closed)

    @unittest.skipUnless(os.name == "nt", "mode arriere-plan des fils : Windows seulement")
    def test_background_mode_is_per_thread_and_restored(self) -> None:
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.GetCurrentThread.restype = ctypes.c_void_p
        k32.GetThreadPriority.argtypes = [ctypes.c_void_p]
        before = k32.GetThreadPriority(k32.GetCurrentThread())
        with D.background_thread(True) as began:
            self.assertTrue(began)
            inside = k32.GetThreadPriority(k32.GetCurrentThread())
            with D.background_thread(True) as nested:
                self.assertFalse(nested, "deja en arriere-plan : rien a refaire ni a defaire")
        self.assertLess(inside, before)
        self.assertEqual(k32.GetThreadPriority(k32.GetCurrentThread()), before)


if __name__ == "__main__":
    unittest.main()
