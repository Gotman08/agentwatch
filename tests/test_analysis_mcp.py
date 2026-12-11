"""Serveurs MCP : lignes par session et fusion (reports/mcp_report.py), detecteur H (detectors/mcp_usage.py), gains
estimes des signalements H (reports/savings.py), section du rapport, rapport `agentwatch mcp` et motifs recurrents.

Donnees synthetiques uniquement.
"""

from __future__ import annotations

import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from agentwatch import CLIENT_CODEX
from agentwatch.collector import inventory as INV
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import build_session
from agentwatch.detectors import _REGISTRY, run_detectors
from agentwatch.detectors import mcp_usage as MU
from agentwatch.detectors.base import Finding
from agentwatch.reports import mcp_report as MR
from agentwatch.reports import savings as SV
from agentwatch.reports.context import attribute_added
from agentwatch.reports.json_report import build_report
from agentwatch.reports.markdown import render_markdown
from agentwatch.reports.stats import compute_stats, coverage_matrix
from agentwatch.reports.trends import RULE_LETTERS, pattern_key
from tests.test_analysis_savings import MODEL, _responses, s
from tests.test_analysis_tokens import _alloc, _ev, _resp

SRV = "srv"
DIRECT = "matching_function_call_id"


def _mcp(cid: str, t0: float, t1: float, tool: str = "get", server: str = SRV, status: str = S.STATUS_SUCCESS,
         evidence: dict[str, Any] | None = None, usage: dict[str, Any] | None = None, emitter: str | None = None,
         params: dict[str, Any] | None = None, target: str | None = None, duration: bool = True,
         **end: Any) -> list[dict[str, Any]]:
    """Appel MCP (debut, fin) ; `emitter` seul donne une part d'appel reduite a sa requete emettrice."""
    common: dict[str, Any] = {"call_id": cid, "tool_name": f"mcp__{server}__{tool}", "tool_category": S.CAT_MCP,
                              "mcp_server": server, "mcp_tool": tool}
    if params is not None:
        common["params"] = params
    if target is not None:
        common["target"], common["target_kind"] = target, "path"
    if usage is None and emitter:
        usage = {"scope": "call", "source": "codex:rollout", "emitter_request_id": emitter}
    if usage is not None:
        end["usage"] = usage
    if evidence:
        end["evidence"] = evidence
    if duration:
        end["duration_ms"] = round((t1 - t0) * 1000)
    return [_ev(S.PHASE_START, s(t0), client=CLIENT_CODEX, **common),
            _ev(S.PHASE_END, s(t1), client=CLIENT_CODEX, status=status, **common, **end)]


def _other(cid: str, t0: float, t1: float, emitter: str | None = None) -> list[dict[str, Any]]:
    """Appel shell (pas MCP), emis par `emitter`."""
    common = {"call_id": cid, "tool_name": "exec_command", "tool_category": S.CAT_SHELL, "params": {"command": "ls"}}
    end: dict[str, Any] = {"status": S.STATUS_SUCCESS}
    if emitter:
        end["usage"] = {"scope": "call", "source": "codex:rollout", "emitter_request_id": emitter}
    return [_ev(S.PHASE_START, s(t0), client=CLIENT_CODEX, **common), _ev(S.PHASE_END, s(t1), client=CLIENT_CODEX, **common, **end)]


def _start(*parts: list[dict[str, Any]], sid: str = "s1") -> list[dict[str, Any]]:
    ev = [_ev(S.PHASE_SESSION_START, s(0), client=CLIENT_CODEX, session_meta={"model": MODEL})]
    for p in parts:
        ev += p
    for e in ev:
        e["session_id"] = sid
    return ev


def _inventory(by_server: dict[str, tuple[int, int]], t: float = 0.5) -> list[dict[str, Any]]:
    inv = {"kind": "tool_definitions", "source": "codex:rollout", "total_bytes": sum(b for _t, b in by_server.values()),
           "builtin": {"tools": 4, "bytes": 2000},
           "by_server": {k: {"tools": n, "bytes": b, "tool_names_sha": "0123456789abcdef"} for k, (n, b) in by_server.items()}}
    return [_ev(S.PHASE_CONTEXT_INVENTORY, s(t), client=CLIENT_CODEX, session_meta={"inventory": inv})]


def _inv(kind: str, by_server: dict[str, tuple[int, int]], t: float, source: str = "claude:transcript") -> list[dict[str, Any]]:
    """Inventaire d'une autre nature (`mcp_instructions`, `deferred_tools`), sans outils integres."""
    inv = {"kind": kind, "source": source, "total_bytes": sum(b for _t, b in by_server.values()),
           "builtin": {"tools": 0, "bytes": 0},
           "by_server": {k: {"tools": n, "bytes": b, "tool_names_sha": "0123456789abcdef"} for k, (n, b) in by_server.items()}}
    return [_ev(S.PHASE_CONTEXT_INVENTORY, s(t), client=CLIENT_CODEX, session_meta={"inventory": inv})]


def _codex_responses(n: int = 4) -> list[dict[str, Any]]:
    return [_resp(None, i, s(1 + 2 * i), 10000 + 1000 * i, 9000 + 900 * i, None, 100, MODEL, client=CLIENT_CODEX,
                  source="codex:rollout") for i in range(n)]


def _row(rows: list[dict[str, Any]], server: str, tool: str) -> dict[str, Any]:
    return next(r for r in rows if r["server"] == server and r["tool"] == tool)


def _ascii(text: str) -> bool:
    return all(ord(ch) < 128 for ch in text)


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def view(self, *parts: list[dict[str, Any]], sid: str = "s1", cfg: dict[str, Any] | None = None):
        v = build_session(_start(*parts, sid=sid), cfg or self.cfg)
        self.k = {c.call_id: c for c in v.calls}
        return v

    def detect(self, v, cfg: dict[str, Any] | None = None, kind: str | None = None) -> list[Finding]:
        found = MU.detect(v, cfg or self.cfg)
        return [f for f in found if kind is None or f.kind == kind]


# ---------------------------------------------------------------------------------------------- durees
class HistogramTests(unittest.TestCase):
    def test_summary_is_exact(self) -> None:
        d = MR.duration_summary([100 * i for i in range(20, 0, -1)])
        self.assertEqual((d["count"], d["sum_ms"], d["min_ms"], d["max_ms"]), (20, 21000, 100, 2000))
        self.assertEqual(d["median_ms"], 1050)
        self.assertEqual(d["p95_ms"], 1900)            # * rang ceil(0,95 x 20) = 19
        self.assertEqual(sum(n for _k, n in d["hist"]), 20)
        self.assertEqual(d["basis"], "exact")

    def test_empty_summary(self) -> None:
        d = MR.duration_summary([])
        self.assertEqual(d["count"], 0)
        self.assertIsNone(d["median_ms"])
        self.assertEqual(MR.merge_durations([None, {}, d])["count"], 0)

    def test_buckets(self) -> None:
        self.assertEqual(MR._bucket(0.4), 0)
        self.assertEqual(MR._bucket(1), 1)
        self.assertEqual(MR._bucket(10), 11)
        self.assertEqual(MR._bucket(1e12), MR.HIST_TOP)
        self.assertLess(MR._bucket_mid(11) / 10, 10 ** 0.05 + 1e-9)

    def test_single_part_keeps_exact_values(self) -> None:
        d = MR.duration_summary([5, 7, 9])
        self.assertEqual(MR.merge_durations([None, d]), d)

    def test_merged_quantiles_stay_within_the_documented_error(self) -> None:
        rng = random.Random(7)
        parts = [[10 ** rng.uniform(0, 5) for _ in range(n)] for n in (40, 300, 1)]
        merged = MR.merge_durations([MR.duration_summary(p) for p in parts])
        exact = MR.duration_summary([x for p in parts for x in p])
        self.assertEqual(merged["basis"], "histogram")
        for k in ("count", "min_ms", "max_ms"):
            self.assertEqual(merged[k], exact[k], k)
        self.assertLessEqual(abs(merged["sum_ms"] - exact["sum_ms"]), len(parts))      # * sommes arrondies par partie
        for k in ("median_ms", "p95_ms"):
            self.assertLessEqual(abs(merged[k] / exact[k] - 1), 0.123, k)
        self.assertEqual(sum(n for _k, n in merged["hist"]), 341)


# ---------------------------------------------------------------------------------------------- lignes d'une session
class SessionRowTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.v = self.view(
            _mcp("g1", 1.0, 2.0, evidence={"call_identity_basis": DIRECT, "read_only_hint": True, "text_chars": 4000,
                                            "image_parts": 1}, output_size_bytes=50000),
            _mcp("g2", 3.0, 3.2, status=S.STATUS_ERROR, error_signature="invalid params: missing required field id",
                 evidence={"call_identity_basis": "standalone_item_id", "read_only_hint": True}),
            _mcp("g3", 4.0, 4.3, error_signature="job not found", output_size_bytes=800,
                 evidence={"call_identity_basis": DIRECT, "read_only_hint": False, "error_hint": "error"}),
            _mcp("g4", 5.0, 10.0, output_size_bytes=120000, evidence={"call_identity_basis": MU.IN_SCRIPT}),
            _mcp("p1", 11.0, 11.5, tool="put"))
        self.rows = MR.mcp_session_stats(self.v, self.cfg)

    def test_errors_identity_and_hints(self) -> None:
        r = _row(self.rows, SRV, "get")
        self.assertEqual((r["calls"], r["hard_errors"], r["soft_errors"], r["validation_errors"]), (4, 1, 1, 1))
        self.assertEqual(r["in_script"], 1)
        self.assertEqual(r["identity"], {"direct": 2, "standalone": 1, "in_script": 1})
        self.assertEqual((r["read_only"], r["read_only_known"]), (2, 3))
        self.assertEqual((r["sessions"], r["session_key"], r["client"]), (1, "codex|s1", CLIENT_CODEX))
        self.assertEqual(_row(self.rows, SRV, "put")["identity"], {"not_recorded": 1})

    def test_sizes_seen_by_the_model(self) -> None:
        r = _row(self.rows, SRV, "get")
        # * g1 : texte rendu + une image a son poids nominal ; g3 : reponse serialisee ; g4 (script) : rien au modele
        from agentwatch.collector.rollouts import IMAGE_WEIGHT_CHARS
        self.assertEqual(r["model_bytes"], 4000 + IMAGE_WEIGHT_CHARS + 800)
        self.assertEqual(r["model_bytes_basis"], {"visible": 1, "serialized": 1})
        self.assertEqual((r["serialized_bytes"], r["serialized_calls"]), (170800, 3))
        self.assertEqual(r["visible_tokens"]["max"], round((4000 + IMAGE_WEIGHT_CHARS) / 4))
        self.assertEqual(r["visible_tokens"]["basis"], {"estimate_visible": 1, "estimate_serialized": 1})
        self.assertEqual(r["visible_tokens"]["large"], 0)

    def test_durations_and_serialization(self) -> None:
        d = _row(self.rows, SRV, "get")["durations"]
        self.assertEqual((d["count"], d["sum_ms"], d["min_ms"], d["max_ms"], d["basis"]), (4, 6500, 200, 5000, "exact"))
        self.assertEqual(json.loads(json.dumps(self.rows)), self.rows)
        self.assertFalse(any(r["tool"] == MR.ROW_DEFINITIONS for r in self.rows))

    def test_rows_are_computed_once_per_view(self) -> None:
        self.assertIs(MR.mcp_session_stats(self.v, self.cfg), self.rows)

    def test_no_mcp_no_rows(self) -> None:
        v = self.view(_other("x", 1, 2))
        self.assertEqual(MR.mcp_session_stats(v), [])
        sec = MR.mcp_section(v)
        self.assertFalse(sec["measured"])
        self.assertEqual((sec["servers"], sec["tools"], sec["advice"]), ([], [], []))

    def test_measured_tokens_added_and_reread(self) -> None:
        ev = [_resp(None, 0, s(1), 10000, 0, None, 100, MODEL, client=CLIENT_CODEX),
              _resp(None, 1, s(3), 60000, 9900, None, 100, MODEL, client=CLIENT_CODEX),
              _resp(None, 2, s(5), 61000, 59000, None, 100, MODEL, client=CLIENT_CODEX),
              _resp(None, 3, s(7), 62000, 60000, None, 100, MODEL, client=CLIENT_CODEX)]
        v = self.view(ev, _mcp("big", 1.2, 1.5, usage=_alloc(50000, 60, 1, "main-r0", 10000),
                               evidence={"call_identity_basis": DIRECT}, output_size_bytes=210000))
        attr = attribute_added(v)
        key = self.k["big"].key
        r = _row(MR.mcp_session_stats(v, self.cfg), SRV, "get")
        self.assertGreater(attr["added"][key], 25000)
        self.assertEqual(r["tokens_added"], round(attr["added"][key]))
        self.assertEqual(r["tokens_reread"], round(attr["added"][key] * attr["resid"][key]))
        self.assertEqual((r["tokens_measured_calls"], r["visible_tokens"]["basis"]), (1, {"measured": 1}))
        self.assertEqual((r["visible_tokens"]["large"], r["visible_tokens"]["huge"]), (1, 1))
        self.assertEqual(r["savings"]["large_outputs"]["mode"], "trim")
        self.assertGreater(r["savings"]["large_outputs"]["uncached_high"], 0)


class DefinitionRowTests(_Case):
    def test_loaded_servers_and_tools_used(self) -> None:
        v = self.view(_inventory({SRV: (8, 40000), "idle": (3, 6000)}), _codex_responses(),
                      _mcp("g1", 1.2, 1.4), _mcp("g2", 3.2, 3.4, tool="list"))
        rows = MR.mcp_session_stats(v, self.cfg)
        used, idle = _row(rows, SRV, MR.ROW_DEFINITIONS), _row(rows, "idle", MR.ROW_DEFINITIONS)
        self.assertEqual((used["calls"], used["tools_used"], used["loaded_never_called"]), (2, ["get", "list"], False))
        self.assertEqual((idle["calls"], idle["tools_used"], idle["loaded_never_called"]), (0, [], True))
        self.assertEqual((used["definitions"]["tools_loaded"], used["definitions"]["tokens_est"]), (8, 10000))
        self.assertTrue(idle["definitions"]["estimate"])
        self.assertGreater(idle["definitions"]["tokens_reread_est"], 0)
        self.assertFalse(used["definitions"]["deferred"])

    def test_instructions_join_the_tools_of_their_server(self) -> None:
        # * Constate le 2026-12-11 : `claude.ai Figma` (instructions) et `claude_ai_Figma` (outils differes) faisaient
        #   deux lignes, et celle des instructions passait pour jamais appelee meme quand les outils servaient.
        v = self.view(_inventory({SRV: (8, 40000)}),
                      _inv("mcp_instructions", {"claude.ai Figma": (0, 4000), "claude.ai Linear": (0, 2000),
                                                "docs only": (0, 800)}, 0.6),
                      _inv("deferred_tools", {"claude_ai_Figma": (55, 2200), "claude_ai_Linear": (81, 3000)}, 0.7),
                      _codex_responses(), _mcp("f1", 1.2, 1.4, tool="get_screenshot", server="claude_ai_Figma"))
        rows = MR.mcp_session_stats(v, self.cfg)
        self.assertEqual({r["server"] for r in rows if r["tool"] == MR.ROW_DEFINITIONS},
                         {SRV, "claude_ai_Figma", "claude_ai_Linear", "docs_only"})
        figma, linear = _row(rows, "claude_ai_Figma", MR.ROW_DEFINITIONS), _row(rows, "claude_ai_Linear", MR.ROW_DEFINITIONS)
        self.assertEqual((figma["loaded_never_called"], figma["tools_used"]), (False, ["get_screenshot"]))
        self.assertEqual((figma["definitions"]["tools_loaded"], figma["definitions"]["tokens_est"]), (55, (4000 + 2200) // 4))
        self.assertEqual((linear["loaded_never_called"], linear["definitions"]["tools_loaded"]), (True, 81))
        # * Differe : des noms d'outils et aucune definition complete ; les seules instructions ne disent rien.
        self.assertEqual([_row(rows, n, MR.ROW_DEFINITIONS)["definitions"]["deferred"]
                          for n in ("claude_ai_Figma", "claude_ai_Linear", SRV, "docs_only")], [True, True, False, False])

    def test_codex_tool_search_brings_full_definitions(self) -> None:
        # * Codex : `tool_search_output` (nature `deferred_tools`) ajoute les definitions entieres, pas des noms.
        v = self.view(_inv("deferred_tools", {"found": (6, 24000)}, 0.6, source="codex:rollout"), _codex_responses(),
                      _mcp("q1", 1.2, 1.4, tool="query", server="found"))
        row = _row(MR.mcp_session_stats(v, self.cfg), "found", MR.ROW_DEFINITIONS)
        self.assertEqual((row["definitions"]["deferred"], row["definitions"]["tools_loaded"]), (False, 6))

    def test_tool_prefix_of_a_server_name(self) -> None:
        self.assertEqual([INV.tool_prefix_of(n) for n in ("claude.ai Google Drive", "claude_ai_Google_Drive",
                                                          "claude-artifacts", "plugin:data:hex")],
                         ["claude_ai_Google_Drive", "claude_ai_Google_Drive", "claude-artifacts", "plugin_data_hex"])


# ---------------------------------------------------------------------------------------------- fusion
def _hand_row(server: str, tool: str, session: str = "c|1", **kw: Any) -> dict[str, Any]:
    return {"session_key": session, "server": server, "tool": tool, "sessions": 1, "calls": kw.pop("calls", 1), **kw}


def _est(uncached: int) -> dict[str, Any]:
    return {**{k: None for k in SV.NUMERIC_FIELDS}, "uncached_low": uncached // 2, "uncached_high": uncached,
            "mode": "remove"}


class MergeTests(_Case):
    def test_two_sessions_merge_by_histogram(self) -> None:
        a = self.view(_mcp("a1", 1, 1.1), _mcp("a2", 2, 2.5), sid="s1")
        b = self.view(_mcp("b1", 1, 4), _mcp("b2", 5, 5.05, status=S.STATUS_ERROR, error_signature="boom"), sid="s2")
        m = MR.merge_mcp_stats(MR.mcp_session_stats(a, self.cfg) + MR.mcp_session_stats(b, self.cfg), self.cfg)
        t = m["tools"][0]
        self.assertEqual((m["sessions"], t["sessions"], t["calls"], t["hard_errors"]), (2, 2, 4, 1))
        self.assertEqual(t["failure_rate"], 0.25)
        self.assertEqual((t["durations"]["basis"], t["durations"]["count"], t["durations"]["max_ms"]), ("histogram", 4, 3000))
        self.assertEqual(m["servers"][0]["sessions"], 2)
        self.assertEqual(json.loads(json.dumps(m)), m)

    def test_servers_rank_by_tokens_then_time_then_failures(self) -> None:
        rows = [_hand_row("time", "t", durations=MR.duration_summary([9000])),
                _hand_row("tokens", "t", tokens_added=50, tokens_reread=100),
                _hand_row("fails", "t", calls=2, hard_errors=1),
                _hand_row("quiet", "t", calls=2)]
        m = MR.merge_mcp_stats(rows)
        self.assertEqual([r["server"] for r in m["servers"]], ["tokens", "time", "fails", "quiet"])
        self.assertEqual([t["server"] for t in m["tools"]], ["tokens", "time", "fails", "quiet"])

    def test_bad_rows_never_raise(self) -> None:
        m = MR.merge_mcp_stats([None, "x", {}, {"server": "s"}, {"server": "s", "tool": "t", "calls": None,
                                                                 "durations": None, "savings": None}])
        self.assertEqual(m["tools"][0]["calls"], 0)
        self.assertIsNone(m["tools"][0]["failure_rate"])
        self.assertEqual(MR.merge_mcp_stats([])["sessions"], 0)


# ---------------------------------------------------------------------------------------------- conseils
class AdviceTests(_Case):
    def advice(self, rows: list[dict[str, Any]], cfg: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
        out = MR.merge_mcp_stats(rows, cfg)["advice"]
        for a in out:
            self.assertTrue(_ascii(a["text_fr"]), a["text_fr"])
            self.assertEqual(a["savings"]["kind"], "estimate")
        return {a["kind"]: a for a in out}

    def test_polling_saving_keeps_useful_repeats_and_blocking_wait_returns(self) -> None:
        # * Conseil « attente bloquante » du rapport MCP (romeo/read_remote_file) : la reprise qui voit l'etat changer, le
        #   premier appel d'un episode lointain et la fin de l'episode restent dus ; avant, toutes les reprises partaient.
        from unittest import mock
        times = [1, 51, 101, 151, 201, 251, 5000]
        v = self.view(*[_mcp(f"r{i}", t, t + 0.2, tool="read_remote_file", params={"path": "/log"}) for i, t in enumerate(times)])
        calls = [self.k[f"r{i}"] for i in range(len(times))]
        values = ["useful", "no_gain", "no_gain", "explained_no_gain", "no_gain", "no_gain"]
        group = {"call_keys": [c.key for c in calls], "kind": "polling_cadence", "calls": 7, "round_trips": 6,
                 "repeats": [{"round_trip": True, "value": x, "phase": "done"} for x in values],
                 "cadence": {"recommended": {"removed_indices": [1, 2, 3, 4, 5]},
                             "blocking_wait": {"max_wait_s": 600.0, "avoided_round_trips": 4}}}
        with mock.patch("agentwatch.detectors.repeated_calls.analyse", return_value={"groups": [group]}):
            row = MR._polling(v, self.cfg)[(SRV, "read_remote_file")]
        # * gardes : r0 (debut), r1 (etat change), r5 (fin d'episode), r6 (nouvel episode)
        self.assertEqual([c.call_id for c in row["removed"]], ["r2", "r3", "r4"])
        self.assertEqual((row["groups"], row["calls"], row["round_trips"]), (1, 7, 6))

    def test_polling_advice_carries_the_summed_estimate(self) -> None:
        rows = [_hand_row(SRV, "status", session=f"c|{i}", calls=5, polling={"groups": 1, "calls": 5, "round_trips": 4},
                          savings={"polling": _est(1000)}) for i in range(2)]
        a = self.advice(rows)["polling"]
        self.assertIn("attente bloquante", a["text_fr"])
        self.assertEqual(a["evidence"]["polling"]["round_trips"], 8)
        self.assertEqual((a["savings"]["uncached_low"], a["savings"]["uncached_high"]), (1000, 2000))

    def test_slow_calls_without_polling(self) -> None:
        rows = [_hand_row(SRV, "run", calls=5, durations=MR.duration_summary([40000] * 5))]
        a = self.advice(rows)["slow_calls"]
        self.assertIn("tache asynchrone", a["text_fr"])
        self.assertIsNone(a["savings"]["uncached_high"])
        self.assertTrue(a["savings"]["method"].startswith("non chiffrable"))
        self.assertNotIn("slow_calls", self.advice(rows, {"report": {"mcp": {"slow_p95_ms": 60000}}}))

    def test_large_outputs(self) -> None:
        rows = [_hand_row(SRV, "dump", calls=3, visible_tokens={"max": 30000, "large": 2, "huge": 1, "excess_tokens": 25000,
                                                                "basis": {"measured": 2}},
                          savings={"large_outputs": _est(400)})]
        a = self.advice(rows)["large_outputs"]
        self.assertIn("pagination", a["text_fr"])
        self.assertEqual(a["evidence"]["visible_tokens"]["huge"], 1)

    def test_error_contract_needs_a_count_and_a_share(self) -> None:
        rows = [_hand_row(SRV, "q", calls=10, hard_errors=1, soft_errors=2, validation_errors=1,
                          savings={"errors": _est(300)})]
        a = self.advice(rows)["error_contract"]
        self.assertIn("isError=true", a["text_fr"])
        self.assertIn("schema", a["text_fr"])
        self.assertEqual(a["savings"]["uncached_high"], 300)
        self.assertNotIn("error_contract", self.advice([_hand_row(SRV, "q", calls=100, soft_errors=3)]))

    def test_batch_parameter_and_pagination(self) -> None:
        rows = [_hand_row(SRV, "job", calls=4, id_series={"series": 1, "calls": 4, "round_trips": 3}),
                _hand_row(SRV, "read", calls=4, pagination={"loops": 1, "calls": 4, "round_trips": 3})]
        got = self.advice(rows)
        self.assertIn("parametre de lot", got["batch_parameter"]["text_fr"])
        self.assertEqual(got["pagination"]["tool"], "read")

    def _defs(self, server: str, session: str, never: bool, tools: int, tokens: int, used: list[str],
              deferred: bool = False) -> dict[str, Any]:
        return {"session_key": session, "server": server, "tool": MR.ROW_DEFINITIONS, "sessions": 1,
                "calls": 0 if never else 5, "tools_used": used, "loaded_never_called": never,
                "definitions": {"tools_loaded": tools, "bytes": tokens * 4, "tokens_est": tokens, "tokens_added_est": tokens,
                                "tokens_reread_est": tokens * 10, "contexts": 1, "deferred": deferred, "estimate": True}}

    def test_unused_server(self) -> None:
        rows = [self._defs("idle", "c|1", True, 3, 1500, []), self._defs("idle", "c|2", True, 3, 1500, [])]
        a = self.advice(rows)["unused_server"]
        self.assertIsNone(a["tool"])
        self.assertIn("differer", a["text_fr"])
        self.assertEqual((a["savings"]["uncached_low"], a["savings"]["uncached_high"]), (3000, 3000))
        self.assertEqual(a["savings"]["total_high"], 3000 + 30000)

    def test_unused_deferred_server_is_told_to_be_removed_not_deferred(self) -> None:
        rows = [self._defs("claude_ai_Linear", "c|1", True, 81, 400, [], deferred=True),
                self._defs("claude_ai_Linear", "c|2", True, 81, 400, [], deferred=True)]
        a = self.advice(rows)["unused_server"]
        self.assertIn("deja differes", a["text_fr"])
        self.assertIn("le retirer", a["text_fr"])
        self.assertNotIn("le differer", a["text_fr"])
        self.assertTrue(a["evidence"]["deferred"])
        self.assertEqual(a["savings"]["uncached_high"], 800)
        # * Charge en entier dans une des sessions : un conseil par mode, chacun avec ses sessions et son gain.
        mixed = [rows[0], self._defs("claude_ai_Linear", "c|2", True, 81, 400, [], deferred=False)]
        both = [a for a in MR.merge_mcp_stats(mixed)["advice"] if a["kind"] == "unused_server"]
        self.assertEqual(sorted((a["evidence"]["deferred"], "le differer" in a["text_fr"], a["evidence"]["sessions"],
                                 a["savings"]["uncached_high"]) for a in both), [(False, True, 1, 400), (True, False, 1, 400)])
        heavy = [self._defs(SRV, "c|1", False, 40, 10000, ["get"], deferred=True), _hand_row(SRV, "get", calls=5)]
        self.assertNotIn("heavy_definitions", self.advice(heavy))

    def test_instructions_only_session_does_not_undo_deferral(self) -> None:
        # * Scenario de `mcp --days 0` (romeo) : differe dans les sessions sans appel, sauf une ou il n'a que ses
        #   instructions (0 outil). Le conseil disait « le differer » et chiffrait des definitions completes.
        rows = [self._defs("romeo", f"c|{i}", True, 108, 300 + 10 * i, [], deferred=True) for i in range(5)]
        rows.append(self._defs("romeo", "c|x", True, 0, 285, [], deferred=False))
        rows.append(self._defs("romeo", "c|u", False, 108, 9000, ["get"], deferred=False))
        rows.append(_hand_row("romeo", "get", calls=5))
        merged = MR.merge_mcp_stats(rows)
        d = next(s for s in merged["servers"] if s["server"] == "romeo")["definitions"]
        self.assertEqual(d["sessions_by_mode"], {"full": 1, "deferred": 5, "instructions": 1})
        [a] = [a for a in merged["advice"] if a["kind"] == "unused_server"]
        self.assertIn("le retirer", a["text_fr"])
        self.assertNotIn("le differer", a["text_fr"])
        self.assertTrue(a["evidence"]["deferred"])
        self.assertEqual(a["evidence"]["sessions"], 6)
        # * outils et poids d'une meme session (mediane), jamais des maxima de sessions differentes
        self.assertEqual((a["evidence"]["tools_loaded"], a["evidence"]["tokens_est"]), (108, 310))
        self.assertEqual(a["savings"]["uncached_high"], sum(300 + 10 * i for i in range(5)) + 285)
        # * resume du serveur : session mediane parmi celles ou il a des outils charges
        self.assertEqual((d["tools_loaded"], d["tokens_est"], d["bytes"]), (108, 320, 320 * 4))
        # * aucun outil charge nulle part : ni differe, ni conseil de le differer
        only = [self._defs("cg", "c|1", True, 0, 0, []), self._defs("cg", "c|2", True, 0, 0, [])]
        [b] = [a for a in MR.merge_mcp_stats(only)["advice"] if a["kind"] == "unused_server"]
        self.assertIn("le retirer", b["text_fr"])

    def test_heavy_definitions_against_usage(self) -> None:
        rows = [self._defs(SRV, "c|1", False, 40, 10000, ["get"]), _hand_row(SRV, "get", calls=5)]
        a = self.advice(rows)["heavy_definitions"]
        self.assertIn("recherche d'outils", a["text_fr"])
        self.assertEqual(a["savings"]["uncached_high"], round(10000 * 39 / 40))
        many = [self._defs(SRV, "c|1", False, 4, 10000, ["a", "b"]), _hand_row(SRV, "a", calls=5)]
        self.assertNotIn("heavy_definitions", self.advice(many))

    def test_advice_ranked_by_estimated_gain(self) -> None:
        rows = [_hand_row(SRV, "a", calls=5, polling={"groups": 1, "calls": 5, "round_trips": 4}, savings={"polling": _est(10)}),
                _hand_row(SRV, "b", calls=5, polling={"groups": 1, "calls": 5, "round_trips": 4}, savings={"polling": _est(900)})]
        self.assertEqual([a["tool"] for a in MR.merge_mcp_stats(rows)["advice"]], ["b", "a"])


# ---------------------------------------------------------------------------------------------- detecteur H
def _page(i: int, t: float, offset: int, emitter: str | None, **kw: Any) -> list[dict[str, Any]]:
    return _mcp(f"r{i}", t, t + 0.2, tool="read_remote_file", params={"path": "/data/log.txt", "offset": offset, "limit": 100},
                target="/data/log.txt", emitter=emitter, evidence={"call_identity_basis": DIRECT}, **kw)


class PaginationTests(_Case):
    def test_pages_in_successive_responses(self) -> None:
        v = self.view(*[_page(i, 1.2 + 2 * i, 100 * i, f"main-r{i}") for i in range(3)])
        [f] = self.detect(v, kind="pagination_loop")
        self.assertEqual(f.confidence, "high")
        self.assertEqual((f.evidence["pages"], f.evidence["tool"]), (3, "read_remote_file"))
        self.assertEqual(f.rule_id, MU.RULE_ID)
        row = _row(MR.mcp_session_stats(v, self.cfg), SRV, "read_remote_file")
        self.assertEqual(row["pagination"], {"loops": 1, "calls": 3, "round_trips": 2})

    def test_broken_by_another_response(self) -> None:
        v = self.view(_page(0, 1.2, 0, "main-r0"), _page(1, 3.2, 100, "main-r1"), _other("x", 5.2, 5.3, "main-r2"),
                      _page(2, 7.2, 200, "main-r3"))
        self.assertEqual(self.detect(v, kind="pagination_loop"), [])

    def test_same_response_repeat_and_failures_are_not_a_loop(self) -> None:
        same = self.view(*[_page(i, 1.2 + 0.3 * i, 100 * i, "main-r0") for i in range(3)])
        repeat = self.view(_page(0, 1.2, 0, "main-r0"), _page(1, 3.2, 0, "main-r1"), _page(2, 5.2, 0, "main-r2"))
        failed = self.view(_page(0, 1.2, 0, "main-r0"), _page(1, 3.2, 100, "main-r1", status=S.STATUS_ERROR),
                           _page(2, 5.2, 200, "main-r2"))
        for v in (same, repeat, failed):
            self.assertEqual(self.detect(v, kind="pagination_loop"), [])

    def test_gap_heuristic_without_emitter_is_medium(self) -> None:
        v = self.view(*[_page(i, 1.2 + 10 * i, 100 * i, None) for i in range(3)])
        [f] = self.detect(v, kind="pagination_loop")
        self.assertEqual(f.confidence, "medium")

    def test_min_pages_setting(self) -> None:
        cfg = {**self.cfg, "detectors": {**self.cfg["detectors"], "mcp_usage": {"min_pages": 4}}}
        v = self.view(*[_page(i, 1.2 + 2 * i, 100 * i, f"main-r{i}") for i in range(3)])
        self.assertEqual(self.detect(v, cfg, kind="pagination_loop"), [])

    def test_id_series_feed_the_batch_advice(self) -> None:
        v = self.view(*[_mcp(f"j{i}", 1.2 + 2 * i, 1.4 + 2 * i, tool="job_status", params={"id": f"J{i}"},
                             emitter=f"main-r{i}") for i in range(3)])
        self.assertEqual(self.detect(v, kind="pagination_loop"), [])
        row = _row(MR.mcp_session_stats(v, self.cfg), SRV, "job_status")
        self.assertEqual(row["id_series"], {"series": 1, "calls": 3, "round_trips": 2})
        self.assertIn("batch_parameter", {a["kind"] for a in MR.mcp_section(v, self.cfg)["advice"]})


def _serial(prefix: str, emitter: str | None, start: float, tools: tuple[str, ...] = ("upload",) * 3,
            step: float = 1.0, gap: float = 0.01) -> list[dict[str, Any]]:
    ev: list[dict[str, Any]] = []
    t = start
    for i, tool in enumerate(tools):
        ev += _mcp(f"{prefix}{i}", t, t + step, tool=tool, emitter=emitter, params={"path": f"/f{prefix}{i}"},
                   evidence={"call_identity_basis": MU.IN_SCRIPT})
        t += step + gap
    return ev


class SerialTests(_Case):
    def test_calls_of_one_response_run_one_after_another(self) -> None:
        v = self.view(_serial("u", "main-r1", 3.1))
        [f] = self.detect(v, kind="serial_in_response")
        ev = f.evidence
        self.assertEqual((ev["cause"], ev["responses"], ev["in_script"], ev["tools"]), ("unknown", 1, 3, ["srv/upload"]))
        self.assertEqual((ev["sum_ms"], ev["span_ms"], ev["max_ms"]), (3000, 3020, 1000))
        self.assertEqual(ev["parallel_gain_ms_high"], 2020)
        self.assertEqual(f.confidence, "medium")
        self.assertIn("Cause inconnue", f.explanation)

    def test_overlap_missing_emitter_or_short_calls_are_ignored(self) -> None:
        overlap = self.view(_serial("u", "main-r1", 3.1, gap=-0.5))
        no_emitter = self.view(_serial("u", None, 3.1))
        short = self.view(_serial("u", "main-r1", 3.1, step=0.5))
        for v in (overlap, no_emitter, short):
            self.assertEqual(self.detect(v, kind="serial_in_response"), [])

    def test_mixed_tools_are_low_and_repeats_merge_by_tool_set(self) -> None:
        mixed = self.view(_serial("m", "main-r1", 3.1, tools=("read", "upload", "submit")))
        [f] = self.detect(mixed, kind="serial_in_response")
        self.assertEqual(f.confidence, "low")
        twice = self.view(_serial("a", "main-r1", 3.1), _serial("b", "main-r2", 20.0))
        [g] = self.detect(twice, kind="serial_in_response")
        self.assertEqual((g.evidence["responses"], len(g.calls), g.evidence["parallel_gain_ms_high"]), (2, 6, 4040))
        self.assertEqual(len(g.evidence["groups"]), 2)

    def test_parallel_saving_is_time_only(self) -> None:
        v = self.view(_serial("u", "main-r1", 3.1))
        [f] = self.detect(v, kind="serial_in_response")
        est = SV.estimate_finding(f, v, self.cfg)
        self.assertEqual((est["mode"], est["uncached_low"], est["uncached_high"]), ("parallel", 0, 0))
        self.assertEqual((est["time_ms_low"], est["time_ms_high"]), (0, 2020))
        self.assertEqual((est["cost_usd_low"], est["cost_usd_high"]), (0.0, 0.0))


class OversizedTests(_Case):
    def big(self, cid: str, chars: int | None = None, size: int | None = None, basis: str = DIRECT) -> list[dict[str, Any]]:
        evidence = {"call_identity_basis": basis, **({"text_chars": chars} if chars is not None else {})}
        return _mcp(cid, 1.2, 1.5, tool="dump", evidence=evidence, output_size_bytes=size)

    def test_levels_and_confidence(self) -> None:
        [warn] = self.detect(self.view(self.big("w", chars=60000)), kind="oversized_output")
        self.assertEqual((warn.evidence["level"], warn.confidence, warn.evidence["max_tokens"]), ("warn", "medium", 15000))
        [high] = self.detect(self.view(self.big("h", chars=120000)), kind="oversized_output")
        self.assertEqual((high.evidence["level"], high.confidence), ("high", "high"))
        [ser] = self.detect(self.view(self.big("s", size=48000)), kind="oversized_output")
        self.assertEqual(ser.confidence, "low")
        self.assertEqual(ser.evidence["outputs"][0]["basis"], "estimate_serialized")

    def test_small_or_script_outputs_are_not_flagged(self) -> None:
        self.assertEqual(self.detect(self.view(self.big("x", chars=30000)), kind="oversized_output"), [])
        self.assertEqual(self.detect(self.view(self.big("y", size=900000, basis=MU.IN_SCRIPT)), kind="oversized_output"), [])

    def test_threshold_setting_and_trim_plan(self) -> None:
        cfg = {**self.cfg, "detectors": {**self.cfg["detectors"], "mcp_usage": {"warn_tokens": 5000}}}
        v = self.view(self.big("w", chars=30000))
        [f] = self.detect(v, cfg, kind="oversized_output")
        self.assertEqual(f.evidence["cap_tokens"], 5000)
        plan = SV.plan_finding(f, v, cfg)
        self.assertEqual([(c.call_id, round(x, 4)) for c, x in plan.trimmed], [("w", round((7500 - 5000) / 7500, 4))])
        self.assertEqual(SV.estimate_finding(f, v, cfg)["mode"], "trim")


class PlanAndUnionTests(_Case):
    def test_pagination_merges_pages_after_the_first_response(self) -> None:
        ev = [_resp(None, i, s(1 + 2 * i), 10000 + 1000 * i, 9000 + 900 * i, None, 100, MODEL, latency_ms=3000)
              for i in range(4)]
        pages = [_page(i, 1.2 + 2 * i, 100 * i, f"main-r{i}", usage=_alloc(500, 40, i + 1, f"main-r{i}", 10000 + 1000 * i))
                 for i in range(3)]
        v = self.view(ev, *pages)
        [f] = self.detect(v, kind="pagination_loop")
        plan = SV.plan_finding(f, v, self.cfg)
        self.assertEqual([c.call_id for c in plan.merged], ["r1", "r2"])
        est = SV.estimate_finding(f, v, self.cfg)
        self.assertEqual(est["mode"], "merge")
        self.assertGreater(est["uncached_high"], 0)

    def test_union_keeps_parallel_and_trim(self) -> None:
        v = self.view(_serial("u", "main-r1", 3.1), _mcp("w", 20.0, 20.5, tool="dump", output_size_bytes=None,
                                                          evidence={"call_identity_basis": DIRECT, "text_chars": 60000}))
        findings = self.detect(v)
        self.assertEqual({f.kind for f in findings}, {"serial_in_response", "oversized_output"})
        union = SV.estimate_union(v, findings, self.cfg)
        self.assertEqual(union["time_ms_high"], 2020)
        self.assertEqual(union["coverage"]["trimmed_calls"], 1)


# ---------------------------------------------------------------------------------------------- integration
class IntegrationTests(_Case):
    def test_registry_runs_the_detector(self) -> None:
        self.assertIn("mcp_usage", _REGISTRY)
        v = self.view(_serial("u", "main-r1", 3.1))
        self.assertIn(MU.RULE_ID, {f.rule_id for f in run_detectors(v, self.cfg)})
        off = {**self.cfg, "detectors": {**self.cfg["detectors"], "mcp_usage": {"enabled": False}}}
        self.assertNotIn(MU.RULE_ID, {f.rule_id for f in run_detectors(v, off)})

    def report(self, v) -> dict[str, Any]:
        return build_report(v, compute_stats(v, self.cfg), coverage_matrix(v), run_detectors(v, self.cfg), self.cfg, {}, None)

    def test_session_report_has_the_mcp_section(self) -> None:
        v = self.view(_codex_responses(), _serial("u", "main-r1", 3.1), *[_page(i, 30 + 2 * i, 100 * i, f"main-r{i + 5}")
                                                                          for i in range(3)])
        rep = self.report(v)
        sec = rep["mcp"]
        self.assertTrue(sec["measured"])
        self.assertEqual({t["tool"] for t in sec["tools"]}, {"upload", "read_remote_file"})
        self.assertIn("pagination", {a["kind"] for a in sec["advice"]})
        json.dumps(rep)
        md = render_markdown(rep)
        self.assertIn("## Serveurs MCP", md)
        self.assertIn("### Outils", md)
        self.assertTrue(_ascii("\n".join(MR.mcp_sections(sec, "###"))))

    def test_report_without_mcp(self) -> None:
        v = self.view(_other("x", 1, 2))
        rep = self.report(v)
        self.assertFalse(rep["mcp"]["measured"])
        self.assertNotIn("## Serveurs MCP", render_markdown(rep))

    def test_rollup_and_markdown(self) -> None:
        a = self.view(_mcp("a1", 1, 2), sid="s1")
        b = self.view(_inventory({"idle": (3, 6000)}), _codex_responses(), _mcp("b1", 1, 2, tool="list"), sid="s2")
        c = self.view(_other("x", 1, 2), sid="s3")
        roll = MR.mcp_rollup(iter([a, b, c]), self.cfg)
        self.assertEqual((roll["sessions_read"], roll["sessions_with_mcp"], roll["clients"]), (3, 2, {CLIENT_CODEX: 2}))
        self.assertEqual(roll["sessions"], 2)
        self.assertEqual({sv["server"] for sv in roll["servers"]}, {SRV, "idle"})
        self.assertIn("unused_server", {x["kind"] for x in roll["advice"]})
        md = MR.render_mcp_markdown(roll)
        for part in ("# AgentWatch - serveurs MCP", "## Conseils", "## Serveurs", "## Definitions chargees", "## Methode"):
            self.assertIn(part, md)
        self.assertTrue(_ascii(md))
        json.dumps(roll)
        empty = MR.render_mcp_markdown(MR.mcp_rollup([c], self.cfg))
        self.assertIn("Aucun appel ni definition MCP", empty)

    def test_tool_table_is_capped(self) -> None:
        rows = [_hand_row(SRV, f"t{i:02d}", calls=1) for i in range(30)]
        md = "\n".join(MR.mcp_sections(MR.merge_mcp_stats(rows), "##", top_tools=5))
        self.assertIn("*25 autre(s) outil(s)*", md)
        merged = MR.merge_mcp_stats(rows, {"report": {"mcp": {"top_tools": 10}}})
        self.assertEqual(merged["thresholds"]["top_tools"], 10)
        self.assertIn("*20 autre(s) outil(s)*", "\n".join(MR.mcp_sections(merged, "##")))

    def test_trend_pattern_keys(self) -> None:
        self.assertIn("H", RULE_LETTERS)
        v = self.view(_serial("u", "main-r1", 3.1), *[_page(i, 30 + 2 * i, 100 * i, f"main-r{i + 5}") for i in range(3)])
        keys = {f.kind: pattern_key(f)[0] for f in self.detect(v)}
        self.assertEqual(keys["serial_in_response"], "H|serial_in_response|srv/upload")
        self.assertEqual(keys["pagination_loop"], "H|pagination_loop|srv/read_remote_file")

    def test_large_session_stays_fast(self) -> None:
        parts = [_codex_responses(40)]
        for i in range(3000):
            r = i // 75
            t = 1.05 + 2 * r + (i % 75) * 0.02
            parts.append(_mcp(f"c{i}", t, t + 0.01, tool=f"t{i % 12}", emitter=f"main-r{r}", params={"id": f"J{i}"},
                              evidence={"call_identity_basis": DIRECT, "text_chars": 400}, output_size_bytes=500))
        v = self.view(*parts)
        t0 = time.perf_counter()
        rows = MR.mcp_session_stats(v, self.cfg)
        MR.merge_mcp_stats(rows, self.cfg)
        elapsed = time.perf_counter() - t0
        self.assertEqual(sum(r["calls"] for r in rows if r["tool"] != MR.ROW_DEFINITIONS), 3000)
        self.assertLess(elapsed, 2.0)         # * mesure indicative ; budget du contrat (200 ms) verifie hors tests


if __name__ == "__main__":
    unittest.main()
