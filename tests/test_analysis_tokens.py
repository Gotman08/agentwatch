"""Ventilation des tokens (reports/tokens.py) : unite entree non mise en cache + sortie, agents (fil principal et
sous-agents a part), modeles, familles d'outils (MCP, definitions, messages), serveurs MCP, sorties relues, cache et
cout estime ; releves Claude par requete (contrat C1) lus par le contexte, la comparaison et le detecteur G.

Donnees synthetiques uniquement.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from agentwatch import CLIENT_CLAUDE_CODE, CLIENT_CODEX
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import AGENT_USAGE_LAST_REQUEST, build_session
from agentwatch.core.timeslice import slice_view
from agentwatch.core.usage import usage_parts
from agentwatch.detectors import repeated_calls as G
from agentwatch.reports import tokens as TK
from agentwatch.reports.compare import measure
from agentwatch.reports.context import context_costs, family_key
from agentwatch.reports.json_report import build_report
from agentwatch.reports.labels import agent_cells
from agentwatch.reports.markdown import render_markdown
from agentwatch.reports.stats import compaction_requests, compute_stats, coverage_matrix

T0 = 1_800_000_000_000_000_000
SEC = 1_000_000_000
SRC = "claude:transcript"


def _ev(phase: str, ns: int, client: str = CLIENT_CLAUDE_CODE, **kw: Any) -> dict[str, Any]:
    ev = S.empty_event()
    ev.update({"client": client, "session_id": "s1", "phase": phase, "received_time_ns": ns,
               "received_time": S.now_iso(ns / 1e9)})
    evidence = kw.pop("evidence", None)
    ev.update(kw)
    if evidence:
        ev["evidence"].update(evidence)
    return ev


def _resp(agent: str | None, idx: int, ns: int, inp: int, cached: int, write: int | None, out: int, model: str | None = None,
          source: str = SRC, client: str = CLIENT_CLAUDE_CODE, window: int = 0, **extra: Any) -> dict[str, Any]:
    """Releve par requete, contrat C1 : `input_tokens` comprend lecture et ecriture en cache."""
    usage = {"scope": "response", "source": source, "thread_id": "s1", "agent_id": agent, "format": "claude_message",
             "index": idx, "response_id": f"{agent or 'main'}-r{idx}", "window": window, "input_tokens": inp,
             "cached_input_tokens": cached, "cache_write_input_tokens": write, "output_tokens": out,
             "reasoning_output_tokens": 0, **extra}
    return _ev(S.PHASE_USAGE, ns, client=client, agent_id=agent, model=model, usage=usage,
               hook_event_name="transcript_response_usage")


def _call(call_id: str, t0: int, t1: int, tool: str = "Read", category: str = S.CAT_READ, usage: dict[str, Any] | None = None,
          evidence_end: dict[str, Any] | None = None, client: str = CLIENT_CLAUDE_CODE, **kw: Any) -> list[dict[str, Any]]:
    common = {"call_id": call_id, "tool_name": tool, "tool_category": category, **kw}
    end = _ev(S.PHASE_END, t1, client=client, status=S.STATUS_SUCCESS, usage=usage, **common,
              **({"evidence": evidence_end} if evidence_end else {}))
    return [_ev(S.PHASE_START, t0, client=client, **common), end]


def _alloc(uncached: int, out: int, consumer: int, emitter: str, emitter_in: int, source: str = SRC) -> dict[str, Any]:
    """Part par appel (contrat C2) : entree de la requete consommatrice, sortie de la requete emettrice."""
    return {"scope": "call", "source": source, "uncached_input_tokens": uncached, "output_tokens": out,
            "consumer_index": consumer, "window": 0, "emitter_request_id": emitter, "emitter_input_tokens": emitter_in,
            "emitter_cached_input_tokens": 0, "consumer_request_id": None}


INVENTORY = {"kind": "tool_definitions", "source": SRC, "total_bytes": 24000, "builtin": {"tools": 10, "bytes": 20000},
             "by_server": {"linear": {"tools": 5, "bytes": 4000, "tool_names_sha": "0123456789abcdef"}}}


def claude_session() -> list[dict[str, Any]]:
    """Fil principal (claude-opus-5-5, 4 requetes) et un sous-agent a1 (claude-haiku-5-5, 2 requetes)."""
    s = lambda x: T0 + int(x * SEC)  # noqa: E731
    ev = [_ev(S.PHASE_SESSION_START, s(0), session_meta={"model": "claude-opus-5-5"}),
          _ev(S.PHASE_CONTEXT_INVENTORY, s(0.5), session_meta={"inventory": INVENTORY}),
          # ecriture 5 min connue pour le fil principal : cout exact
          _resp(None, 0, s(1), 10000, 0, 8000, 200, "claude-opus-5-5", cache_write_5m=8000, cache_write_1h=0),
          _resp(None, 1, s(4), 13000, 9800, 3000, 300, "claude-opus-5-5", cache_write_5m=3000, cache_write_1h=0),
          _resp(None, 2, s(6), 13500, 12900, 400, 100, "claude-opus-5-5", cache_write_5m=400, cache_write_1h=0),
          _ev(S.PHASE_MESSAGE, s(200), session_meta={"role": "user"}),
          # reprise apres une pause de 394 s : le cache a expire, il est reecrit
          _resp(None, 3, s(400), 14000, 1000, 12800, 150, None, cache_write_5m=12800, cache_write_1h=0, latency_ms=2000),
          _resp("a1", 0, s(4.5), 5000, 0, 4000, 100, "claude-haiku-5-5"),
          _resp("a1", 1, s(5), 6000, 4000, 1000, 50, None),
          _ev(S.PHASE_USAGE, s(410), usage={
              "scope": "session", "source": SRC, "requests": 4, "input_tokens": 50500, "cached_input_tokens": 23700,
              "cache_write_input_tokens": 24200, "output_tokens": 750,
              "agents": {"a1": {"agent_type": "Explore", "model": "claude-haiku-5-5", "requests": 2,
                                "totals": {"input_tokens": 11000, "cached_input_tokens": 4000,
                                           "cache_write_input_tokens": 5000, "output_tokens": 150}}}})]
    ev += _call("c1", s(1.2), s(1.5), usage=_alloc(2000, 100, 1, "main-r0", 10000), output_size_bytes=8000,
                params={"file_path": "a.py"})
    ev += _call("m1", s(1.3), s(2.0), tool="mcp__linear__get_issue", category=S.CAT_MCP, mcp_server="linear",
                mcp_tool="get_issue", usage=_alloc(800, 100, 1, "main-r0", 10000), output_size_bytes=3000)
    # * Appel Agent : sa reponse (hook) porte l'usage de la DERNIERE requete du sous-agent, jamais ses tokens.
    ev += _call("ag", s(4.2), s(5.5), tool="Agent", category=S.CAT_AGENT,
                usage={"scope": "agent", "source": "claude-code:Agent.tool_response", "agent_id": "a1", "input_tokens": 50,
                       "output_tokens": 50, "cache_read_tokens": 4000, "cache_creation_tokens": 1000, "total_tokens": 5100},
                evidence_end={"spawned_agent_id": "a1", "spawned_agent_model": "claude-haiku-5-5"})
    ev += _call("s_c1", s(4.6), s(4.8), usage=_alloc(900, 100, 1, "a1-r0", 5000), output_size_bytes=2000,
                agent_id="a1", agent_type="Explore", params={"file_path": "b.py"})
    return ev


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(Path(self.tmp.name))
        self.view = build_session(claude_session(), self.cfg)
        self.tb = TK.token_breakdown(self.view)

    def tearDown(self) -> None:
        self.tmp.cleanup()


class UsagePartsTests(unittest.TestCase):
    def test_conventions(self) -> None:
        # contrat C1 / Codex : entree inclusive
        p = usage_parts({"input_tokens": 13000, "cached_input_tokens": 9800, "cache_write_input_tokens": 3000, "output_tokens": 300})
        self.assertEqual((p["uncached_input"], p["cached_input"], p["cache_write"], p["prompt"]), (3200, 9800, 3000, 13000))
        # ancien import Claude / reponse Agent : entree brute
        p = usage_parts({"input_tokens": 200, "cache_read_tokens": 9800, "cache_creation_tokens": 3000, "output_tokens": 300})
        self.assertEqual((p["uncached_input"], p["cached_input"], p["cache_write"], p["prompt"]), (3200, 9800, 3000, 13000))
        # entree plus petite que lecture + ecriture : brute
        p = usage_parts({"input_tokens": 200, "cached_input_tokens": 9800, "cache_write_input_tokens": 3000, "output_tokens": 1})
        self.assertEqual(p["uncached_input"], 3200)
        # C3 : totaux sous `totals`
        self.assertEqual(usage_parts({"totals": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 1}})["uncached_input"], 6)
        self.assertFalse(usage_parts({"output_tokens": 3})["complete"])
        self.assertIsNone(usage_parts(None))

    def test_model_names_and_prices(self) -> None:
        self.assertEqual(TK.normalize_model("us.anthropic.claude-opus-4-1-20250805-v1:0"), "claude-opus-4-1")
        self.assertEqual(TK.normalize_model("claude-sonnet-4-5-20250929[1m]"), "claude-sonnet-4-5")
        self.assertEqual(TK.normalize_model("claude-opus-4@20250514"), "claude-opus-4")
        self.assertEqual(TK.normalize_model("openai/gpt-5-2025-08-07"), "gpt-5")
        self.assertEqual(TK.price_for("gpt-5-codex")[0], "gpt-5")
        # * Jamais de rapprochement par prefixe : un nom inconnu reste sans prix.
        self.assertIsNone(TK.price_for("claude-opus-9")[1])
        self.assertIsNone(TK.price_for("<synthetic>")[1])
        self.assertIsNone(TK.price_for(None)[1])
        self.assertEqual(TK.PRICING["as_of"], "2026-12-07")
        for key, entry in TK.PRICING["models"].items():
            target = TK.PRICING["models"].get(entry.get("same_as"), entry)
            self.assertIn("rates", target, key)
            self.assertEqual(set(target["rates"]), {"input", "write_short", "write_long", "read", "output"}, key)


class ClaudeBreakdownTests(_Case):
    def test_totals_split_main_and_subagents(self) -> None:
        t = self.tb["totals"]
        self.assertTrue(self.tb["measured"])
        self.assertEqual(self.tb["unit"], "uncached_input+output")
        self.assertEqual((t["uncached_input"], t["cached_input"], t["cache_write"], t["output"]), (33800, 27700, 29200, 900))
        self.assertEqual(t["total"], 33800 + 900)
        self.assertEqual(t["requests"], 6)
        self.assertEqual((t["split"]["main"]["total"], t["split"]["subagents"]["total"]), (27550, 7150))
        json.dumps(self.tb)                       # * serialisable tel quel

    def test_subagent_tokens_come_from_its_requests_not_the_agent_tool(self) -> None:
        rows = {r["agent_id"]: r for r in self.tb["by_agent"]}
        self.assertEqual(set(rows), {"main", "a1"})
        self.assertEqual((rows["a1"]["source"], rows["a1"]["total"], rows["a1"]["requests"]), ("responses", 7150, 2))
        self.assertEqual(rows["a1"]["model"], "claude-haiku-5-5")
        self.assertEqual(rows["main"]["model"], "claude-opus-5-5")
        self.assertEqual(self.tb["totals"]["last_request_only"], [])
        # * correlate : les totaux du transcript du sous-agent passent avant la reponse de l'outil Agent.
        a1 = next(a for a in self.view.agent_infos if a.agent_id == "a1")
        self.assertEqual((a1.usage["scope"], a1.usage_basis), ("agent_transcript", "totaux du transcript du sous-agent"))
        cells = agent_cells({"agent_labels": {}}, {**a1.__dict__})
        self.assertIn("entree non mise en cache 7000", cells["tokens"])

    def test_models_and_cost_estimate(self) -> None:
        models = {m["model"]: m for m in self.tb["by_model"]}
        self.assertEqual({k: v["total"] for k, v in models.items()}, {"claude-opus-5-5": 27550, "claude-haiku-5-5": 7150})
        self.assertIn("observe sur la requete", models["claude-opus-5-5"]["bases"])
        # main : ecriture 5 min connue -> exact ; a1 : duree inconnue -> fourchette
        self.assertAlmostEqual(models["claude-opus-5-5"]["cost_usd_est"], 0.15114, places=5)
        self.assertAlmostEqual(models["claude-haiku-5-5"]["cost_usd_low"], 0.00094, places=6)
        self.assertAlmostEqual(models["claude-haiku-5-5"]["cost_usd_high"], 0.001315, places=6)
        cost = self.tb["totals"]["cost"]
        self.assertEqual((cost["kind"], cost["prices_as_of"]), ("estimate", "2026-12-07"))
        self.assertAlmostEqual(cost["low"], 0.15208, places=5)
        self.assertAlmostEqual(cost["high"], 0.152455, places=5)
        self.assertAlmostEqual(self.tb["totals"]["cost_usd_est"], 0.1523, places=4)

    def test_families_definitions_messages_and_mcp(self) -> None:
        fam = {f["family"]: f for f in self.tb["by_family"]}
        self.assertEqual((fam["Read"]["tokens_added"], fam["Read"]["tokens_reread"]), (2900, 4000))
        self.assertEqual((fam["mcp:linear/get_issue"]["tokens_added"], fam["mcp:linear/get_issue"]["tokens_reread"]), (800, 1600))
        self.assertEqual(fam["Read"]["allocated"], {"uncached_input": 2900, "output": 200, "known_for": 2,
                                                     "uncached_input_known_for": 2, "output_known_for": 2})
        self.assertEqual((fam["Agent"]["calls"], fam["Agent"]["measured_calls"]), (1, 0))
        d = fam["definitions"]
        self.assertTrue(d["estimate"])
        self.assertEqual((d["tokens_added"], d["tokens_reread"]), (6000, 18000))       # 24 000 o / 4, relus par 4 requetes
        self.assertEqual((fam["messages"]["tokens_added"], fam["messages"]["tokens_reread"]), (400, 0))
        self.assertEqual((fam["unattributed"]["tokens_added"], fam["unattributed"]["tokens_reread"]), (200, 200))
        mcp = {r["server"]: r for r in self.tb["by_mcp_server"]}
        self.assertEqual((mcp["linear"]["calls"], mcp["linear"]["tokens_added"], mcp["linear"]["tokens_reread"]), (1, 800, 1600))
        self.assertEqual(mcp["linear"]["definitions"]["tools"], 5)
        self.assertEqual((mcp["linear"]["definitions"]["tokens_est"], mcp["linear"]["definitions"]["tokens_reread_est"]), (1000, 3000))
        tools = {r["tool"]: r for r in self.tb["by_tool"]}
        self.assertEqual(tools["mcp__linear__get_issue"]["tokens_added"], 800)
        top = self.tb["top_outputs"][0]
        self.assertEqual((top["key"].endswith("c1") or top["tool"] == "Read", top["tokens_reread"], top["later_requests"]), (True, 4000, 2))

    def test_mcp_families_are_never_cut_in_the_data(self) -> None:
        events = claude_session()
        for i in range(30):
            events += _call(f"x{i}", T0 + 7 * SEC + i, T0 + 7 * SEC + i + 1, tool=f"mcp__srv{i}__t", category=S.CAT_MCP,
                            mcp_server=f"srv{i}", mcp_tool="t")
        tb = TK.token_breakdown(build_session(events, self.cfg))
        self.assertEqual(sum(1 for f in tb["by_family"] if f["kind"] == "mcp"), 31)
        self.assertEqual(len(tb["by_mcp_server"]), 31)

    def test_cache_hit_ratio_and_rebuild_after_idle(self) -> None:
        cache = self.tb["cache"]
        self.assertAlmostEqual(cache["hit_ratio"], 27700 / 61500, places=4)
        self.assertEqual(cache["rebuilds_total"], 1)
        r = cache["rebuilds"][0]
        self.assertEqual((r["agent_id"], r["index"], r["cache_write_tokens"], r["input_tokens"]), ("main", 3, 12800, 14000))
        self.assertEqual(r["idle_gap_ms"], 394_000 - 2000)            # ecart entre releves moins la latence
        self.assertAlmostEqual(r["extra_cost_usd_est"], 12800 * (5 - 0.20) / 1e6, places=6)

    def test_context_compare_and_g_read_claude_requests(self) -> None:
        ctx = context_costs(self.view, self.cfg)
        self.assertIsNotNone(ctx)
        self.assertEqual((ctx["responses"], ctx["session_input_tokens"], ctx["calls_measured"]), (6, 61500, 3))
        self.assertEqual(ctx["added_tokens"], 3700)
        m = measure(self.view, self.cfg)
        self.assertEqual((m["responses"], m["input_tokens"], m["cached_input_tokens"]), (6, 61500, 27700))
        self.assertEqual((m["cache_write_input_tokens"], m["cache_write_known_responses"]), (29200, 6))
        # * Repli par position des demandes de compaction : rollouts Codex seulement.
        self.assertEqual(compaction_requests(self.view), {})
        main_calls = [c for c in self.view.calls if c.agent_key == "main" and c.tool_name != "Agent"]
        self.assertEqual(G._context_reread(main_calls), 10000)            # une requete emettrice, comptee une fois
        self.assertEqual(family_key(next(c for c in self.view.calls if c.mcp_server)), "mcp:linear/get_issue")

    def test_stats_report_and_markdown(self) -> None:
        st = compute_stats(self.view, self.cfg)
        tools = {t["tool"]: t for t in st["tools"]}
        self.assertEqual((tools["Read"]["tokens_added"], tools["Read"]["tokens_reread"], tools["Read"]["tokens_allocated"]),
                         (2900, 4000, 3100))
        self.assertIsNone(tools["Agent"]["tokens_added"])
        self.assertIn("mesure depuis les transcripts Claude", st["usage"]["status"])
        self.assertIn("aucune estimation", st["usage"]["kinds"]["estimated"])
        report = build_report(self.view, st, coverage_matrix(self.view), [], self.cfg, {}, None)
        self.assertEqual(report["tokens"]["totals"]["total"], 34700)
        call = next(c for c in report["calls"] if c["tool"] == "Read" and c["agent"] == "main")
        self.assertEqual((call["start_ns"], call["usage"]["consumer_index"], call["model_observed"]), (T0 + int(1.2 * SEC), 1, None))
        self.assertTrue(all("ns" in m for m in report["markers"]))
        self.assertEqual(next(m for m in report["markers"] if m["phase"] == S.PHASE_USAGE)["model"], "claude-opus-5-5")
        json.dumps(report)
        md = render_markdown(report)
        self.assertIn("## Tokens : ou ils partent", md)
        self.assertIn("Cout **estime**", md)
        self.assertIn("| mcp:linear/get_issue |", md)


class FallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_agent_tool_usage_is_last_request_only_and_out_of_totals(self) -> None:
        events = [_ev(S.PHASE_SESSION_START, T0, session_meta={"model": "claude-opus-5-5"}),
                  _resp(None, 0, T0 + SEC, 1000, 0, 0, 10, "claude-opus-5-5")]
        events += _call("ag", T0 + 2 * SEC, T0 + 9 * SEC, tool="Agent", category=S.CAT_AGENT,
                        usage={"scope": "agent", "source": "claude-code:Agent.tool_response", "agent_id": "a1",
                               "input_tokens": 50, "output_tokens": 40, "cache_read_tokens": 4000, "cache_creation_tokens": 10},
                        evidence_end={"spawned_agent_id": "a1"})
        events += _call("s1", T0 + 3 * SEC, T0 + 4 * SEC, agent_id="a1", agent_type="Explore")
        view = build_session(events, self.cfg)
        a1 = next(a for a in view.agent_infos if a.agent_id == "a1")
        self.assertEqual(a1.usage_basis, AGENT_USAGE_LAST_REQUEST)
        tb = TK.token_breakdown(view)
        self.assertEqual([r["agent_id"] for r in tb["by_agent"]], ["main"])
        last = tb["totals"]["last_request_only"]
        self.assertEqual((last[0]["agent_id"], last[0]["uncached_input"], last[0]["output"]), ("a1", 60, 40))
        self.assertEqual(last[0]["basis"], AGENT_USAGE_LAST_REQUEST)
        self.assertEqual(tb["totals"]["total"], 1010)
        self.assertIn("derniere requete seulement", tb["provenance"])

    def test_old_claude_import_main_and_subagent_totals(self) -> None:
        events = [_ev(S.PHASE_SESSION_START, T0, session_meta={"model": "claude-sonnet-4-5-20250929"}),
                  _ev(S.PHASE_SUBAGENT_START, T0 + SEC, agent_id="a9", session_meta={"agent_type": "Explore"}),
                  _ev(S.PHASE_USAGE, T0 + 5 * SEC,
                      usage={"scope": "session", "source": "claude-code:transcript", "requests": 3, "input_tokens": 500,
                             "cache_creation_tokens": 2000, "cache_read_tokens": 10000, "output_tokens": 300,
                             "total_tokens": 12800},
                      session_meta={"agents": {"a9": {"input_tokens": 100, "cache_creation_tokens": 400,
                                                      "cache_read_tokens": 1000, "output_tokens": 50, "requests": 2}}})]
        events += _call("c", T0 + 2 * SEC, T0 + 3 * SEC)
        view = build_session(events, self.cfg)
        tb = TK.token_breakdown(view)
        rows = {r["agent_id"]: r for r in tb["by_agent"]}
        self.assertEqual((rows["main"]["source"], rows["main"]["uncached_input"], rows["main"]["cache_write"]), ("transcript", 2500, 2000))
        self.assertEqual((rows["a9"]["source"], rows["a9"]["uncached_input"], rows["a9"]["output"]), ("agent_transcript", 500, 50))
        self.assertEqual(tb["totals"]["split"]["subagents"]["total"], 550)
        a9 = next(a for a in view.agent_infos if a.agent_id == "a9")
        self.assertEqual(a9.usage["scope"], "agent_transcript")
        # * Total sans releve par requete : tarif de base (prix de sonnet-4-5), ecriture de duree inconnue en fourchette.
        self.assertIsNotNone(tb["totals"]["cost_usd_est"])
        self.assertEqual(tb["cache"]["rebuilds"], [])
        st = compute_stats(view, self.cfg)
        self.assertIn("creation de cache 2000", st["usage"]["status"])

    def test_codex_thread_totals_and_spawn_allocation_is_never_agent_tokens(self) -> None:
        cx = CLIENT_CODEX
        events = [_ev(S.PHASE_SESSION_START, T0, client=cx, session_meta={"model": "gpt-6.1-sol"}),
                  _resp(None, 0, T0 + SEC, 100000, 80000, None, 1000, "gpt-6.1-sol", source="codex:rollout", client=cx),
                  _resp(None, 1, T0 + 2 * SEC, 300000, 250000, None, 2000, "gpt-6.1-sol", source="codex:rollout", client=cx),
                  _ev(S.PHASE_USAGE, T0 + 3 * SEC, client=cx,
                      usage={"scope": "thread", "source": "codex:rollout", "thread_id": "s1", "agent_id": None, "requests": 2,
                             "input_tokens": 400000, "cached_input_tokens": 330000, "output_tokens": 3000}),
                  _ev(S.PHASE_SUBAGENT_START, T0 + 4 * SEC, client=cx, agent_id="kid", session_meta={"agent_type": "worker"}),
                  _ev(S.PHASE_SUBAGENT_START, T0 + 4 * SEC, client=cx, agent_id="nodata", session_meta={"agent_type": "worker"}),
                  _ev(S.PHASE_USAGE, T0 + 9 * SEC, client=cx, agent_id="kid",
                      usage={"scope": "thread", "source": "codex:rollout", "thread_id": "t-kid", "agent_id": "kid",
                             "requests": 5, "input_tokens": 50000, "cached_input_tokens": 30000, "output_tokens": 500})]
        for cid, kid in (("sp1", "kid"), ("sp2", "nodata")):
            events += _call(cid, T0 + 3 * SEC, T0 + 3 * SEC + 1, tool="spawn_agent", category=S.CAT_AGENT, client=cx,
                            usage=_alloc(70, 30, 1, "main-r0", 100000, source="codex:rollout"),
                            evidence_end={"collab_receivers": [kid]})
        view = build_session(events, self.cfg)
        infos = {a.agent_id: a for a in view.agent_infos}
        self.assertEqual(infos["kid"].usage["scope"], "thread")
        self.assertIsNone(infos["nodata"].usage, "la part de l'appel de lancement n'est pas les tokens de l'agent")
        cells = agent_cells({"agent_labels": {}}, {**infos["nodata"].__dict__, "usage": {"scope": "call", "output_tokens": 30}})
        self.assertEqual(cells["tokens"], "non rapportes")
        tb = TK.token_breakdown(view)
        rows = {r["agent_id"]: r for r in tb["by_agent"]}
        self.assertEqual(set(rows), {"main", "kid"})
        self.assertEqual((rows["main"]["source"], rows["main"]["total"]), ("responses", 70000 + 3000))
        self.assertEqual((rows["kid"]["source"], rows["kid"]["total"]), ("thread", 20500))
        self.assertIn("nodata", tb["totals"]["agents_without_tokens"])
        # * gpt-6.1-sol : 2e requete au-dela de 272 000 tokens d'entree -> tarif long contexte.
        self.assertAlmostEqual(rows["main"]["cost_usd_est"], 0.058 + 0.28, places=6)
        self.assertEqual(rows["kid"]["cost_usd_est"], None)            # modele du sous-agent inconnu : sans prix
        self.assertEqual(tb["totals"]["unpriced_tokens"], 20000 + 30000 + 500)

    def test_slice_does_not_double_count(self) -> None:
        view = build_session(claude_session(), self.cfg)
        part = slice_view(view, T0 + int(3.5 * SEC), None)
        tb = TK.token_breakdown(part)
        t = tb["totals"]
        self.assertEqual((t["uncached_input"], t["output"]), (16800 + 7000, 550 + 150))
        self.assertEqual({r["source"] for r in tb["by_agent"]}, {"responses"})

    def test_no_data_never_raises(self) -> None:
        view = build_session([_ev(S.PHASE_SESSION_START, T0)] + _call("c", T0 + SEC, T0 + 2 * SEC), self.cfg)
        tb = TK.token_breakdown(view)
        self.assertFalse(tb["measured"])
        self.assertEqual((tb["totals"]["total"], tb["totals"]["cost_usd_est"], tb["cache"]["hit_ratio"]), (0, None, None))
        json.dumps(tb)


class CacheRebuildTests(unittest.TestCase):
    """Reconstructions du cache : Codex (aucune ecriture rapportee) et repartition 5 min / 1 h de Claude."""

    def test_codex_cache_miss_after_a_pause_is_a_rebuild(self) -> None:
        # * Scenario de la session 01a08b74 (gpt-6-astra) : apres 15,5 h de pause, deux requetes de ~154 000 tokens
        #   sans aucune lecture en cache ; Codex ecrit `cache_write_input_tokens` a 0 sur chaque reponse.
        cx, m, src = CLIENT_CODEX, "gpt-6-astra", "codex:rollout"
        h = 3600 * SEC
        events = [_ev(S.PHASE_SESSION_START, T0, client=cx, session_meta={"model": m}),
                  _resp(None, 0, T0 + SEC, 150000, 0, 0, 500, m, source=src, client=cx),
                  _resp(None, 1, T0 + 60 * SEC, 154036, 153600, 0, 500, m, source=src, client=cx),
                  _resp(None, 2, T0 + 60 * SEC + int(15.5 * h), 154194, 0, 0, 500, m, source=src, client=cx),
                  _resp(None, 3, T0 + 60 * SEC + int(16.2 * h), 154445, 0, 0, 500, m, source=src, client=cx),
                  _resp(None, 4, T0 + 60 * SEC + int(16.3 * h), 155000, 154000, 0, 500, m, source=src, client=cx),
                  # * compaction : premiere requete d'une nouvelle fenetre, jamais une reconstruction
                  _resp(None, 5, T0 + 60 * SEC + int(16.4 * h), 30000, 0, 0, 500, m, source=src, client=cx, window=1),
                  # * entree sous le prefixe minimal mis en cache : rien a relire, pas une reconstruction
                  _resp("k", 0, T0 + 2 * SEC, 800, 0, 0, 10, m, source=src, client=cx),
                  _resp("k", 1, T0 + 3 * SEC, 900, 0, 0, 10, m, source=src, client=cx)]
        cache = TK.token_breakdown(build_session(events, {}))["cache"]
        self.assertEqual((cache["rebuilds_total"], cache["rebuilds_by_kind"]), (2, {"read_drop": 2}))
        by_index = {r["index"]: r for r in cache["rebuilds"]}
        self.assertEqual(set(by_index), {2, 3})
        self.assertEqual((by_index[2]["cache_write_tokens"], by_index[2]["previous_input_tokens"]), (154036, 154036))
        self.assertEqual(by_index[3]["cache_write_tokens"], 154194)
        self.assertEqual(by_index[2]["kind"], "read_drop")
        # * prefixe renvoye hors cache x (tarif d'entree 10 - tarif de lecture 1) par million
        self.assertAlmostEqual(by_index[2]["extra_cost_usd_est"], 154036 * 9 / 1e6, places=6)
        self.assertEqual(by_index[2]["extra_cost_usd_low"], by_index[2]["extra_cost_usd_high"])
        self.assertAlmostEqual(cache["rebuild_extra_cost_usd_est"], (154036 + 154194) * 9 / 1e6, places=6)
        self.assertEqual(cache["rebuild_write_tokens"], 154036 + 154194)

    def test_codex_old_rollout_without_cache_write_field(self) -> None:
        # * Rollouts plus anciens : champ d'ecriture absent (None) ; meme regle de chute de lecture.
        cx, m, src = CLIENT_CODEX, "gpt-6.1-sol", "codex:rollout"
        events = [_resp(None, 0, T0 + SEC, 40000, 0, None, 10, m, source=src, client=cx),
                  _resp(None, 1, T0 + 2 * SEC, 41000, 39000, None, 10, m, source=src, client=cx),
                  _resp(None, 2, T0 + 9000 * SEC, 42000, 10000, None, 10, m, source=src, client=cx)]
        cache = TK.token_breakdown(build_session(events, {}))["cache"]
        self.assertEqual(cache["rebuilds_total"], 1)
        self.assertEqual(cache["rebuilds"][0]["cache_write_tokens"], 41000 - 10000)

    def test_claude_rebuild_uses_the_1h_write_rate_when_the_split_is_known(self) -> None:
        # * Scenario de la session 3cf06b60 : le fil principal ecrit dans le cache d'une heure ; la reconstruction de
        #   193 587 tokens coute 193 587 x (8 - 0,2) / 1e6 (opus-5-5), pas le tarif 5 min (0,929218 avant correction).
        m = "claude-opus-5-5"
        events = [_ev(S.PHASE_SESSION_START, T0, session_meta={"model": m}),
                  _resp(None, 0, T0 + SEC, 50000, 0, 50000, 100, m, cache_write_5m=0, cache_write_1h=50000),
                  _resp(None, 1, T0 + 20000 * SEC, 244899, 51312, 193587, 100, m, cache_write_5m=0, cache_write_1h=193587),
                  # * sous-agent sans repartition connue : fourchette tarif court - tarif long
                  _resp("a1", 0, T0 + 2 * SEC, 9000, 0, 9000, 10, "claude-haiku-4-5"),
                  _resp("a1", 1, T0 + 9000 * SEC, 48000, 8000, 40000, 10, "claude-haiku-4-5")]
        tb = TK.token_breakdown(build_session(events, {}))
        cache = tb["cache"]
        rows = {r["agent_id"]: r for r in cache["rebuilds"]}
        self.assertEqual(rows["main"]["kind"], "write")
        self.assertAlmostEqual(rows["main"]["extra_cost_usd_est"], 1.509979, places=6)
        self.assertEqual(rows["main"]["extra_cost_usd_low"], rows["main"]["extra_cost_usd_high"])
        self.assertAlmostEqual(rows["a1"]["extra_cost_usd_low"], 40000 * (1.25 - 0.10) / 1e6, places=6)
        self.assertAlmostEqual(rows["a1"]["extra_cost_usd_high"], 40000 * (2 - 0.10) / 1e6, places=6)
        self.assertAlmostEqual(rows["a1"]["extra_cost_usd_est"], 40000 * (1.625 - 0.10) / 1e6, places=6)
        self.assertAlmostEqual(cache["rebuild_extra_cost_usd_low"], 1.509979 + 0.046, places=6)
        self.assertAlmostEqual(cache["rebuild_extra_cost_usd_high"], 1.509979 + 0.076, places=6)
        # * La section des couts prise au meme tarif d'une heure : cout exact (bas = haut) pour le fil principal.
        main = next(r for r in tb["by_agent"] if r["agent_id"] == "main")
        self.assertEqual(main["cost_usd_low"], main["cost_usd_high"])

    def test_compaction_request_takes_no_window_slot(self) -> None:
        # * Scenario des sessions 3cf06b60 et 064311fe : les demandes de compaction (model_call de Claude Code, ni rang
        #   ni fenetre) etaient classees avant la requete 0 dans la fenetre 0 ; l'ecriture initiale du cache de la
        #   requete 0 (52 924 sur 104 236) devenait une reconstruction de 0,41 $, pause 0 s.
        m = "claude-opus-5-5"

        def model_call(rid: str, ns: int, inp: int, cached: int, write: int) -> dict[str, Any]:
            return _ev(S.PHASE_USAGE, ns, model=m, hook_event_name="transcript_model_call_usage",
                       usage={"scope": "response", "source": SRC, "thread_id": "s1", "agent_id": None,
                              "format": "claude_message", "index": None, "response_id": rid, "window": None,
                              "model_call_source": "compact", "compaction": True, "input_tokens": inp,
                              "cached_input_tokens": cached, "cache_write_input_tokens": write, "output_tokens": 9000,
                              "reasoning_output_tokens": 0, "cache_write_5m": write, "cache_write_1h": 0})

        events = [_ev(S.PHASE_SESSION_START, T0, session_meta={"model": m}),
                  _resp(None, 0, T0 + SEC, 104236, 0, 52924, 100, m, cache_write_5m=52924, cache_write_1h=0),
                  _resp(None, 1, T0 + 5 * SEC, 106000, 104000, 2000, 100, m, cache_write_5m=2000, cache_write_1h=0),
                  # * demande de compaction : grosse ecriture, juste avant une vraie reconstruction apres une pause
                  model_call("req_c1", T0 + 3000 * SEC, 120000, 1000, 119000),
                  _resp(None, 2, T0 + 3010 * SEC, 110000, 4000, 106000, 100, m, cache_write_5m=106000, cache_write_1h=0)]
        tb = TK.token_breakdown(build_session(events, {}))
        cache = tb["cache"]
        # * Seule la requete 2 reconstruit ; sa pause se mesure depuis la requete 1, pas depuis la compaction.
        self.assertEqual([(r["index"], r["window"]) for r in cache["rebuilds"]], [(2, 0)])
        self.assertEqual(cache["rebuilds"][0]["idle_gap_ms"], 3005_000)
        # * La compaction compte toujours dans le taux de lecture, les requetes, les totaux et les couts.
        self.assertEqual(cache["requests"], 4)
        self.assertAlmostEqual(cache["hit_ratio"], (104000 + 1000 + 4000) / (104236 + 106000 + 120000 + 110000), places=4)
        self.assertEqual(tb["totals"]["requests"], 4)
        self.assertEqual(tb["totals"]["cache_write"], 52924 + 2000 + 119000 + 106000)
        without = TK.token_breakdown(build_session(events[:3] + events[4:], {}))["totals"]
        self.assertGreater(tb["totals"]["cost_usd_est"], without["cost_usd_est"])


class AllocationPartsTests(unittest.TestCase):
    def test_input_share_is_summed_without_the_output_share(self) -> None:
        # * Scenario de la session 01a11536 : appel Codex dont la reponse emettrice n'est pas reliee (sortie inconnue) ;
        #   sa part d'entree calculee entrait dans les appels mais pas dans les tableaux par outil.
        cx, src = CLIENT_CODEX, "codex:rollout"
        events = [_ev(S.PHASE_SESSION_START, T0, client=cx, session_meta={"model": "gpt-6.1-sol"}),
                  _resp(None, 0, T0 + SEC, 20000, 0, None, 100, "gpt-6.1-sol", source=src, client=cx),
                  _resp(None, 1, T0 + 5 * SEC, 23000, 19000, None, 100, "gpt-6.1-sol", source=src, client=cx),
                  _ev(S.PHASE_USAGE, T0 + 6 * SEC, client=cx,
                      usage={"scope": "thread", "source": src, "thread_id": "s1", "agent_id": None, "requests": 2,
                             "input_tokens": 43000, "cached_input_tokens": 19000, "output_tokens": 200})]
        events += _call("e1", T0 + 2 * SEC, T0 + 3 * SEC, tool="Bash", category=S.CAT_SHELL, client=cx,
                        usage=_alloc(1500, 60, 1, "main-r0", 20000, source=src))
        orphan = {**_alloc(2500, 0, 1, "main-r0", 20000, source=src), "output_tokens": None, "emitter_request_id": None}
        events += _call("e2", T0 + 2 * SEC, T0 + 4 * SEC, tool="Bash", category=S.CAT_SHELL, client=cx, usage=orphan)
        view = build_session(events, {})
        tb = TK.token_breakdown(view)
        bash = next(r for r in tb["by_tool"] if r["tool"] == "Bash")
        self.assertEqual(bash["allocated"], {"uncached_input": 4000, "output": 60, "known_for": 2,
                                             "uncached_input_known_for": 2, "output_known_for": 1})
        self.assertEqual(TK.allocation_counts(view), {"any": 2, "input": 2, "output": 1})
        text = compute_stats(view, {})["usage"]["kinds"]["allocated"]
        self.assertIn("2/2 appels ont une part CALCULEE", text)
        self.assertIn("part d'entree sommee pour 2 appel(s), part de sortie pour 1", text)


class PerformanceTests(unittest.TestCase):
    def test_three_thousand_calls(self) -> None:
        events: list[dict[str, Any]] = [_ev(S.PHASE_SESSION_START, T0, client=CLIENT_CODEX, session_meta={"model": "gpt-6.1-sol"})]
        inp = 20000
        for i in range(3000):
            t = T0 + i * SEC
            events.append(_resp(None, i, t, inp, inp - 500, None, 100, "gpt-6.1-sol", source="codex:rollout", client=CLIENT_CODEX,
                                window=i // 500))
            tool, cat, extra = (("mcp__s__t", S.CAT_MCP, {"mcp_server": "s", "mcp_tool": "t"}) if i % 3 == 0
                                else ("shell", S.CAT_SHELL, {"params": {"shell_heads": ["rg"]}}))
            events += _call(f"c{i}", t + 1000, t + 2000, tool=tool, category=cat, client=CLIENT_CODEX, output_size_bytes=1000,
                            usage=_alloc(400, 100, i + 1, f"main-r{i}", inp, source="codex:rollout"), **extra)
            inp += 600 if (i + 1) % 500 else -inp + 20000
        view = build_session(events, {})
        start = time.perf_counter()
        tb = TK.token_breakdown(view)
        elapsed = time.perf_counter() - start
        self.assertTrue(tb["measured"])
        self.assertEqual(len(view.calls), 3000)
        self.assertLess(elapsed, 2.0, f"{elapsed * 1000:.0f} ms")       # * cible 200 ms ; marge pour les machines lentes
        print(f"\n  token_breakdown 3000 appels : {elapsed * 1000:.0f} ms", end=" ")


if __name__ == "__main__":
    unittest.main()
