"""Rollouts Codex compresses (.jsonl.zst), detection des changements, inventaire du contexte (C6), fils fourches (C7).

# * Rollouts SYNTHETIQUES au format observe le 2026-12-07 (codex-cli 0.164 a 0.171) : aucune capture reelle. Codex
#   compresse ses rollouts termines (une trame zstd) ; les offsets d'import sont ceux du contenu decompresse.
"""

from __future__ import annotations

import io
import json
import os
import random
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch.collector import health as H
from agentwatch.collector import inventory as INV
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core.session import load_session
from agentwatch.reports import inspect as INS
from tests.test_rollouts import CHILD, ROOT, RolloutBuilder


def _compress(data: bytes) -> bytes:
    try:
        from compression import zstd   # type: ignore[import-not-found]
        return zstd.compress(data)
    except ImportError:
        try:
            import zstandard           # type: ignore[import-not-found]
            return zstandard.ZstdCompressor().compress(data)
        except ImportError:
            raise unittest.SkipTest("aucun compresseur zstd pour ecrire les rollouts de test") from None


def _main(thread: str = ROOT) -> RolloutBuilder:
    b = RolloutBuilder(thread).meta().turn("turn-1", "Merci de verifier le build du module.")
    b.exec_("call_1", [b.cmd("exec-a", "Get-Content Source/a.cpp -TotalCount 40", "SECRET FILE A"),
                       b.mcp("exec-b", "codegraph", "codegraph_explore", {"q": "x"}, "SECRET MCP OUT")])
    b.exec_("call_2", [b.cmd("exec-c", "cmake --build build", "error: build failed", code=1)], usage=(2000, 1000, 80))
    b.fn("call_3", "collaboration", "send_message", {"target": "/root/tache", "message": "Rappel : ne pas toucher Content."}, "")
    b.end_turn("turn-1")
    return b


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.sessions = root / "home", root / "sessions"
        self.day = self.sessions / "2026" / "09" / "19"
        self.day.mkdir(parents=True)
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(self.sessions)},
                                                           "rollouts": {"background_priority": False}}), encoding="utf-8")
        self.cfg = load_config(self.home)
        self.store = EventStore(self.home, self.cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def plain(self, b: RolloutBuilder, text: str | None = None, day: Path | None = None) -> Path:
        p = (day or self.day) / f"rollout-2026-09-19T10-00-00-{b.thread_id}.jsonl"
        p.write_bytes((text if text is not None else b.text()).encode("utf-8"))
        return p

    def zst(self, b: RolloutBuilder, text: str | None = None, keep_plain: bool = False, day: Path | None = None) -> Path:
        plain = (day or self.day) / f"rollout-2026-09-19T10-00-00-{b.thread_id}.jsonl"
        p = Path(str(plain) + ".zst")
        p.write_bytes(_compress((text if text is not None else b.text()).encode("utf-8")))
        if not keep_plain and plain.exists():
            plain.unlink()
        return p

    def events(self) -> list[dict[str, Any]]:
        out = []
        for f in (self.home / "segments").rglob("*.jsonl"):
            out += [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
        return out

    def view(self) -> Any:
        return load_session(self.store, "codex", ROOT, self.cfg)


class RolloutIoTests(_Base):
    def test_logical_name_and_state_key_ignore_compression(self) -> None:
        p = str(self.day / f"rollout-x-{ROOT}.jsonl")
        self.assertEqual(RIO.logical_name(p + ".zst"), p)
        self.assertEqual(RIO.state_key(p + ".zst"), RIO.state_key(p))
        self.assertEqual(R._thread_id_from_path(p + ".zst"), ROOT)

    def test_compressed_stream_positions_at_a_decompressed_offset(self) -> None:
        data = b"".join(f'{{"timestamp": "2026-09-19T10:00:{i:02d}.000Z", "n": {i}}}\n'.encode() for i in range(50))
        p = self.day / "rollout-a.jsonl.zst"
        p.write_bytes(_compress(data[:700]) + _compress(data[700:]))       # * deux trames : lues l'une apres l'autre
        offset = data.index(b'"n": 30') - data[:data.index(b'"n": 30')][::-1].index(b"\n") if False else \
            data.index(b'{"timestamp": "2026-09-19T10:00:30')
        self.assertEqual(json.loads(RIO.read_line_at(str(p), offset, 1000))["n"], 30)
        fh, reached = RIO.open_at(str(p), len(data) + 10)
        with fh:
            self.assertEqual(reached, len(data))                           # * contenu plus court : position reelle rendue
        self.assertEqual(RIO.read_line_at(str(p), len(data) + 10, 1000), b"")
        self.assertEqual(RIO.last_line_ns(str(p)), RIO.iso_to_ns("2026-09-19T10:00:49.000Z"))

    def test_line_cursor_reads_forward_once_and_rewinds_when_needed(self) -> None:
        lines = [f'{{"timestamp": "2026-09-19T10:00:00.000Z", "n": {i}}}\n'.encode() for i in range(20)]
        p = self.day / "rollout-b.jsonl.zst"
        p.write_bytes(_compress(b"".join(lines)))
        offsets = [sum(len(x) for x in lines[:i]) for i in range(20)]
        cur = RIO.LineCursor(str(p))
        real = RIO.open_rollout
        with mock.patch.object(RIO, "open_rollout", side_effect=real) as opened:
            try:
                self.assertEqual([json.loads(cur.line_at(offsets[i], 1000))["n"] for i in (2, 5, 5, 19, 19, 1)],
                                 [2, 5, 5, 19, 19, 1])
            finally:
                cur.close()
        self.assertEqual(opened.call_count, 2)            # * une ligne redemandee n'est pas relue ; un retour arriere rouvre

    def test_one_file_per_thread_and_plain_text_wins(self) -> None:
        a = self.zst(_main())
        b = self.plain(RolloutBuilder(CHILD, parent=ROOT).meta())
        self.zst(RolloutBuilder(CHILD, parent=ROOT).meta(), keep_plain=True)
        found = R.discover_rollouts(self.cfg)
        self.assertEqual(sorted(found), sorted([str(a), str(b)]))

    def test_without_decompressor_the_reason_is_explained(self) -> None:
        p = self.zst(_main())
        with mock.patch.object(RIO, "_backend", None):
            ok, detail = R.zstd_support()
            self.assertFalse(ok)
            self.assertIn("zstandard", detail)
            with self.assertRaises(RIO.ZstdUnavailable):
                RIO.open_rollout(str(p))
            out = R.import_changed_rollouts(self.store, self.cfg)
            self.assertEqual((out["skipped_zstd"], out["files_read"], out["errors"]), (1, 0, []))
            self.assertEqual(R.load_state(str(self.home)).get("seen") or {}, {})   # * pas note comme vu : relu plus tard
        self.assertTrue(R.zstd_support()[0])
        self.assertEqual(R.import_changed_rollouts(self.store, self.cfg)["files_read"], 1)

    def _zstandard_module(self) -> Any:
        """Le paquet zstandard s'il est installe ; sinon (Python 3.14+ sans le paquet) une imitation de son
        `decompressobj` faite avec compression.zstd ; sinon le test est saute."""
        try:
            import zstandard           # type: ignore[import-not-found]
            return zstandard
        except ImportError:
            pass
        try:
            from compression import zstd   # type: ignore[import-not-found]
        except ImportError:
            raise unittest.SkipTest("ni le paquet zstandard ni compression.zstd (Python 3.14+)") from None

        class FakeDecompressor:
            def decompressobj(self) -> Any:
                return zstd.ZstdDecompressor()      # * decompress(data), eof, unused_data : la meme interface

        return type("zstandard", (), {"ZstdDecompressor": FakeDecompressor, "ZstdError": zstd.ZstdError,
                                      "__version__": "0.0-test"})

    def test_zstandard_package_is_read_across_frames(self) -> None:
        mod = self._zstandard_module()
        data = b'{"timestamp": "2026-09-19T10:00:00.000Z"}\n' * 3
        p = self.day / "rollout-c.jsonl.zst"
        p.write_bytes(_compress(data[:40]) + _compress(data[40:]))
        with mock.patch.object(RIO, "_backend", ("zstandard", mod)):
            with RIO.open_rollout(str(p)) as fh:
                self.assertEqual(fh.read(), data)
            self.assertIn(f"zstandard {mod.__version__}", RIO.zstd_support()[1])

    def test_zstandard_package_reports_a_truncated_file(self) -> None:
        # * Constate le 2026-12-11 avec zstandard 0.26 (Python 3.13) : son stream_reader rendait la fin d'un fichier
        #   tronque sans erreur, et le rollout passait pour complet.
        mod = self._zstandard_module()
        data = "".join(json.dumps({"timestamp": "2026-09-19T10:00:00.000Z", "i": i, "pad": "x" * (i % 97)}) + "\n"
                       for i in range(20000)).encode("utf-8")
        blob = _compress(data[:1000]) + _compress(data[1000:])
        p = self.day / "rollout-t.jsonl.zst"
        p.write_bytes(blob[: len(blob) - 50])
        with mock.patch.object(RIO, "_backend", ("zstandard", mod)):
            got = bytearray()
            with RIO.open_rollout(str(p)) as fh:
                with self.assertRaises(RIO.ZstdCorrupt):
                    while chunk := fh.read1(1 << 16):
                        got += chunk
            self.assertTrue(data.startswith(bytes(got)), "le contenu rendu avant l'erreur est exact")
            self.assertGreater(len(got), 1000, "la premiere trame et le debut de la seconde sont rendus")
            p.write_bytes(blob + b"\x00\x01pas du zstd")
            with RIO.open_rollout(str(p)) as fh, self.assertRaises(RIO.ZstdCorrupt):
                fh.read()
            p.write_bytes(b"")
            with RIO.open_rollout(str(p)) as fh:
                self.assertEqual(fh.read(), b"")

    def test_zstandard_package_gets_small_slices(self) -> None:
        # * `decompressobj().decompress` n'a pas de taille de sortie maximale : la sortie d'un appel suit l'entree donnee,
        #   jusqu'a 2 Go pour 64 Ko d'un contenu tres repetitif. Petits morceaux : sortie bornee, perte bornee.
        mod = self._zstandard_module()
        fed: list[int] = []

        class Spy:
            def __init__(self) -> None:
                self.inner = mod.ZstdDecompressor()

            def decompressobj(self) -> Any:
                obj = self.inner.decompressobj()

                class Frame:
                    def decompress(self, data: bytes) -> bytes:
                        fed.append(len(data))
                        return obj.decompress(data)

                    def __getattr__(self, name: str) -> Any:
                        return getattr(obj, name)

                return Frame()

        spy = type("zstandard", (), {"ZstdDecompressor": Spy, "ZstdError": mod.ZstdError, "__version__": "spy"})
        data = b'{"timestamp": "2026-09-19T10:00:00.000Z", "type": "x"}\n' * 200000
        p = self.day / "rollout-r.jsonl.zst"
        p.write_bytes(_compress(data) + _compress(b"fin\n"))
        with mock.patch.object(RIO, "_backend", ("zstandard", spy)):
            with RIO.open_rollout(str(p)) as fh:
                self.assertEqual(fh.read(), data + b"fin\n")
        self.assertTrue(fed)
        self.assertLessEqual(max(fed), RIO._FRAME_SLICE)


class CompressedImportTests(_Base):
    def test_compressed_rollout_imports_like_the_plain_one(self) -> None:
        text = _main().text()
        R.import_rollouts(self.store, self.cfg, [str(self.plain(RolloutBuilder(ROOT), text))])
        plain_ids = sorted(e["event_id"] for e in self.events())
        shutil.rmtree(self.home / "segments")
        (self.home / "import" / R.STATE_FILENAME).unlink()
        out = R.import_rollouts(self.store, self.cfg, [str(self.zst(RolloutBuilder(ROOT), text))])
        self.assertEqual(out["errors"], [])
        evs = self.events()
        self.assertEqual(sorted(e["event_id"] for e in evs), plain_ids)
        names = {(e.get("evidence") or {}).get("source", {}).get("file") for e in evs} - {None}
        self.assertEqual(names, {f"rollout-2026-09-19T10-00-00-{ROOT}.jsonl"})   # * nom logique, octets decompresses

    def test_tracked_plain_rollout_resumes_in_its_compressed_file_without_duplicates(self) -> None:
        # * Constate le 2026-12-07 : les 68 rollouts deja importes n'existent plus qu'en .jsonl.zst.
        text = _main().text()
        lines = text.splitlines(keepends=True)
        half = "".join(lines[: len(lines) // 2])
        R.import_rollouts(self.store, self.cfg, [str(self.plain(RolloutBuilder(ROOT), half))])
        z = self.zst(RolloutBuilder(ROOT), text)
        out = R.import_changed_rollouts(self.store, self.cfg, days=7)
        self.assertEqual((out["files_read"], out["lines"]), (1, len(lines) - len(lines) // 2))
        ids = [e["event_id"] for e in self.events()]
        self.assertEqual(len(ids), len(set(ids)))
        st = R.load_state(str(self.home))["files"]
        self.assertEqual(list(st), [RIO.state_key(str(z))])
        self.assertEqual(st[RIO.state_key(str(z))]["offset"], len(text.encode("utf-8")))
        v = self.view()
        self.assertEqual((len(v.calls), v.counts["duplicate_events"]), (4, 0))

    def test_old_plain_source_reads_the_same_line_in_the_compressed_file(self) -> None:
        p = self.plain(_main())
        R.import_rollouts(self.store, self.cfg, [str(p)])
        call = next(c for c in self.view().calls if c.call_id == "exec-c")
        src = call.evidence["source_end"]
        self.assertTrue(src["file"].endswith(".jsonl"))
        before = R.read_call_source(self.cfg, src, b"k" * 32)
        self.zst(RolloutBuilder(ROOT), p.read_text(encoding="utf-8"))
        self.assertFalse(p.exists())
        self.assertTrue(R.find_rollout(self.cfg, src["file"]).endswith(".jsonl.zst"))
        self.assertEqual(R.read_call_source(self.cfg, src, b"k" * 32), before)
        self.assertEqual(R.read_call_source(self.cfg, src, b"k" * 32, {}), before)    # * curseur du cache
        self.assertIn("error: build failed", before[0] or "")
        raw = R.read_source_line(R.find_rollout(self.cfg, src["file"]) or "", src["offset"])
        self.assertEqual(json.loads(raw or b"{}")["payload"]["item"]["id"], "exec-c")

    def test_unchanged_files_are_not_opened(self) -> None:
        self.zst(_main())
        self.plain(RolloutBuilder(CHILD, parent=ROOT, nickname="Sagan").meta().turn("turn-c"))
        first = R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual(first["files_read"], 2)
        before = (self.home / "import" / R.STATE_FILENAME).stat().st_mtime_ns
        with mock.patch.object(RIO, "open_rollout", side_effect=AssertionError("fichier ouvert")):
            again = R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual((again["files_read"], again["skipped_unchanged"], again["errors"]), (0, 2, []))
        self.assertEqual((self.home / "import" / R.STATE_FILENAME).stat().st_mtime_ns, before)   # * etat non reecrit

    def test_window_bounds_only_the_first_discovery(self) -> None:
        old = RolloutBuilder("01a0bbbb-0000-7000-8000-000000000009")
        old.t -= timedelta(days=20)
        p = self.zst(old.meta().turn("turn-o", "Ancien fil."))
        past = time.time() - 20 * 86400
        os.utime(p, (past, past))
        out = R.import_changed_rollouts(self.store, self.cfg, days=7)
        self.assertEqual((out["files_read"], out["outside_window"]), (0, 1))
        self.assertIn(RIO.state_key(str(p)), R.load_state(str(self.home))["seen"])
        with mock.patch.object(RIO, "open_rollout", side_effect=AssertionError("fichier ouvert")):
            self.assertEqual(R.import_changed_rollouts(self.store, self.cfg, days=7)["outside_window"], 1)
        # * Codex reprend le fil : le fichier change, il est lu malgre la fenetre (date toujours figee)
        old.add("event_msg", {"type": "task_started", "turn_id": "turn-o2", "model_context_window": 400000})
        p = self.zst(old)
        os.utime(p, (past, past))
        out = R.import_changed_rollouts(self.store, self.cfg, days=7)
        self.assertEqual(out["files_read"], 1)
        st = R.load_state(str(self.home))
        self.assertEqual((list(st["seen"]), list(st["files"])), ([], [RIO.state_key(str(p))]))

    def test_list_rollouts_keeps_its_window_semantics_for_compressed_files(self) -> None:
        old = RolloutBuilder("01a0bbbb-0000-7000-8000-000000000009")
        old.t -= timedelta(days=20)
        p = self.zst(old.meta().turn("turn-o", "Ancien fil."))
        past = time.time() - 20 * 86400
        os.utime(p, (past, past))
        live = RolloutBuilder("01a0cccc-0000-7000-8000-000000000003")
        live.t = datetime.now(timezone.utc) - timedelta(minutes=5)
        q = self.zst(live.meta().turn("turn-l", "En cours."))
        os.utime(q, (past, past))                                          # * date figee, derniere ligne recente
        self.assertEqual(R.list_rollouts(self.cfg, 7), [str(q)])
        self.assertEqual(sorted(R.list_rollouts(self.cfg, None)), sorted([str(p), str(q)]))

    def test_a_session_read_again_brings_its_old_threads(self) -> None:
        past = time.time() - 20 * 86400
        child = RolloutBuilder(CHILD, parent=ROOT, nickname="Sagan")
        child.t -= timedelta(days=20)
        c = self.zst(child.meta().turn("turn-c", "Tache"))
        root = RolloutBuilder(ROOT)
        root.t -= timedelta(days=20)
        r = self.zst(root.meta().turn("turn-1", "Debut"))
        for p in (c, r):
            os.utime(p, (past, past))
        self.assertEqual(R.import_changed_rollouts(self.store, self.cfg, days=7)["outside_window"], 2)
        root.add("event_msg", {"type": "task_started", "turn_id": "turn-2", "model_context_window": 400000})
        r = self.zst(root)
        os.utime(r, (past, past))
        out = R.import_changed_rollouts(self.store, self.cfg, days=7)
        self.assertEqual((out["files_read"], out["outside_window"]), (2, 0))   # * le fil racine change, son sous-agent suit
        self.assertEqual(R.load_state(str(self.home))["seen"], {})

    def test_truncated_compressed_content_is_read_again(self) -> None:
        text = _main().text()
        R.import_rollouts(self.store, self.cfg, [str(self.zst(RolloutBuilder(ROOT), text))])
        short = "".join(text.splitlines(keepends=True)[:5])
        out = R.import_rollouts(self.store, self.cfg, [str(self.zst(RolloutBuilder(ROOT), short))])
        self.assertEqual((out["lines"], out["errors"]), (5, []))
        st = next(iter(R.load_state(str(self.home))["files"].values()))
        self.assertEqual(st["offset"], len(short.encode("utf-8")))

    def test_a_bounded_pass_resumes_in_the_compressed_file(self) -> None:
        text = _main().text()
        z = self.zst(RolloutBuilder(ROOT), text)
        cfg = dict(self.cfg, rollouts={"max_bytes_per_run": 1500, "background_priority": False})
        passes = []
        for _ in range(20):
            out = R.import_changed_rollouts(self.store, cfg)
            if not out["files_read"]:
                break
            passes.append(out["lines"])
        self.assertGreater(len(passes), 2)
        self.assertEqual(sum(passes), len(text.splitlines()))
        st = R.load_state(str(self.home))["files"][RIO.state_key(str(z))]
        self.assertEqual((st["offset"], st["sig"]), (len(text.encode("utf-8")), RIO.signature(str(z))))
        ids = [e["event_id"] for e in self.events()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_moved_rollout_keeps_its_state(self) -> None:
        text = _main().text()
        R.import_rollouts(self.store, self.cfg, [str(self.plain(RolloutBuilder(ROOT), text))])
        other = self.sessions / "2026" / "09" / "20"
        other.mkdir(parents=True)
        (self.day / f"rollout-2026-09-19T10-00-00-{ROOT}.jsonl").unlink()
        moved = self.zst(RolloutBuilder(ROOT), text, day=other)
        out = R.import_changed_rollouts(self.store, self.cfg)
        self.assertEqual((out["moved"], out["lines"]), (1, 0))
        self.assertEqual(list(R.load_state(str(self.home))["files"]), [RIO.state_key(str(moved))])

    def test_inspect_exports_a_compressed_rollout(self) -> None:
        self.zst(_main())
        buf = io.StringIO()
        summary = INS.export_session(self.cfg, str(self.home), ROOT, buf, max_chars=500)
        self.assertEqual([t["thread_id"] for t in summary["threads"]], [ROOT])
        self.assertFalse(summary["threads"][0]["bulk"])
        self.assertIn("cmake --build build", buf.getvalue())

    def test_inspect_exports_what_precedes_the_damage_of_a_compressed_rollout(self) -> None:
        # * Constate le 2026-12-11 : l'erreur de lecture d'un .zst tronque sortait d'`inspect`, sans recap ni fils suivants.
        rnd = random.Random(3)
        b = _main()
        for i in range(400):
            b.turn(f"turn-x{i}", "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz ") for _ in range(300)))
        z = self.zst(b)
        blob = z.read_bytes()
        z.write_bytes(blob[: len(blob) * 2 // 3])
        buf = io.StringIO()
        summary = INS.export_session(self.cfg, str(self.home), ROOT, buf, max_chars=500)
        self.assertEqual([t["thread_id"] for t in summary["threads"]], [ROOT])
        text = buf.getvalue()
        self.assertIn("cmake --build build", text)
        self.assertIn("[endommage]", text)
        self.assertEqual(summary["flags"].get("[endommage]"), 1)
        lines = io.StringIO()
        summary = INS.export_session(self.cfg, str(self.home), ROOT, lines, max_chars=500, fmt="jsonl")
        damaged = [r for r in map(json.loads, lines.getvalue().splitlines()) if r["kind"] == "damaged"]
        self.assertEqual(len(damaged), 1)
        self.assertTrue(damaged[0]["flags"][0].startswith("[endommage]"))
        self.assertEqual(summary["kinds"].get("damaged"), 1)

    def test_health_activity_reads_compressed_rollouts_and_reuses_the_import_state(self) -> None:
        now = datetime.now(timezone.utc)
        day = self.sessions.joinpath(*time.strftime("%Y %m %d", time.localtime()).split())
        day.mkdir(parents=True, exist_ok=True)
        b = RolloutBuilder("01a0eeee-0000-7000-8000-000000000005")
        b.t = now - timedelta(minutes=3)
        p = self.zst(b.meta().turn("turn-a", "En cours."), day=day)
        old = time.time() - 3 * 86400
        os.utime(p, (old, old))
        self.assertGreater(H.client_activity_mtime("codex", self.cfg) or 0, time.time() - 600)
        R.import_rollouts(self.store, self.cfg, [str(p)])
        state = R.load_state(str(self.home))
        with mock.patch.object(RIO, "last_line_ns", side_effect=AssertionError("relu")):
            self.assertGreater(H.client_activity_mtime("codex", self.cfg, state) or 0, time.time() - 600)

    def test_health_skips_compressed_rollouts_that_cannot_be_newer(self) -> None:
        day = self.sessions.joinpath(*time.strftime("%Y %m %d", time.localtime()).split())
        day.mkdir(parents=True, exist_ok=True)
        live = RolloutBuilder("01a0eeee-0000-7000-8000-000000000005")
        live.t = datetime.now(timezone.utc) - timedelta(minutes=3)
        recent = self.zst(live.meta().turn("turn-a", "En cours."), day=day)
        old = self.zst(RolloutBuilder("01a0eeee-0000-7000-8000-000000000006").meta(), day=day)
        past = time.time() - 3 * 86400
        for p in (recent, old):
            os.utime(p, (past, past))
        born = {str(recent): None, str(old): int((time.time() - 86400) * 1e9)}   # * compresse hier : plus ancien
        read: list[str] = []
        real = RIO.last_line_ns

        def spy(path: str) -> int | None:
            read.append(path)
            return real(path)

        with mock.patch.object(RIO, "compressed_at_ns", side_effect=lambda p: born[str(p)]), \
                mock.patch.object(RIO, "last_line_ns", side_effect=spy):
            self.assertGreater(H.client_activity_mtime("codex", self.cfg) or 0, time.time() - 600)
        self.assertEqual(read, [str(recent)])


class CodexExtrasTests(_Base):
    def _import(self, b: RolloutBuilder) -> list[dict[str, Any]]:
        out = R.import_rollouts(self.store, self.cfg, [str(self.plain(b))])
        self.assertEqual(out["errors"], [])
        return self.events()

    @staticmethod
    def _exec_def(extra_tool: str = "") -> dict[str, Any]:
        desc = ("Run code.\n\n### `apply_patch`\nPatch files.\n\n## mcp__codex_app\nCodex app tools.\n\n"
                "### `mcp__codex_app__list_threads`\nList threads.\n\n### `mcp__codex_app__fork_thread`\nFork.\n" + extra_tool +
                "\n## web\nSearch.\n\n## Usage hints\nBe brief.\n")
        return {"type": "custom", "name": "exec", "description": desc, "format": {"type": "grammar", "definition": "start"}}

    def _tools_line(self, b: RolloutBuilder, exec_def: dict[str, Any], with_repl: bool = True) -> None:
        ns = [{"type": "namespace", "name": "functions", "description": "", "tools": [exec_def, {"type": "function", "name": "wait"}]},
              {"type": "namespace", "name": "collaboration", "description": "Agents", "tools": [{"type": "function", "name": "spawn_agent"}]}]
        if with_repl:
            ns.append({"type": "namespace", "name": "mcp__cua_repl", "description": "JS REPL",
                       "tools": [{"type": "function", "name": "js", "description": "Run js", "parameters": {"type": "object"}}]})
        b.add("response_item", {"type": "additional_tools", "id": "at_1", "role": "developer", "tools": ns})

    def test_tool_definitions_become_inventory_markers_only_when_they_change(self) -> None:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Bonjour")
        self._tools_line(b, self._exec_def())
        self._tools_line(b, self._exec_def())                                # * identique : pas de nouveau marqueur
        b.add("event_msg", {"type": "task_started", "turn_id": "turn-2", "model_context_window": 400000})
        self._tools_line(b, self._exec_def("\n### `mcp__codex_app__archive`\nArchive.\n"), with_repl=False)
        evs = [e for e in self._import(b) if e["phase"] == "context_inventory"]
        self.assertEqual(len(evs), 2)
        first, second = (e["session_meta"]["inventory"] for e in evs)
        self.assertEqual((first["kind"], first["source"]), ("tool_definitions", "codex:rollout"))
        self.assertEqual({s: v["tools"] for s, v in first["by_server"].items()}, {"codex_app": 2, "cua_repl": 1})
        self.assertEqual(first["builtin"]["tools"], 3)                       # * exec, wait, spawn_agent
        self.assertEqual(first["total_bytes"], first["builtin"]["bytes"] + sum(v["bytes"] for v in first["by_server"].values()))
        # * espace de noms redeclare : remplace ; mcp__cua_repl, non redeclare, reste dans le contexte
        self.assertEqual({s: v["tools"] for s, v in second["by_server"].items()}, {"codex_app": 3, "cua_repl": 1})
        self.assertNotEqual(first["by_server"]["codex_app"]["tool_names_sha"], second["by_server"]["codex_app"]["tool_names_sha"])
        markers = [m for m in self.view().markers if m.phase == "context_inventory"]
        self.assertEqual(markers[0].meta["inventory"]["by_server"]["cua_repl"]["tools"], 1)
        self.assertNotIn("Codex app tools", json.dumps(evs))                 # * jamais le texte des definitions

    def test_tool_search_output_is_a_deferred_inventory(self) -> None:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Bonjour")
        b.add("response_item", {"type": "tool_search_call", "id": "ts_1", "call_id": "call_ts", "status": "completed",
                                "arguments": {"query": "unreal"}})
        b.usage(3000, 2500, 40)
        b.add("response_item", {"type": "tool_search_output", "call_id": "call_ts", "status": "completed",
                                "tools": [{"type": "namespace", "name": "mcp__unreal", "description": "Editor",
                                           "tools": [{"name": "a"}, {"name": "b"}]}]})
        inv = next(e for e in self._import(b) if e["phase"] == "context_inventory")["session_meta"]["inventory"]
        self.assertEqual((inv["kind"], inv["by_server"]["unreal"]["tools"]), ("deferred_tools", 2))

    def test_inventory_bytes_follow_the_exec_sections(self) -> None:
        entries = INV.codex_entries([{"type": "namespace", "name": "functions", "tools": [self._exec_def()]}])
        self.assertEqual(sorted(entries), ["functions", "functions/exec"])
        inv = INV.summarize("tool_definitions", "codex:rollout", entries.values())
        total = INV.json_bytes({"type": "namespace", "name": "functions"}) + INV.json_bytes(self._exec_def())
        self.assertEqual(inv["total_bytes"], total)
        self.assertGreater(inv["by_server"]["codex_app"]["bytes"], len("### `mcp__codex_app__list_threads`"))

    def test_a_later_tools_line_updates_tools_by_name(self) -> None:
        # * Constate le 2026-12-07 : `functions` redeclare avec le seul `exec` ; `wait` reste disponible.
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Bonjour")
        self._tools_line(b, self._exec_def())
        b.add("response_item", {"type": "additional_tools", "id": "at_2", "role": "developer", "tools": [
            {"type": "namespace", "name": "functions", "description": "",
             "tools": [self._exec_def("\n### `mcp__codex_app__archive`\nArchive.\n")]}]})
        first, second = (e["session_meta"]["inventory"] for e in self._import(b) if e["phase"] == "context_inventory")
        self.assertEqual(second["builtin"]["tools"], first["builtin"]["tools"])          # * exec, wait, spawn_agent
        self.assertEqual({s: v["tools"] for s, v in second["by_server"].items()}, {"codex_app": 3, "cua_repl": 1})

    def test_a_compaction_replaces_the_inventory_with_the_kept_definitions(self) -> None:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Bonjour")
        self._tools_line(b, self._exec_def())
        kept = {"type": "additional_tools", "id": "at_1", "role": "developer", "tools": [
            {"type": "namespace", "name": "functions", "description": "", "tools": [self._exec_def(), {"type": "function", "name": "wait"}]},
            {"type": "namespace", "name": "collaboration", "description": "Agents", "tools": [{"type": "function", "name": "spawn_agent"}]}]}
        b.add("compacted", {"message": "", "window_number": 1, "replacement_history": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Resume"}]}, kept]})
        b.add("compacted", {"message": "", "window_number": 2, "replacement_history": [kept]})        # * inchange : rien
        b.add("compacted", {"message": "", "window_number": 3, "replacement_history": []})            # * rien de garde : rien
        evs = [e for e in self._import(b) if e["phase"] == "context_inventory"]
        self.assertEqual(len(evs), 2)
        after = evs[1]["session_meta"]["inventory"]
        self.assertEqual({s: v["tools"] for s, v in after["by_server"].items()}, {"codex_app": 2})   # * mcp__cua_repl retire
        self.assertEqual(after["builtin"]["tools"], 3)

    def test_mcp_origin_and_cache_write_tokens_are_kept(self) -> None:
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Bonjour")
        item = b.mcp("exec-m", "codex_app", "list_threads", {}, "[]")
        item.update({"pluginId": "codex-app-tools@openai-bundled", "connectorId": "conn_1", "appName": "Codex"})
        b.exec_("call_1", [item])
        b.add("token_usage_record", {"thread_id": ROOT, "response_id": "resp_cw", "usage": {
            "input_tokens": 500, "cached_input_tokens": 100, "cache_write_input_tokens": 300, "output_tokens": 5,
            "reasoning_output_tokens": 0, "total_tokens": 505}})
        evs = self._import(b)
        end = next(e for e in evs if e.get("call_id") == "exec-m" and e["phase"] == "end")
        self.assertEqual({k: end["evidence"].get(k) for k in ("plugin_id", "connector_id", "app_name")},
                         {"plugin_id": "codex-app-tools@openai-bundled", "connector_id": "conn_1", "app_name": "Codex"})
        per = {e["usage"]["response_id"]: e["usage"] for e in evs if (e.get("usage") or {}).get("scope") == "response"}
        self.assertEqual(per["resp_cw"]["cache_write_input_tokens"], 300)
        self.assertIsNone(per[f"resp_{ROOT[-2:]}_1"]["cache_write_input_tokens"])   # * absent du releve : None, pas 0

    def _fork(self, start_ordinal: int | None, parent: str | None = ROOT) -> RolloutBuilder:
        """Fil fourche au format observe : son session_meta a l'ordinal 0, puis (sous-agent) la copie de celui du parent
        a l'ordinal 1, premiere ligne de l'historique rejoue."""
        c = RolloutBuilder(CHILD, parent=ROOT if start_ordinal is not None else None, nickname="Gibbs")
        c.meta()
        lines = [json.loads(x) for x in c.lines]
        if parent:
            lines[0]["payload"]["forked_from_id"] = parent
        if start_ordinal is not None:
            lines[0]["payload"]["subagent_history_start_ordinal"] = start_ordinal
        for i, o in enumerate(lines):
            o["ordinal"] = i
        c.lines, c.ordinal = [json.dumps(o) for o in lines], len(lines) - 1
        return c

    def test_forked_subagent_replayed_history_is_tagged_inherited(self) -> None:
        c = self._fork(start_ordinal=8)                              # * lignes 1 a 7 : historique rejoue du parent
        c.add("event_msg", {"type": "task_started", "turn_id": "parent-turn", "model_context_window": 400000}, ms=0)
        c.add("response_item", {"type": "message", "id": "msg_p", "role": "user",
                                "content": [{"type": "input_text", "text": "Consigne du parent, rejouee dans l'enfant."}]}, ms=0)
        c.add("response_item", {"type": "custom_tool_call", "id": "ctc_p", "status": "completed", "call_id": "call_parent",
                                "name": "exec", "input": "SECRET"}, ms=0)
        c.add("response_item", {"type": "reasoning", "summary": [], "encrypted_content": "gAAAA" + "x" * 50}, ms=0)
        c.usage(9000, 1000, 70)                                      # * releve du parent : hors totaux de l'enfant
        c.add("response_item", {"type": "custom_tool_call_output", "id": "o_p", "call_id": "call_parent",
                                "output": [{"type": "input_text", "text": "sortie du parent"}]}, ms=0)
        self.assertEqual(c.ordinal, 7)
        c.add("event_msg", {"type": "task_started", "turn_id": "turn-c", "model_context_window": 400000})
        c.exec_("call_own", [c.cmd("exec-own", "rg foo Source", "match")], usage=(1500, 1200, 30))
        c.end_turn("turn-c")
        evs = self._import(c)
        inherited = [e for e in evs if e["evidence"].get("inherited_from_parent")]
        own = [e for e in evs if not e["evidence"].get("inherited_from_parent")]
        self.assertTrue(inherited)
        self.assertTrue(all((e["evidence"].get("source") or {}).get("line", 99) <= 8 or e.get("call_id") == "call_parent"
                            for e in inherited))
        self.assertIn("message", {e["phase"] for e in inherited})
        self.assertFalse(any(e.get("call_id") in ("exec-own", "call_own") for e in inherited))
        self.assertTrue(any(e.get("call_id") == "exec-own" for e in own))
        thread = next(e["usage"] for e in evs if (e.get("usage") or {}).get("scope") == "thread")
        self.assertEqual(thread["input_tokens"], 1500 + 1200)        # * le releve rejoue n'est pas compte
        self.assertEqual(thread["inherited"], {"lines": 7, "usage_records": 1})
        obs = next(e["usage"] for e in evs if e.get("call_id") == "exec-own" and (e.get("usage") or {}).get("scope") == "call")
        self.assertEqual(obs["emitter_request_id"], f"resp_{CHILD[-2:]}_2")   # * emis par la reponse de l'enfant
        resp = [e for e in evs if (e.get("usage") or {}).get("scope") == "response"]
        self.assertTrue(resp and all(not e["evidence"].get("inherited_from_parent") for e in resp))
        # * la sortie rejouee a ete consommee par le parent : la premiere reponse de l'enfant ne la consomme pas
        self.assertEqual([e["usage"]["consumed_outputs"] for e in resp], [0, 1])
        self.assertFalse(any(e.get("call_id") == "call_parent" and (e.get("usage") or {}).get("scope") == "call" for e in evs))
        st = next(iter(R.load_state(str(self.home))["files"].values()))
        self.assertEqual((st["done_execs"], st["meta"]["fork"]["forked_from_id"]), ({}, ROOT))

    def test_user_fork_without_ordinal_tags_the_replay_burst_only(self) -> None:
        c = self._fork(start_ordinal=None)
        for i in range(4):
            c.add("response_item", {"type": "message", "id": f"m{i}", "role": "assistant",
                                    "content": [{"type": "output_text", "text": f"Reponse rejouee numero {i} du fil parent."}]}, ms=1)
        c.add("response_item", {"type": "message", "id": "own", "role": "user",
                                "content": [{"type": "input_text", "text": "Nouvelle question de l'utilisateur apres la fourche."}]},
              ms=5000)
        msgs = {e["session_meta"].get("message_id"): bool(e["evidence"].get("inherited_from_parent"))
                for e in self._import(c) if e["phase"] == "message"}
        self.assertEqual(msgs, {"m0": True, "m1": True, "m2": True, "m3": True, "own": False})

    def test_history_ordinal_without_a_parent_is_not_inherited(self) -> None:
        c = self._fork(start_ordinal=50, parent=None)                # * guardian_review : ordinal, aucun parent
        c.add("response_item", {"type": "message", "id": "g1", "role": "user",
                                "content": [{"type": "input_text", "text": "Relis ce correctif et dis si on peut le livrer."}]})
        self.assertFalse(any(e["evidence"].get("inherited_from_parent") for e in self._import(c)))


if __name__ == "__main__":
    unittest.main()
