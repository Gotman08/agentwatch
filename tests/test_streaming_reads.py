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


if __name__ == "__main__":
    unittest.main()
