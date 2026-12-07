"""Taches repetitives a outiller (reports/proposals.py) : formes compactes d'une session, motifs entre sessions (suites,
chaines MCP, commandes, consignes, delegations), etapes mecaniques ou de jugement, gains estimes, classement, brouillons
qui n'ecrasent rien, rapport `proposals` et section des tendances.

Donnees synthetiques uniquement (Synth, appels construits a la main, formes ecrites a la main).
"""

from __future__ import annotations

import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import CLIENT_CODEX
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, Marker, SessionView, build_session
from agentwatch.detectors import automation_candidates as D
from agentwatch.reports import proposals as P
from agentwatch.reports import savings as SV
from agentwatch.reports import trends as TR
from agentwatch.reports.feedback import load_feedback
from agentwatch.selftest import Synth
from tests.test_analysis_savings import MODEL, _session
from tests.test_analysis_tokens import _alloc
from agentwatch.reports.tokens import cost_of

T0 = 1_800_000_000_000_000_000
NOW = T0 + 86_400 * 1_000_000_000


# ---------------------------------------------------------------------------------------------- aides
def _sig(values: list[int]) -> str:
    """Signature MinHash ecrite a la main : 32 valeurs de 16 bits en hexadecimal (128 caracteres)."""
    return "".join(f"{v & 0xFFFF:04x}" for v in values)


BASE_SIG = _sig(list(range(32)))
NEAR_SIG = _sig([1000 + i if i < 8 else i for i in range(32)])        # 24 / 32 valeurs egales : ~0,75
FAR_SIG = _sig([5000 + i for i in range(32)])


def _code(content: str = "aaaaaa", cv: int = 0, target: str = "tttttt", tv: int = 1, bits: int = 1,
          lo: int = 1, hi: int = 1) -> str:
    return f"{content}:{cv}:{target}:{tv}:{bits}:{lo}:{hi}"


def _sv(low: int | None = None, high: int | None = None, t_low: int | None = None, t_high: int | None = None) -> list[Any]:
    return P._pack({"uncached_low": low, "uncached_high": high, "total_low": low, "total_high": high,
                    "time_ms_low": t_low, "time_ms_high": t_high})


def _shape(sid: str, *, client: str = CLIENT_CODEX, project: str = "/p", day: int = 1, **parts: Any) -> dict[str, Any]:
    out = {"version": P.SHAPES_VERSION, "client": client, "session_id": sid, "project": project, "model": "m",
           "first_ns": None, "last_ns": None, "first_time": f"2026-12-0{day}T08:00:00Z",
           "last_time": f"2026-12-0{day}T09:00:00Z", "calls": 10, "shapes": [], "tools": {}, "sequences": [],
           "chains": [], "commands": [], "paragraphs": [], "delegations": [], "dropped": {}, "error": None}
    out.update(parts)
    return out


def _chain(tools: list[str], n: int = 1, srv: str = "docs", steps: list[str] | None = None,
           sv: list[Any] | None = None) -> dict[str, Any]:
    return {"srv": srv, "g": tools, "n": n, "rt": n * (len(tools) - 1), "s": steps or [_code() for _ in tools],
            "sv": sv or _sv(10 * n, 20 * n)}


def _chains_in(count: int, *entries: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
    return [_shape(f"s{i}", day=i + 1, chains=[dict(e) for e in entries], **kw) for i in range(count)]


def _keys(patterns: list[dict[str, Any]]) -> list[str]:
    return [p["label"] for p in patterns]


# ---------------------------------------------------------------------------------------------- n-grammes (detecteur D)
class NgramHelperTests(unittest.TestCase):
    def test_ngram_index_positions_in_order(self) -> None:
        idx = D.ngram_index(["a", "b", "a", "b", "c"], 2)
        self.assertEqual(idx[("a", "b")], [0, 2])
        self.assertEqual(idx[("b", "c")], [3])
        self.assertEqual(D.ngram_index(["a"], 2), {})

    def test_non_overlapping_keeps_first_fit(self) -> None:
        self.assertEqual(D.non_overlapping([0, 1, 2, 4], 2), [0, 2, 4])
        self.assertEqual(D.non_overlapping([0, 1, 2], 3), [0])
        self.assertEqual(D.non_overlapping([], 2), [])


# ---------------------------------------------------------------------------------------------- savings.estimate_composition
class CompositionEstimateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(Path(self.tmp.name))
        self.view = build_session(_session(), self.cfg)
        self.k = {c.call_id: c for c in self.view.calls}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_low_is_text_high_is_larger_emitter_output(self) -> None:
        # * c1 : part de sortie 60 a l'import ; c2 : 50. Texte : 100 et 20 tokens.
        est = SV.estimate_composition(self.view, [(self.k["c1"], 100), (self.k["c2"], 20)], basis="fixture")
        self.assertEqual(est["mode"], "compose")
        self.assertEqual((est["uncached_low"], est["uncached_high"]), (120, 150))
        self.assertEqual((est["cached_low"], est["cached_high"]), (0, 0))
        self.assertIsNone(est["time_ms_low"])
        parts = {"uncached_input": 0, "cached_input": 0, "output": 120, "cache_write": None, "complete": True}
        self.assertAlmostEqual(est["cost_usd_low"], cost_of(parts, MODEL, per_request=False)["low"], places=6)
        self.assertEqual(est["coverage"]["text_known"], 2)
        self.assertIn("estimation", est["method"])

    def test_unknown_text_keeps_high_from_allocation_only(self) -> None:
        est = SV.estimate_composition(self.view, [(self.k["c1"], None)])
        self.assertIsNone(est["uncached_low"])
        self.assertEqual(est["uncached_high"], 60)

    def test_nothing_known_is_not_estimable(self) -> None:
        bare = build_session([e for e in _session() if e.get("phase") != S.PHASE_USAGE and not e.get("usage")], self.cfg)
        est = SV.estimate_composition(bare, [(c, None) for c in bare.calls])
        self.assertIsNone(est["uncached_high"])
        self.assertIn("non chiffrable", est["method"])

    def test_never_raises(self) -> None:
        with mock.patch.object(SV, "_allocation", side_effect=RuntimeError("boom")):
            est = SV.estimate_composition(self.view, [(self.k["c1"], 10)])
        self.assertIn("erreur interne", est["method"])

    def test_allocation_fixture_is_the_one_used(self) -> None:
        self.assertEqual(_alloc(1, 60, 1, "main-r0", 10)["output_tokens"], 60)


# ---------------------------------------------------------------------------------------------- session_shapes (Synth)
class SessionShapesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = load_config(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def synth(self, sid: str = "s0", client: str | None = None) -> Synth:
        s = Synth(self.home, session_id=sid, cfg=self.cfg, **({"client": client} if client else {}))
        s.session_start()
        s.user_prompt("go")
        return s

    def shapes(self, s: Synth) -> dict[str, Any]:
        s.stop()
        sh = P.session_shapes(s.view(), self.cfg)
        self.assertIsNone(sh["error"])
        json.dumps(sh)
        return sh

    def docs_chain(self, s: Synth, q: str = "x") -> None:
        s.mcp("docs", "catalog", {})
        s.mcp("docs", "search", {"query": q})
        s.mcp("docs", "read", {"doc_id": f"d-{q}", "start_line": 1})

    def test_chain_entry_per_server(self) -> None:
        s = self.synth()
        self.docs_chain(s)
        sh = self.shapes(s)
        full = [e for e in sh["chains"] if e["g"] == ["catalog", "search", "read"]]
        self.assertEqual(len(full), 1)
        self.assertEqual((full[0]["srv"], full[0]["n"], full[0]["rt"]), ("docs", 1, 2))
        self.assertEqual(len(full[0]["s"]), 3)
        self.assertEqual(set(sh["tools"]), {"docs/catalog", "docs/search", "docs/read"})
        self.assertEqual(sh["tools"]["docs/search"]["keys"], {"query": "string"})
        # * Une suite faite des seuls outils d'un serveur releve des chaines, pas des suites d'appels.
        self.assertEqual(sh["sequences"], [])

    def test_no_occurrence_when_steps_leave_in_one_response(self) -> None:
        s = self.synth()
        s.response_gap_ms = 50
        self.docs_chain(s)
        s.response_gap_ms = 3000
        self.assertEqual(self.shapes(s)["chains"], [])

    def test_edit_cuts_the_sequence(self) -> None:
        s = self.synth()
        s.read("a.py"); s.bash("pytest -q tests/test_a.py")
        s.edit("x.py", "old", "new")
        s.read("b.py"); s.bash("pytest -q tests/test_b.py")
        sh = self.shapes(s)
        self.assertTrue(sh["sequences"])
        self.assertTrue(all(len(e["g"]) == 2 for e in sh["sequences"]), sh["sequences"])
        self.assertEqual([e["n"] for e in sh["sequences"]], [2])

    def test_coordination_calls_are_skipped(self) -> None:
        s = self.synth()
        s.read("a.py")
        s.call("TodoWrite", {"todos": [{"content": "x", "status": "pending"}]}, {"oldTodos": [], "newTodos": []})
        s.bash("pytest -q tests/test_a.py")
        sh = self.shapes(s)
        self.assertFalse(any("TodoWrite" in shape for shape in sh["shapes"]))
        self.assertEqual([len(e["g"]) for e in sh["sequences"]], [2])

    def test_consecutive_identical_shapes_form_one_step(self) -> None:
        s = self.synth()
        s.read("a.py"); s.read("b.py"); s.bash("pytest -q tests/test_a.py")
        sh = self.shapes(s)
        entry = next(e for e in sh["sequences"] if len(e["g"]) == 2)
        self.assertTrue(entry["s"][0].endswith(":2:2"), entry["s"][0])     # * repetee 2 fois
        self.assertTrue(entry["s"][1].endswith(":1:1"))

    def test_repeated_long_command_is_kept_by_op_key(self) -> None:
        s = self.synth(client=CLIENT_CODEX)
        cmd = "python tools/convert_dataset.py --input data/raw/batch.csv --output data/clean/batch.json --strict --verbose"
        s.bash(cmd); s.bash(cmd)
        s.bash("cat " + "very/long/path/" * 8 + "file.txt")         # * simple lecture : jamais un script
        sh = self.shapes(s)
        self.assertEqual(len(sh["commands"]), 1)
        row = sh["commands"][0]
        self.assertEqual((row["n"], row["chars"]), (2, len(cmd)))
        self.assertEqual(len(row["h"]), 16)
        self.assertLessEqual(len(row["label"]), 60)
        self.assertNotIn(cmd, json.dumps(sh))      # * libelle tronque, empreinte : jamais la commande entiere

    def test_short_command_is_ignored(self) -> None:
        s = self.synth(client=CLIENT_CODEX)
        s.bash("python run.py"); s.bash("python run.py")
        self.assertEqual(self.shapes(s)["commands"], [])

    def test_same_delegation_prompt_is_grouped(self) -> None:
        s = self.synth()
        s.agent_run("Explore", lambda: s.read("a.py"), agent_id="a1")
        s.agent_run("Explore", lambda: s.read("b.py"), agent_id="a2")
        rows = self.shapes(s)["delegations"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["type"], rows[0]["tool"], rows[0]["n"]), ("Explore", "Agent", 2))

    def test_paragraph_signatures_of_user_and_orchestrator_messages(self) -> None:
        def msg(mid: str, role: str, sigs: list[str], sizes: list[int], agent: str | None = None) -> Marker:
            return Marker(S.PHASE_MESSAGE, T0, None, agent, meta={"role": role, "message_id": mid,
                                                                   "paragraph_sigs": sigs, "paragraph_chars": sizes})
        view = SessionView(client=CLIENT_CODEX, session_id="p", markers=[
            msg("m1", "user", [BASE_SIG, FAR_SIG], [300, 20]),          # * paragraphe court : ignore
            msg("m1", "user", [BASE_SIG], [300]),                       # * meme message vu deux fois
            msg("m2", "user", [BASE_SIG], [300]),
            msg("m3", "user", [NEAR_SIG], [500], agent="sub-1"),        # * message d'un sous-agent : ignore
            msg("m4", "agent_instruction", [NEAR_SIG], [500]),
            msg("m5", "assistant", [FAR_SIG], [900]),                   # * reponse du modele : ignoree
            msg("m6", "user", ["abc"], [900]),                          # * signature mal formee
        ])
        sh = P.session_shapes(view, self.cfg)
        rows = {r["sig"]: r for r in sh["paragraphs"]}
        self.assertEqual(set(rows), {BASE_SIG, NEAR_SIG})
        self.assertEqual((rows[BASE_SIG]["n"], rows[BASE_SIG]["role"], rows[BASE_SIG]["chars"]), (2, "user", 300))
        self.assertEqual(rows[NEAR_SIG]["role"], "agent_instruction")

    def test_empty_view(self) -> None:
        sh = P.session_shapes(SessionView(client=CLIENT_CODEX, session_id="e"))
        self.assertEqual((sh["calls"], sh["sequences"], sh["chains"], sh["commands"]), (0, [], [], []))
        self.assertIsNone(sh["error"])
        self.assertEqual(sh["version"], P.SHAPES_VERSION)

    def test_never_raises(self) -> None:
        with mock.patch.object(P, "_sequences", side_effect=RuntimeError("boom")):
            sh = P.session_shapes(SessionView(client=CLIENT_CODEX, session_id="e"))
        self.assertIn("erreur interne", sh["error"])
        json.dumps(sh)


def _big_view(n_calls: int = 3000) -> SessionView:
    """Grosse session variee construite a la main (MCP sur 3 serveurs, lectures, commandes longues, delegations,
    consignes signees) pour borner la taille des formes."""
    rng = random.Random(7)
    servers = {srv: [f"tool_{i}" for i in range(12)] for srv in ("docs", "jobs", "files")}
    exts = [".py", ".md", ".json", ".txt", ".toml", ".yaml"]
    calls: list[Call] = []
    ns = T0
    for i in range(n_calls):
        common: dict[str, Any] = dict(key=f"k{i}", client=CLIENT_CODEX, session_id="big", seq=i, turn_index=i // 40,
                                      call_id=f"c{i}", status=S.STATUS_SUCCESS if rng.random() < 0.9 else S.STATUS_ERROR,
                                      start_ns=ns, end_ns=ns + 100_000_000)
        r = rng.random()
        if r < 0.5:
            srv = rng.choice(list(servers))
            tool = rng.choice(servers[srv])
            c = Call(**common, tool_name=f"mcp__{srv}__{tool}", category=S.CAT_MCP, mcp_server=srv, mcp_tool=tool,
                     op="mcp_read", op_params={"query": 1}, target_key=f"{srv}/{tool}",
                     params={"query": f"q{rng.randrange(50)}", "doc_id": f"d{i}"})
        elif r < 0.8:
            path = f"src/m{rng.randrange(30)}{rng.choice(exts)}"
            c = Call(**common, tool_name="Read", category=S.CAT_READ, op="read", op_target=path, op_key=f"read:{path}",
                     target=path, target_key=path, params={"file_path": path})
        elif r < 0.95:
            cmd = (f"python tools/run_{rng.randrange(60)}.py --input data/{rng.randrange(9)}.csv "
                   f"--output out/{rng.randrange(9)}.json --log-level debug --verbose")
            c = Call(**common, tool_name="exec_command", category=S.CAT_SHELL, op="unknown", op_key=f"cmd:/p::{cmd}",
                     target=cmd, target_kind="command", params={"command": cmd, "shell_heads": ["python"]})
        else:
            c = Call(**common, tool_name="collaboration.spawn_agent", category=S.CAT_AGENT,
                     params={"_fp": {"message": f"fp{rng.randrange(40):014d}"}, "agent_type": "worker"})
        calls.append(c)
        ns += 3_000_000_000
    markers = [Marker(S.PHASE_MESSAGE, T0 + j, None, None,
                      meta={"role": "user", "message_id": f"m{j}", "paragraph_chars": [400] * 3,
                            "paragraph_sigs": [_sig([rng.randrange(65536) for _ in range(32)]) for _ in range(3)]})
               for j in range(200)]
    return SessionView(client=CLIENT_CODEX, session_id="big", calls=calls, markers=markers, project_dir="/p",
                       first_ns=T0, last_ns=ns)


class ShapesSizeTests(unittest.TestCase):
    def test_big_session_stays_under_50_kb(self) -> None:
        view = _big_view()
        t0 = time.perf_counter()
        sh = P.session_shapes(view)
        elapsed = time.perf_counter() - t0
        self.assertIsNone(sh["error"])
        size = len(json.dumps(sh))
        self.assertLess(size, 50 * 1024, size)
        self.assertLess(elapsed, 10.0)
        st = P.DEFAULTS
        self.assertLessEqual(len(sh["sequences"]), st["max_sequences"])
        self.assertLessEqual(len(sh["chains"]), st["max_chains"])
        self.assertLessEqual(len(sh["commands"]), st["max_commands"])
        self.assertLessEqual(len(sh["paragraphs"]), st["max_paragraphs"])
        self.assertLessEqual(len(sh["delegations"]), st["max_delegations"])
        self.assertGreater(sum(sh["dropped"].values()), 0)
        self.assertTrue(sh["commands"] and sh["delegations"] and sh["paragraphs"] and sh["chains"] and sh["sequences"])

    def test_caps_follow_configuration(self) -> None:
        sh = P.session_shapes(_big_view(600), {"proposals": {"max_chains": 3, "max_sequences": 2, "max_commands": 1}})
        self.assertEqual((len(sh["chains"]), len(sh["sequences"]), len(sh["commands"])), (3, 2, 1))

    def test_settings_ignore_bad_values(self) -> None:
        st = P.settings({"proposals": {"max_len": "x", "top": True, "similarity": 0.7, "unknown": 1}})
        self.assertEqual((st["max_len"], st["top"], st["similarity"]), (4, 10, 0.7))
        self.assertNotIn("unknown", st)


# ---------------------------------------------------------------------------------------------- mine_patterns
class MinePatternsTests(unittest.TestCase):
    def test_min_sessions_threshold(self) -> None:
        shapes = _chains_in(2, _chain(["catalog", "search", "read"]))
        self.assertEqual(P.mine_patterns(shapes, 3), [])
        pats = P.mine_patterns(shapes, 2)
        self.assertEqual(len(pats), 1)
        self.assertEqual((pats[0]["sessions"], pats[0]["occurrences"]), (2, 2))

    def test_contract_fields(self) -> None:
        p = P.mine_patterns(_chains_in(3, _chain(["catalog", "search", "read"])))[0]
        for key in ("key", "kind", "steps", "occurrences", "sessions", "projects", "first_seen", "last_seen",
                    "savings_per_occurrence", "savings_total", "artifact", "rationale_fr", "rank"):
            self.assertIn(key, p)
        self.assertTrue(p["key"].startswith("mcp_chain:"))
        self.assertIn(p["kind"], P.KINDS)
        self.assertIn(p["artifact"], P.ARTIFACTS)
        self.assertEqual((p["artifact"], p["label"]), ("mcp_tool", "docs : catalog -> search -> read"))
        self.assertTrue(p["rationale_fr"].isascii())
        self.assertEqual((p["first_seen"], p["last_seen"]), ("2026-12-01T08:00:00Z", "2026-12-03T09:00:00Z"))
        self.assertEqual(p["savings_total"]["kind"], "estimate")
        json.dumps(p)

    def test_step_kinds(self) -> None:
        steps = [_code(tv=0), _code(cv=1), _code(bits=3)]
        tools = {"docs/search": {"keys": {"query": "string", "max_results": "integer"}, "ro": True}}
        p = P.mine_patterns(_chains_in(3, _chain(["catalog", "search", "read"], steps=steps), tools=tools))[0]
        self.assertEqual([s["kind"] for s in p["steps"]], ["mechanical", "judgment", "judgment"])
        self.assertIn("cible fixe", p["steps"][0]["reason"])
        self.assertIn("query", p["steps"][1]["reason"])
        self.assertNotIn("max_results", p["steps"][1]["reason"])      # * reglage, pas du contenu
        self.assertIn("statut variable", p["steps"][2]["reason"])
        self.assertEqual((p["mechanical_steps"], p["judgment_steps"]), (1, 2))
        self.assertEqual(p["steps"][2]["statuses"], ["success", "error"])

    def test_content_that_differs_between_sessions_is_judgment(self) -> None:
        shapes = [_shape(f"s{i}", chains=[_chain(["a", "b"], steps=[_code(), _code(content=f"c{i}0000")])])
                  for i in range(3)]
        p = P.mine_patterns(shapes)[0]
        self.assertEqual([s["kind"] for s in p["steps"]], ["mechanical", "judgment"])

    def test_all_judgment_is_not_proposed(self) -> None:
        shapes = _chains_in(3, _chain(["a", "b"], steps=[_code(cv=1), _code(cv=1)]))
        self.assertEqual(P.mine_patterns(shapes), [])

    def test_savings_are_summed_and_divided_per_occurrence(self) -> None:
        p = P.mine_patterns(_chains_in(3, _chain(["a", "b"], n=2, sv=_sv(100, 200, 1000, 3000))))[0]
        tot, per = p["savings_total"], p["savings_per_occurrence"]
        self.assertEqual((tot["uncached_low"], tot["uncached_high"]), (300, 600))
        self.assertEqual((tot["time_ms_low"], tot["time_ms_high"]), (3000, 9000))
        self.assertEqual((per["uncached_low"], per["uncached_high"]), (50, 100))
        self.assertEqual(p["occurrences"], 6)

    def test_ranking_by_estimated_tokens_then_sessions(self) -> None:
        shapes = [_shape(f"s{i}", chains=[_chain(["a", "b"], sv=_sv(10, 20)), _chain(["c", "d"], sv=_sv(100, 200)),
                                          _chain(["e", "f"], srv="other", sv=_sv(10, 20))]) for i in range(3)]
        shapes.append(_shape("s9", chains=[_chain(["a", "b"], sv=_sv(0, 0))]))
        pats = P.mine_patterns(shapes)
        self.assertEqual(_keys(pats), ["docs : c -> d", "docs : a -> b", "other : e -> f"])
        self.assertEqual([p["rank"] for p in pats], [1, 2, 3])

    def test_sub_sequence_absorbed_by_longer_one_with_as_many_occurrences(self) -> None:
        pats = P.mine_patterns(_chains_in(3, _chain(["a", "b"]), _chain(["a", "b", "c"])))
        self.assertEqual(_keys(pats), ["docs : a -> b -> c"])

    def test_more_frequent_sub_sequence_is_kept(self) -> None:
        pats = P.mine_patterns(_chains_in(3, _chain(["a", "b"], n=3), _chain(["a", "b", "c"])))
        self.assertEqual(sorted(_keys(pats)), ["docs : a -> b", "docs : a -> b -> c"])

    def test_periodic_sequence_folds_into_its_cycle(self) -> None:
        pats = P.mine_patterns(_chains_in(3, _chain(["a", "b", "c"], n=2), _chain(["a", "b", "c", "a"]),
                                          _chain(["b", "c", "a", "b"]), _chain(["a", "b", "a", "b"])))
        self.assertIn("docs : a -> b -> c", _keys(pats))
        self.assertNotIn("docs : a -> b -> c -> a", _keys(pats))
        self.assertNotIn("docs : b -> c -> a -> b", _keys(pats))

    def test_rotations_keep_the_most_frequent(self) -> None:
        pats = P.mine_patterns(_chains_in(3, _chain(["a", "b"], n=2), _chain(["b", "a"])))
        self.assertEqual(_keys(pats), ["docs : a -> b"])

    def test_same_tools_on_two_servers_are_two_patterns(self) -> None:
        pats = P.mine_patterns(_chains_in(3, _chain(["a", "b"]), _chain(["a", "b"], srv="x"), _chain(["a", "b", "c"])))
        self.assertEqual(sorted(_keys(pats)), ["docs : a -> b -> c", "x : a -> b"])

    def test_call_sequence_artifact_script_or_skill(self) -> None:
        table = ["read|path.py|", "run_tests|path.py|args", "mcp_read|docs/search|query"]
        local = {"g": [0, 1], "n": 1, "rt": 1, "s": [_code(lo=2, hi=3), _code()], "sv": _sv(5, 10)}
        remote = {"g": [2, 0], "n": 1, "rt": 1, "s": [_code(), _code()], "sv": _sv(1, 2)}
        shapes = [_shape(f"s{i}", shapes=table, sequences=[local, remote]) for i in range(3)]
        pats = {p["label"]: p for p in P.mine_patterns(shapes)}
        self.assertEqual(pats["read *.py -> run_tests *.py"]["artifact"], "script")
        self.assertEqual(pats["read *.py -> run_tests *.py"]["steps"][0]["repeat"], [2, 3])
        self.assertEqual(pats["docs/search -> read *.py"]["artifact"], "skill")
        self.assertEqual(pats["docs/search -> read *.py"]["steps"][0]["tool"], "docs/search")

    def test_repeated_command_suggests_a_script(self) -> None:
        row = {"h": "0123456789abcdef", "op": "unknown", "label": "python tools/convert.py --input ...", "n": 2,
               "chars": 120, "st": 3, "sv": _sv(5, 9)}
        p = P.mine_patterns([_shape(f"s{i}", commands=[row]) for i in range(3)])[0]
        self.assertEqual((p["kind"], p["artifact"], p["occurrences"]), ("command", "script", 6))
        self.assertEqual(len(p["steps"]), 1)
        self.assertIn("echoue parfois", p["rationale_fr"])
        self.assertEqual((p["savings_total"]["uncached_low"], p["savings_total"]["uncached_high"]), (15, 27))
        self.assertIsNone(p["round_trips"])

    def test_repeated_delegation_suggests_a_skill(self) -> None:
        row = {"fp": "f" * 16, "type": "worker", "tool": "collaboration.spawn_agent", "n": 1, "chars": 2400,
               "sv": _sv(550, 900)}
        p = P.mine_patterns([_shape(f"s{i}", delegations=[row]) for i in range(3)])[0]
        self.assertEqual((p["kind"], p["artifact"], p["chars"]), ("delegation", "skill", 2400))
        self.assertIn("worker", p["label"])

    def test_similar_paragraphs_cluster_dissimilar_do_not(self) -> None:
        shapes = [_shape(f"s{i}", paragraphs=[{"sig": BASE_SIG if i != 1 else NEAR_SIG, "chars": 400, "role": "user", "n": 1},
                                              {"sig": FAR_SIG, "chars": 300, "role": "agent_instruction", "n": 1}])
                  for i in range(3)]
        pats = P.mine_patterns(shapes)
        self.assertEqual(sorted(p["sessions"] for p in pats), [3, 3])
        self.assertEqual({p["artifact"] for p in pats}, {"rule"})
        labels = " | ".join(_keys(pats))
        self.assertIn("l'utilisateur", labels)
        self.assertIn("l'orchestrateur", labels)
        # * Seuil plus strict : la variante (~0,75) ne rejoint plus le groupe, qui tombe sous 3 sessions.
        strict = P.mine_patterns(shapes, 3, {"proposals": {"similarity": 0.9}})
        self.assertEqual(len(strict), 1)
        self.assertNotIn(BASE_SIG, json.dumps(pats))       # * jamais la signature dans le motif public

    def test_guidance_savings_count_only_repeats_within_a_session(self) -> None:
        shapes = [_shape(f"s{i}", paragraphs=[{"sig": BASE_SIG, "chars": 400, "role": "user", "n": 2 if i == 0 else 1}])
                  for i in range(3)]
        p = P.mine_patterns(shapes)[0]
        self.assertEqual((p["occurrences"], p["sessions"]), (4, 3))
        self.assertEqual((p["savings_total"]["uncached_low"], p["savings_total"]["uncached_high"]), (0, 100))
        self.assertIsNone(p["savings_total"]["time_ms_high"])

    def test_long_pasted_text_suggests_a_skill(self) -> None:
        shapes = [_shape(f"s{i}", paragraphs=[{"sig": BASE_SIG, "chars": 6000, "role": "user", "n": 1}]) for i in range(3)]
        p = P.mine_patterns(shapes)[0]
        self.assertEqual(p["artifact"], "skill")
        self.assertIn("texte long", p["label"])
        self.assertEqual(P.mine_patterns(shapes, 3, {"proposals": {"long_text_chars": 9000}})[0]["artifact"], "rule")

    def test_duplicate_session_is_counted_once(self) -> None:
        shapes = _chains_in(2, _chain(["a", "b"], n=2))
        pats = P.mine_patterns(shapes + [shapes[0]], 2)
        self.assertEqual((pats[0]["sessions"], pats[0]["occurrences"]), (2, 4))

    def test_malformed_entries_are_ignored(self) -> None:
        good = _chains_in(3, _chain(["a", "b"]))
        bad: list[Any] = [None, "x", {"version": 99, "chains": [_chain(["a", "b"])]},
                          _shape("z", sequences=[{"g": [7, "q"]}, {"g": None}], chains=[{"g": None}, {"srv": "docs"}],
                                 commands=[{}], delegations=[{}], paragraphs=[{"sig": 3}, {}], shapes=["only"],
                                 tools={"docs/a": {}})]
        self.assertEqual(_keys(P.mine_patterns(bad + good)), _keys(P.mine_patterns(good)))

    def test_projects_and_case_insensitive_paths(self) -> None:
        shapes = [_shape("s0", project="C:/Work/App", chains=[_chain(["a", "b"])]),
                  _shape("s1", project="c:\\work\\app\\", chains=[_chain(["a", "b"])]),
                  _shape("s2", project=None, chains=[_chain(["a", "b"])])]
        self.assertEqual(P.mine_patterns(shapes)[0]["projects"], 3)
        p = P.mine_patterns(shapes, 3, {"case_insensitive_paths": True})[0]
        self.assertEqual(p["projects"], 2)
        self.assertIn("(inconnu)", p["project_dirs"])

    def test_max_patterns_cap(self) -> None:
        entries = [_chain([f"t{i}", f"u{i}"]) for i in range(6)]
        self.assertEqual(len(P.mine_patterns(_chains_in(3, *entries), 3, {"proposals": {"max_patterns": 4}})), 4)

    def test_tool_facts_required_and_read_only(self) -> None:
        tools = [{"docs/a": {"keys": {"id": "string", "page": "integer"}, "ro": True}, "docs/b": {"keys": {"query": "?"}, "ro": True}},
                 {"docs/a": {"keys": {"id": "string"}, "ro": True}, "docs/b": {"keys": {"query": "string"}, "ro": True}},
                 {"docs/a": {"keys": {"id": "?"}, "ro": True}, "docs/b": {"keys": {"query": "string"}, "ro": False}}]
        shapes = [_shape(f"s{i}", chains=[_chain(["a", "b"])], tools=tools[i]) for i in range(3)]
        p = P.mine_patterns(shapes)[0]
        self.assertEqual(p["tools"]["docs/a"], {"read_only": True, "required": ["id"]})
        self.assertEqual(p["tools"]["docs/b"], {"read_only": False, "required": ["query"]})
        self.assertEqual(p["steps"][1]["params"], {"query": "string"})

    def test_cluster_is_union_of_similar_pairs(self) -> None:
        roots = P._cluster([BASE_SIG, NEAR_SIG, FAR_SIG, BASE_SIG], 0.6)
        self.assertEqual(roots[0], roots[1])
        self.assertEqual(roots[0], roots[3])
        self.assertNotEqual(roots[0], roots[2])

    def test_period_base(self) -> None:
        self.assertEqual(P._period_base(("a", "b", "a", "b")), ("a", "b"))
        self.assertEqual(P._period_base(("a", "b", "c", "a")), ("a", "b", "c"))
        self.assertIsNone(P._period_base(("a", "b", "c", "d")))
        self.assertEqual(P._cycle(("b", "c", "a")), ("a", "b", "c"))


# ---------------------------------------------------------------------------------------------- brouillons
class DraftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "drafts"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def chain_pattern(self, client: str = CLIENT_CODEX, bits: int = 1) -> dict[str, Any]:
        tools = {"docs/catalog": {"keys": {}, "ro": True}, "docs/search": {"keys": {"query": "string", "max_results": "integer"}, "ro": True},
                 "docs/read": {"keys": {"doc_id": "?"}, "ro": True}}
        steps = [_code(tv=0), _code(cv=1), _code(bits=bits)]
        return P.mine_patterns(_chains_in(3, _chain(["catalog", "search", "read"], steps=steps), tools=tools, client=client))[0]

    def test_files_written_and_never_overwritten(self) -> None:
        p = self.chain_pattern()
        paths = [Path(x) for x in P.draft(p, self.out)]
        self.assertEqual([x.name for x in paths], ["SKILL.md", "mcp_tool.json", "AGENTS.snippet.md"])
        skill = paths[0].read_text(encoding="utf-8")
        self.assertTrue(skill.startswith("---\nname: "))
        self.assertIn("\ndescription: \"", skill)
        self.assertIn("## Etapes", skill)
        self.assertIn("jugement (laisse au modele)", skill)
        before = {x: x.read_text(encoding="utf-8") for x in paths}
        again = [Path(x) for x in P.draft(p, self.out)]
        self.assertEqual(again[0].parent.name, paths[0].parent.name + "-2")
        self.assertEqual({x: x.read_text(encoding="utf-8") for x in paths}, before)
        third = [Path(x) for x in P.draft(p, self.out)]
        self.assertEqual(third[0].parent.name, paths[0].parent.name + "-3")

    def test_tool_contract_from_observed_parameters(self) -> None:
        p = self.chain_pattern(bits=3)
        contract = json.loads(Path(P.draft(p, self.out)[1]).read_text(encoding="utf-8"))
        props = contract["inputSchema"]["properties"]
        self.assertEqual(set(props), {"query", "max_results", "doc_id"})
        self.assertEqual(props["max_results"]["type"], "integer")
        self.assertEqual(props["doc_id"]["type"], "string")       # * valeur en empreinte : type inconnu -> chaine
        self.assertEqual(contract["inputSchema"]["required"], ["doc_id", "max_results", "query"])
        self.assertFalse(contract["inputSchema"]["additionalProperties"])
        self.assertTrue(contract["annotations"]["readOnlyHint"])
        self.assertIn("upstream_error", [e["code"] for e in contract["errors"]])
        self.assertRegex(contract["name"], r"^[a-z0-9_]{1,64}$")
        self.assertEqual(contract["x-agentwatch"]["pattern_key"], p["key"])

    def test_snippet_follows_the_clients(self) -> None:
        names = [Path(x).name for x in P.draft(self.chain_pattern(client="claude-code"), self.out)]
        self.assertIn("CLAUDE.snippet.md", names)
        mixed = self.chain_pattern()
        mixed["clients"] = ["claude-code", CLIENT_CODEX]
        names = [Path(x).name for x in P.draft(mixed, self.out)]
        self.assertIn("CLAUDE.snippet.md", names)
        self.assertIn("AGENTS.snippet.md", names)

    def test_guidance_rule_draft_keeps_no_text(self) -> None:
        shapes = [_shape(f"s{i}", paragraphs=[{"sig": BASE_SIG, "chars": 400, "role": "user", "n": 1}]) for i in range(3)]
        p = P.mine_patterns(shapes)[0]
        paths = P.draft(p, self.out)
        snippet = Path(paths[-1]).read_text(encoding="utf-8")
        self.assertIn("A COMPLETER", snippet)
        for path in paths:
            self.assertNotIn(BASE_SIG, Path(path).read_text(encoding="utf-8"))

    def test_long_names_are_bounded(self) -> None:
        p = self.chain_pattern()
        p["artifact_name"] = "x" * 300
        paths = P.draft(p, self.out)
        self.assertLessEqual(len(Path(paths[0]).parent.name), 64)
        self.assertIn("name: " + Path(paths[0]).parent.name, Path(paths[0]).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------------------------- rapport et tendances
def _docs_session(home: Path, cfg: dict[str, Any], sid: str, q: str) -> None:
    s = Synth(home, session_id=sid, cfg=cfg)
    s.session_start(); s.user_prompt("go")
    s.read("a.py", "x"); s.read("a.py", "x")
    s.mcp("docs", "catalog", {})
    s.mcp("docs", "search", {"query": q})
    s.mcp("docs", "read", {"doc_id": f"d-{q}"})
    s.stop()


class ProposalsReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = load_config(self.home)
        for i in range(3):
            _docs_session(self.home, self.cfg, f"s{i}", f"q{i}")
        self.store = EventStore(self.home, self.cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_build_and_render(self) -> None:
        report = P.build_proposals(self.store, self.cfg, now_ns=NOW)
        self.assertEqual((report["sessions_analysed"], report["sessions_with_errors"]), (3, 0))
        self.assertEqual(report["window"]["min_sessions"], 3)
        labels = [p["label"] for p in report["patterns"]]
        self.assertIn("docs : catalog -> search -> read", labels)
        md = P.render_proposals_markdown(report)
        self.assertIn("# AgentWatch - taches repetitives a outiller", md)
        self.assertIn("agentwatch proposals --draft mcp_chain:", md)
        self.assertIn("estimation", md)
        json.dumps(report)

    def test_filters_and_window(self) -> None:
        report = P.build_proposals(self.store, self.cfg, client=CLIENT_CODEX, now_ns=NOW)
        self.assertEqual((report["sessions_analysed"], report["sessions_skipped"]["client_filter"]), (0, 3))
        self.assertIn("Aucun motif", P.render_proposals_markdown(report))
        far = P.build_proposals(self.store, self.cfg, days=1, now_ns=NOW + 30 * 86_400 * 1_000_000_000)
        self.assertEqual(far["sessions_skipped"]["out_of_window"], 3)
        self.assertEqual(P.build_proposals(self.store, self.cfg, project="ailleurs", now_ns=NOW)["sessions_analysed"], 0)
        self.assertEqual(P.build_proposals(self.store, self.cfg, min_sessions=4, now_ns=NOW)["patterns"], [])

    def test_select_pattern(self) -> None:
        pats = [{"key": "mcp_chain:abc123"}, {"key": "mcp_chain:abd456"}, {"key": "command:ffff00"}]
        self.assertIs(P.select_pattern(pats, "2"), pats[1])
        self.assertIs(P.select_pattern(pats, 1), pats[0])
        self.assertIs(P.select_pattern(pats, "command:ffff00"), pats[2])
        self.assertIs(P.select_pattern(pats, "abd"), pats[1])
        self.assertIsNone(P.select_pattern(pats, "ab"))          # * debut ambigu
        self.assertIsNone(P.select_pattern(pats, "0"))
        self.assertIsNone(P.select_pattern(pats, "9"))


class TrendsMinedSectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = load_config(self.home)
        for i in range(3):
            _docs_session(self.home, self.cfg, f"s{i}", f"q{i}")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def build(self) -> dict[str, Any]:
        return TR.build_trends(EventStore(self.home, self.cfg), self.cfg, load_feedback(self.home), now_ns=NOW)

    def test_mined_patterns_in_report_and_markdown(self) -> None:
        report = self.build()
        self.assertEqual(report["mined"]["min_sessions"], 3)
        self.assertIn("docs : catalog -> search -> read", [p["label"] for p in report["mined_patterns"]])
        md = TR.render_trends_markdown(report)
        self.assertIn("## Taches repetitives a outiller (motifs extraits)", md)
        self.assertLess(md.index("## Taches repetitives a outiller"), md.index("## Par projet"))

    def test_pattern_key_computed_once_per_finding(self) -> None:
        with mock.patch.object(TR, "pattern_key", wraps=TR.pattern_key) as spy:
            report = self.build()
        self.assertGreater(report["findings"], 0)
        self.assertEqual(spy.call_count, report["findings"])


if __name__ == "__main__":
    unittest.main()
