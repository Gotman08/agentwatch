"""Memoire et relectures : fusion des segments en flux, lecture des segments par paquets, sources relues dans l'ordre
du fichier.

# * Constate le 2026-12-11 sur les donnees reelles : la fusion des segments d'import gardait toutes les lignes puis leur
#   copie jointe (300 Mo de pointe pour un rollout Codex de 647 Mo importe en 41 tranches) ; un json.loads par ligne
#   donnait a chaque evenement ses propres cles (118 Mo de JSONL -> ~500 Mo d'objets) ; les sources d'appels relues
#   dans l'ordre des appels redecompressaient un rollout .jsonl.zst a chaque retour en arriere (42 s au lieu de 5 s).
#   Cas SYNTHETIQUES reproduisant ces trois situations ; les sorties doivent rester exactement les memes.
"""

from __future__ import annotations

import json
import os
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch.collector import privacy as P
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector import session_index as SI
from agentwatch.collector import store as ST
from agentwatch.collector.store import EventStore, event_origin
from agentwatch.config import load_config
from agentwatch.core import intent as I
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call
from agentwatch.reports import stats as STATS

SID = "fusion"


def _event(eid: Any, ns: int, origin: str = "codex:rollout", **extra: Any) -> bytes:
    ev = {"event_id": eid, "source": S.SOURCE_IMPORT, "received_time_ns": ns, "evidence": {"import_source": origin},
          "params": {"texte": "été → ok"}, **extra}
    return json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _reference_merge(paths: list[str]) -> tuple[bytes, dict[str, Any]]:
    """La fusion d'avant, entierement en memoire : contenu et resume d'index attendus."""
    seen: set[Any] = set()
    lines: list[bytes] = []
    times = SI.empty()
    for p in paths:
        with open(p, "rb") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or ev.get("event_id") in seen:
                    continue
                seen.add(ev.get("event_id"))
                lines.append(line)
                SI.add(times, ev.get("received_time_ns"), event_origin(ev))
    return b"\n".join(lines) + b"\n", times


class MergeStreamingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = EventStore(self.home, {})
        self.seg_dir = self.home / "segments" / "codex" / SID
        self.seg_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _segment(self, i: int, lines: list[bytes]) -> str:
        p = self.seg_dir / f"segment-{1_000_000 + i:020d}-1-rollout.jsonl"
        p.write_bytes(b"".join(line + b"\n" for line in lines))
        return str(p)

    def _left(self) -> list[str]:
        return sorted(os.listdir(self.seg_dir))

    def test_merged_segment_is_byte_identical_to_the_in_memory_merge(self) -> None:
        paths = [
            self._segment(0, [_event("e1", 10), _event("e2", 20), b"", b"  " + _event("e3", 5, "claude:transcript") + b"  \r"]),
            self._segment(1, [_event("e2", 99), b"{pas du json", b"[1,2]", b"17", _event(None, 30), _event(None, 31)]),
            self._segment(2, [_event("e4", 0), _event("e5", 40, "import"), _event("e1", 1)]),
            self._segment(3, [_event("e6", 50, received_time="x"), b"\t", _event("e7", 60)]),
        ]
        expected, times = _reference_merge(paths)
        self.assertEqual(self.store.merge_import_segments("codex", SID, "-rollout", max_segments=3), 4)
        left = [n for n in self._left() if n != "_index.json"]
        self.assertEqual(len(left), 1)
        self.assertEqual((self.seg_dir / left[0]).read_bytes(), expected)
        index = json.loads((self.seg_dir / "_index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["segments"], {left[0]: {"size": len(expected), **times}})
        self.assertEqual(index["segments"][left[0]]["count"], 8)            # * doublons et lignes invalides ecartes

    def test_merge_without_any_kept_line_writes_the_same_single_newline(self) -> None:
        paths = [self._segment(i, [b"{casse", b"[]"]) for i in range(3)]
        expected, _ = _reference_merge(paths)
        self.assertEqual(expected, b"\n")
        self.assertEqual(self.store.merge_import_segments("codex", SID, "-rollout", max_segments=2), 3)
        left = [n for n in self._left() if n != "_index.json"]
        self.assertEqual([(self.seg_dir / n).read_bytes() for n in left], [b"\n"])

    def test_unreadable_source_merges_nothing_and_leaves_no_temporary_file(self) -> None:
        for i in range(3):
            self._segment(i, [_event(f"e{i}", i + 1)])
        (self.seg_dir / f"segment-{1_000_009:020d}-1-rollout.jsonl").mkdir()      # * illisible comme un fichier
        before = self._left()
        self.assertEqual(self.store.merge_import_segments("codex", SID, "-rollout", max_segments=2), 0)
        self.assertEqual(self._left(), before)

    def test_write_failure_propagates_and_keeps_the_sources(self) -> None:
        for i in range(3):
            self._segment(i, [_event(f"e{i}", i + 1)])
        before = self._left()
        with mock.patch.object(ST.os, "replace", side_effect=OSError(28, "disque plein")):
            with self.assertRaises(OSError):
                self.store.merge_import_segments("codex", SID, "-rollout", max_segments=2)
        self.assertEqual(self._left(), before)                              # * aucun fichier temporaire laisse

    def test_temporary_file_of_an_interrupted_merge_is_removed_once_stale(self) -> None:
        for i in range(2):
            self._segment(i, [_event(f"e{i}", i + 1)])
        stale = self.seg_dir / "segment-merge-111-abcdef-rollout.jsonl.tmp"
        fresh = self.seg_dir / "segment-merge-222-abcdef-rollout.jsonl.tmp"
        stale.write_bytes(b"x" * 100)
        fresh.write_bytes(b"y" * 100)                               # * fusion peut-etre en cours dans un autre processus
        old = os.path.getmtime(stale) - 2 * 3600
        os.utime(stale, (old, old))
        self.assertEqual(self.store.merge_import_segments("codex", SID, "-rollout", max_segments=30), 0)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        events, warnings = self.store.read_session_events("codex", SID)   # * jamais lu comme un segment
        self.assertEqual(([e["event_id"] for e in events], warnings), (["e0", "e1"], []))

    def test_merge_memory_does_not_grow_with_the_merged_size(self) -> None:
        pad = "x" * 900
        total = 0
        for i in range(40):
            total += os.path.getsize(self._segment(i, [_event(f"e{i}-{j}", j + 1, extra=pad) for j in range(150)]))
        tracemalloc.start()
        try:
            merged = self.store.merge_import_segments("codex", SID, "-rollout", max_segments=30)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(merged, 40)
        # * Avant : toutes les lignes puis leur copie jointe, plus de deux fois la taille fusionnee (~5,6 Mo ici).
        self.assertLess(peak, total // 2, f"pic {peak} octets pour {total} octets fusionnes")


def _per_line(path: Path) -> tuple[list[Any], list[str]]:
    """Lecture d'avant : un json.loads par ligne."""
    events: list[Any] = []
    warnings: list[str] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except ValueError:
                warnings.append(f"{path.name}:{lineno}: ligne JSON invalide ignoree")
    return events, warnings


class ChunkedReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = EventStore(self.home, {})
        self.seg_dir = self.home / "segments" / "claude-code" / "s"
        self.seg_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, lines: list[str]) -> Path:
        p = self.seg_dir / "segment-00000000000000000001-1.jsonl"
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def test_chunked_decoding_matches_line_by_line(self) -> None:
        good = [json.dumps({"event_id": f"e{i}", "n": i, "t": "é→"}, ensure_ascii=False) for i in range(700)]
        lines = list(good)
        # * Lignes corrompues dans certains paquets seulement : les autres restent decodes d'un bloc.
        lines[3] = '{"event_id":"a"},{"event_id":"b"}'           # * virgule de premier niveau : pas deux evenements
        lines[10] = '{"event_id":"tronque","texte":"debut sans fin'  # * chaine ouverte : ne deborde pas
        lines[11] = ""
        lines[12] = "   " + good[12] + "\t"
        lines[300] = "17"
        lines[301] = '"texte"'
        lines[302] = "[1, 2]"
        lines[303] = "﻿" + good[303]
        lines[600] = "{pas du json"
        lines[650] = '{"a": NaN}'
        p = self._write(lines)
        events, warnings = self.store.read_session_events("claude-code", "s")
        ref_events, ref_warnings = _per_line(p)
        self.assertEqual(events, ref_events)
        self.assertEqual(warnings, ref_warnings)
        self.assertEqual(len(warnings), 4)
        self.assertNotIn({"event_id": "a"}, events)

    def test_keys_are_shared_between_events_of_a_segment(self) -> None:
        self._write([json.dumps({"event_id": f"e{i}", "params": {"command": "ls"}}) for i in range(10)])
        events, _ = self.store.read_session_events("claude-code", "s")
        first, second = (list(e) for e in events[:2])
        # * Une seule chaine par cle (avant : une par evenement, d'ou ~500 Mo d'objets pour 118 Mo de JSONL).
        self.assertIs(first[0], second[0])
        self.assertIs(next(iter(events[0]["params"])), next(iter(events[9]["params"])))

    def test_lines_read_before_a_read_error_are_kept_with_their_warnings(self) -> None:
        lines = [json.dumps({"event_id": "e1"}), "{casse", json.dumps({"event_id": "e2"})]
        p = self._write(lines)

        class Failing:
            def __enter__(self) -> "Failing":
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

            def __iter__(self) -> Any:
                yield from (line + "\n" for line in lines)
                raise OSError(5, "erreur d'entree-sortie")

        with mock.patch.object(Path, "open", return_value=Failing()):
            events, warnings = self.store.read_session_events("claude-code", "s")
        self.assertEqual([e["event_id"] for e in events], ["e1", "e2"])
        self.assertEqual(warnings, [f"{p.name}:2: ligne JSON invalide ignoree",
                                    f"{p.name}: lecture impossible ([Errno 5] erreur d'entree-sortie)"])


THREAD = "01a0cccc-0000-7000-8000-000000000003"
ROLLOUT = f"rollout-2026-09-19T10-00-00-{THREAD}.jsonl"


class SourceReadOrderTests(unittest.TestCase):
    """Sources relues dans l'ordre du fichier : un rollout compresse n'est decompresse qu'une fois."""

    OUTPUTS = ["rg: a.txt: No such file or directory (os error 2)", "aucune ligne", "rg: b.txt: No such file or directory",
               "toujours rien", "fatal: not a git repository", "rien"]
    CALL_ORDER = [5, 1, 3, 0, 4, 2]           # * appels fermes dans le desordre du rollout (appels paralleles)

    def setUp(self) -> None:
        try:
            import zstandard   # type: ignore[import-not-found]
        except ImportError:
            raise unittest.SkipTest("zstandard absent : aucun rollout compresse a ecrire") from None
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        home, sessions = root / "home", root / "sessions"
        day = sessions / "2026" / "09" / "19"
        day.mkdir(parents=True)
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(sessions)}}), encoding="utf-8")
        P.ensure_key(home)
        self.cfg = load_config(home)
        lines = [json.dumps({"timestamp": "2026-09-19T10:00:00.000Z", "payload": {"output": out}}).encode() + b"\n"
                 for out in self.OUTPUTS]
        self.offsets = [sum(len(x) for x in lines[:i]) for i in range(len(lines))]
        (day / (ROLLOUT + ".zst")).write_bytes(zstandard.ZstdCompressor().compress(b"".join(lines)))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _calls(self, summary: str) -> list[Call]:
        return [Call(key=f"k{i}", client="codex", session_id=THREAD, seq=n, category=S.CAT_SHELL, status=S.STATUS_ERROR,
                     exit_code=1, error_summary=summary, params={"shell_heads": ["rg"], "command": "rg motif"},
                     evidence={"source_end": {"file": ROLLOUT, "offset": self.offsets[i], "line": i + 1}})
                for n, i in enumerate(self.CALL_ORDER)]

    def _opens(self) -> Any:
        return mock.patch.object(RIO, "open_rollout", wraps=RIO.open_rollout)

    def test_error_causes_are_read_in_file_order_and_returned_in_call_order(self) -> None:
        calls = self._calls("x")
        with self._opens() as opened:
            out = STATS._recover_from_source(self.cfg, calls)
        self.assertEqual(opened.call_count, 1)                      # * avant : une decompression par retour en arriere
        self.assertEqual(list(out), ["k0", "k4", "k2"])             # * ordre des appels, comme avant
        self.assertEqual([out[k]["kind"] for k in out], ["rg", "git", "rg"])
        self.assertEqual(out["k0"]["detail_source"], f"debut de la sortie relu dans {ROLLOUT}:1")

    def test_error_cause_lookups_are_still_chosen_in_call_order(self) -> None:
        with mock.patch.object(STATS, "MAX_SOURCE_LOOKUPS", 2):
            out = STATS._recover_from_source(self.cfg, self._calls("x"))
        self.assertEqual(list(out), [])                             # * appels relus : sources 5 et 1, sans erreur reconnue

    def test_exit_statuses_read_sources_in_file_order_with_the_same_decisions(self) -> None:
        calls = self._calls("a" * 400)                              # * resume tronque : la source est relue
        with self._opens() as opened:
            I.reinterpret_exit_status(calls, self.cfg)
        self.assertEqual(opened.call_count, 1)
        got = {c.key: (c.status, c.evidence.get("status_basis")) for c in calls}
        found, fine = ("error", "error_found_in_source"), ("success", "reinterpreted_exit_code")
        self.assertEqual(got, {"k0": found, "k1": fine, "k2": found, "k3": fine, "k4": found, "k5": fine})

    def test_exit_status_lookups_are_still_chosen_in_call_order(self) -> None:
        calls = self._calls("a" * 400)
        with mock.patch.object(I, "MAX_SOURCE_LOOKUPS", 2):
            I.reinterpret_exit_status(calls, self.cfg)
        got = {c.key: c.evidence.get("status_basis") for c in calls}
        # * Les deux premiers appels (sources 5 et 1) sont relus ; les autres restent indetermines (sortie tronquee).
        self.assertEqual(got, {"k5": "reinterpreted_exit_code", "k1": "reinterpreted_exit_code",
                               "k3": "undetermined_truncated_output", "k0": "undetermined_truncated_output",
                               "k4": "undetermined_truncated_output", "k2": "undetermined_truncated_output"})

    def test_unusable_sources_sort_last_without_error(self) -> None:
        self.assertLess(I.source_read_order({"file": "a", "offset": 9}), I.source_read_order(None))
        self.assertLess(I.source_read_order({"file": "a", "offset": 9}), I.source_read_order({"file": "a", "offset": "9"}))
        self.assertLess(I.source_read_order({"file": "a", "offset": 9}), I.source_read_order({"file": "b", "offset": 0}))


if __name__ == "__main__":
    unittest.main()
