"""Lignes de `agentwatch sessions` (`index/session-rows.json`) : signature des fichiers de la session.

# * Relecture du 2026-12-12 : un `reimport` qui corrige un statut (meme evenement, meme nombre, memes heures) laissait
#   la ligne valable, et `sessions` (comme le filtre `--project`) gardait l'ancien compte d'erreurs pour de bon.
"""

from __future__ import annotations

import json
import os
from typing import Any
from unittest import mock

from agentwatch.collector import rollouts as R
from agentwatch.collector import session_index as SI
from agentwatch.collector.store import session_key
from agentwatch.core import session as CS
from agentwatch.reports import derived_cache as DC
from tests.test_derived_cache import _Store
from tests.test_reimport import ROOT, RolloutBuilder, _CodexHome


# ---------------------------------------------------------------------------------------------- signature des fichiers
class RowsFollowFilesTests(_Store):
    def rows_doc(self) -> dict[str, Any]:
        return json.loads((self.home / "index" / "session-rows.json").read_text(encoding="utf-8"))

    def test_rows_follow_the_session_files(self) -> None:
        # * Meme resume (nombre d'evenements, heures), autres fichiers : ce que laisse un `reimport` qui corrige un statut.
        self.store().compact_session("claude-code", "p1s1")
        ref = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
        summary = SI.store_summaries(str(self.home))[("claude-code", "p1s1")]
        doc = self.rows_doc()
        stale = doc["rows"]["claude-code/p1s1"]["row"]
        stale.update(errors=99, project_dir=r"C:\ailleurs")
        (self.home / "index" / "session-rows.json").write_text(json.dumps(doc), encoding="utf-8")
        seg = next((self.home / "segments" / "claude-code" / "p1s1").glob("segment-*.jsonl"))
        os.replace(seg, seg.with_name(f"segment-{1:020d}-{os.getpid()}.jsonl"))
        same = SI.store_summaries(str(self.home))[("claude-code", "p1s1")]
        self.assertEqual([same[k] for k in ("count", "first_ns", "last_ns", "import_last_ns")],
                         [summary[k] for k in ("count", "first_ns", "last_ns", "import_last_ns")])
        rows = DC.cached_rows(str(self.home), SI.store_summaries(str(self.home)), self.cfg)
        self.assertNotIn(("claude-code", "p1s1"), rows)          # * avant : ligne perimee servie au filtre --project
        self.assertEqual(len(rows), 4)
        with self.loads() as seen:
            got = {r["session_key"]: r for r in CS.list_sessions(self.store(), self.cfg)}
        self.assertEqual(got, ref)                                # * avant : 99 erreurs, projet C:\ailleurs
        self.assertEqual(set(seen), {("claude-code", "p1s1")})    # * les autres restent servies par le cache
        with self.loads() as seen:
            CS.list_sessions(self.store(), self.cfg)
        self.assertEqual(len(seen), 0)
        self.assertEqual(len(DC.cached_rows(str(self.home), SI.store_summaries(str(self.home)), self.cfg)), 5)

    def test_cached_rows_and_list_sessions_share_one_signature(self) -> None:
        CS.list_sessions(self.store(), self.cfg)
        summaries = SI.store_summaries(str(self.home))
        for name, hit in self.rows_doc()["rows"].items():
            client, _, skey = name.partition("/")
            self.assertEqual(hit["sig"], DC.current_row_sig(str(self.home), client, skey, summaries[(client, skey)]))


class ReimportRowsTests(_CodexHome):
    def test_sessions_shows_the_status_fixed_by_reimport(self) -> None:
        # * Lecture de la version 1.0.0 : erreur de fonction lue comme un succes, meme identifiant d'evenement que la
        #   lecture corrigee. `reimport` corrige le statut sans changer ni le nombre d'evenements ni les heures.
        b = RolloutBuilder(ROOT).meta().turn("turn-1", "Lancer.")
        b.fn("call_fn", None, "view_image", {"path": "x.png"}, '{"error": "not found"}')
        b.end_turn("turn-1")
        paths = [self.write(b)]
        with mock.patch.object(R, "_function_error", lambda text, tool: (None, None)):
            self.assertEqual(R.import_rollouts(self.store, self.cfg, paths)["errors"], [])
        self.strip_readers()
        skey = session_key(ROOT)

        def rows() -> dict[str, tuple[int, int]]:
            code, out, _err = self.main("sessions", "--json")
            self.assertEqual(code, 0)
            return {r["session_key"]: (r["calls"], r["errors"]) for r in json.loads(out)}
        self.assertEqual(rows(), {skey: (1, 0)})
        before = SI.store_summaries(str(self.home))[("codex", skey)]
        code, _out, _err = self.main("reimport")
        self.assertEqual(code, 0)
        after = SI.store_summaries(str(self.home))[("codex", skey)]
        self.assertEqual([after[k] for k in ("count", "first_ns", "last_ns")],
                         [before[k] for k in ("count", "first_ns", "last_ns")])
        self.assertEqual(rows(), {skey: (1, 1)})                  # * avant : (1, 0) jusqu'au prochain changement de code
        cached = DC.cached_rows(str(self.home), SI.store_summaries(str(self.home)), self.cfg)
        self.assertEqual(cached[("codex", skey)]["errors"], 1)
        (self.home / "index" / "session-rows.json").unlink()
        self.assertEqual(rows(), {skey: (1, 1)})
