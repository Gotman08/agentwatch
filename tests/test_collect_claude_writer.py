"""Ecriture des evenements importes des transcripts (`transcripts._Writer`) : lignes encodees des l'ajout, lot borne en
evenements et en octets, segment ecrit ligne a ligne ; contenu identique a `EventStore.write_import_events`.

# * Constate le 2026-12-11 sur la session 430e9532 (305 sous-agents, 54 187 evenements) : pic de memoire de l'import
#   204 Mo, fixe par 19 848 evenements gardes en dicts puis joints ; 67 Mo en gardant les lignes, segments concatenes
#   identiques octet pour octet.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch.collector import session_index as SI
from agentwatch.collector import transcripts as T
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import schema as S

SID = "5e55a000-0000-4000-8000-0000000000aa"


def _event(i: int, size: int = 10) -> dict[str, Any]:
    ev = S.empty_event()
    ev.update({"event_id": f"e{i:05d}", "source": S.SOURCE_IMPORT, "client": "claude-code", "session_id": SID,
               "phase": S.PHASE_MESSAGE, "received_time_ns": 1_796_000_000_000_000_000 + i * 1_000_000,
               "received_time": S.now_iso(1_796_000_000 + i / 1000),
               "session_meta": {"role": "user", "chars": size, "note": "x" * size}})
    ev["evidence"]["import_source"] = "claude:transcript"
    return ev


class _Store(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def store(self, name: str) -> EventStore:
        home = Path(self.tmp.name) / name
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"max_event_bytes": 4096}), encoding="utf-8")
        return EventStore(home, load_config(home))

    @staticmethod
    def segments(store: EventStore) -> list[bytes]:
        d = os.path.join(store.segments_s, "claude-code", SID)
        return [Path(d, n).read_bytes() for n in sorted(os.listdir(d)) if n.startswith("segment-")]

    @staticmethod
    def drops(store: EventStore) -> list[dict[str, Any]]:
        d = Path(store.home_s) / "diagnostics"
        return [{k: v for k, v in json.loads(p.read_text()).items() if k != "time_ns"} for p in sorted(d.glob("*-drop.json"))]


class Writer(_Store):
    def batch(self) -> list[dict[str, Any]]:
        evs = [_event(i) for i in range(40)]
        evs[7] = _event(7, size=6000)          # * reduit sous la borne (session_meta remplace)
        evs[9]["params"] = {"p": "y" * 9000}     # * reduit : parametres ecartes
        evs[11] = _event(11, size=6000)
        evs[11]["evidence"]["source"] = {"file": "z" * 9000}     # * encore trop gros une fois reduit : ecarte
        return evs

    def test_same_bytes_and_index_as_write_import_events_split_on_a_byte_budget(self) -> None:
        ref = self.store("ref")
        res = ref.write_import_events("claude-code", SID, self.batch(), T.SEGMENT_SUFFIX)
        new = self.store("new")
        with mock.patch.object(T, "FLUSH_BYTES", 2000):
            w = T._Writer(new, SID, set())
            for i in range(0, 40, 5):
                w.add(self.batch()[i:i + 5])
                self.assertTrue(all(isinstance(x, bytes) for x in w.lines), "le lot garde des lignes, pas des dicts")
                self.assertLess(w.nbytes, 2000 + 5 * 4096)
            w.flush()
        self.assertGreater(len(self.segments(new)), 1, "lot borne en octets")
        self.assertEqual(b"".join(self.segments(new)), b"".join(self.segments(ref)), "memes lignes, meme ordre")
        self.assertEqual((w.stats["written"], w.stats["reduced"], w.stats["dropped"]),
                         (res["written"], res["reduced"], res["dropped"]))
        self.assertEqual((res["reduced"], res["dropped"]), (2, 1))
        self.assertEqual(self.drops(new), self.drops(ref))

        def total(store: EventStore) -> dict[str, Any]:
            d = os.path.join(store.segments_s, "claude-code", SID)
            out = SI.empty()
            for e in json.loads(Path(d, SI.INDEX_NAME).read_text())["segments"].values():
                out = SI.merge(out, e)
            return out
        self.assertEqual(total(new), total(ref), "resume des heures de session identique")

    def test_count_threshold_and_known_ids_are_unchanged(self) -> None:
        st = self.store("count")
        with mock.patch.object(T, "FLUSH_EVENTS", 10):
            w = T._Writer(st, SID, {"e00003"})
            w.add([_event(i) for i in range(12)])          # * 11 nouveaux : un segment des la fin de l'ajout
            self.assertEqual(len(self.segments(st)), 1)
            w.add([_event(3), _event(20)])
            w.flush()
        self.assertEqual((w.stats["skipped"], w.stats["written"]), (2, 12))
        self.assertEqual(len(self.segments(st)), 2)

    def test_batch_of_dropped_events_only_writes_the_diagnostic(self) -> None:
        st = self.store("drop")
        big = _event(1, size=6000)
        big["evidence"]["source"] = {"file": "z" * 9000}
        w = T._Writer(st, SID)
        w.add([big])
        w.flush()
        self.assertEqual(w.stats["dropped"], 1)
        self.assertFalse(os.path.isdir(os.path.join(st.segments_s, "claude-code", SID)), "aucun segment vide")
        self.assertEqual([d["count"] for d in self.drops(st)], [1])


if __name__ == "__main__":
    unittest.main()
