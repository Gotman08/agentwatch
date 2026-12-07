"""Corrections d'analyse (coeur et detecteurs) : tranches de temps, classes shell en lecture seule, operations
normalisees du shell, sondage lent (G), causes de validation (B), motifs (D), mots entiers (E), consignes de tout
client (F), et correlation des sous-agents, des modeles et de l'historique herite.

Donnees synthetiques uniquement.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import CLIENT_CLAUDE_CODE, CLIENT_CODEX
from agentwatch.config import load_config
from agentwatch.core import intent as I
from agentwatch.core import normalize as N
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, SessionView, build_session
from agentwatch.core.timeslice import slice_view
from agentwatch.detectors import Finding, automation_candidates as D, error_loops as EL, merge_polled_reads
from agentwatch.detectors import repeated_calls as G, repeated_guidance as F, tool_gap as E
from agentwatch.detectors.base import CallIndex
from agentwatch.selftest import Synth

T0 = 1_800_000_000_000_000_000
SEC = 1_000_000_000


def _iso(ns: int) -> str:
    return S.now_iso(ns / 1e9)


def _ev(phase: str, ns: int, client: str = CLIENT_CLAUDE_CODE, **kw: Any) -> dict[str, Any]:
    """Evenement brut minimal, horodate a `ns`."""
    ev = S.empty_event()
    ev.update({"client": client, "session_id": "s1", "phase": phase, "received_time_ns": ns, "received_time": _iso(ns)})
    evidence = kw.pop("evidence", None)
    ev.update(kw)
    if evidence:
        ev["evidence"].update(evidence)
    return ev


def _call_events(call_id: str, t_start: int, t_end: int, tool: str = "Read", category: str = S.CAT_READ,
                 **kw: Any) -> list[dict[str, Any]]:
    common = {"call_id": call_id, "tool_name": tool, "tool_category": category, **kw}
    evidence = common.pop("evidence_end", None)
    return [_ev(S.PHASE_START, t_start, **common),
            _ev(S.PHASE_END, t_end, status=S.STATUS_SUCCESS, **common, **({"evidence": evidence} if evidence else {}))]


def _shell_call(command: str, cwd: str = "C:/proj", **kw: Any) -> Call:
    return Call(key=f"k-{command}", client=CLIENT_CODEX, session_id="s", category=S.CAT_SHELL, tool_name="shell",
                params={"command": command}, cwd=cwd, project_dir=cwd, **kw)


def _intent(command: str) -> I.Intent:
    return I.derive(_shell_call(command))


class _HomeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def synth(self, sid: str, client: str = CLIENT_CLAUDE_CODE) -> Synth:
        s = Synth(self.home / sid, session_id=sid, client=client)
        s.session_start(); s.user_prompt()
        return s


# ---------------------------------------------------------------------------- tranches de temps
class TimesliceTests(_HomeCase):
    def test_slices_keep_calls_that_overlap_them(self) -> None:
        events = (_call_events("before", T0, T0 + 2 * SEC) + _call_events("across", T0 + 5 * SEC, T0 + 15 * SEC)
                  + _call_events("after", T0 + 20 * SEC, T0 + 21 * SEC)
                  + _call_events("edge", T0 + 8 * SEC, T0 + 10 * SEC))
        view = build_session(events, {})
        cut = T0 + 10 * SEC
        before, after = slice_view(view, None, cut), slice_view(view, cut, None)
        self.assertEqual({c.call_id for c in before.calls}, {"before", "across", "edge"})
        # * `edge` finit exactement a la coupure : il n'occupe rien de [cut, ...[.
        self.assertEqual({c.call_id for c in after.calls}, {"across", "after"})
        self.assertEqual(after.first_ns, cut, "un appel commence avant la tranche : la tranche commence a since")

    def test_slicing_twice_never_mutates_the_shared_calls(self) -> None:
        events = [e for i in range(6) for e in _call_events(f"c{i}", T0 + i * 10 * SEC, T0 + i * 10 * SEC + SEC)]
        view = build_session(events, {})
        seqs = [(id(c), c.seq) for c in view.calls]
        cut = T0 + 30 * SEC
        a, b = slice_view(view, cut, None), slice_view(view, None, cut)
        self.assertEqual([(id(c), c.seq) for c in view.calls], seqs)
        self.assertTrue(all(c in view.calls for c in a.calls + b.calls))
        self.assertEqual([c.seq for c in a.calls], [3, 4, 5], "le rang de session est garde (references stables)")

    def _session_with_prefix(self, sid: str) -> tuple[Synth, int]:
        s = self.synth(sid)
        for i in range(12):
            s.read(f"filler{i}.py", f"f{i}")
        s.tick(60_000)
        return s, s.t

    def test_detector_a_on_a_slice_sees_the_write_between_two_reads(self) -> None:
        s, cut = self._session_with_prefix("slice-a")
        s.read("a.py", "same content")
        s.edit("a.py", "x", "y")
        s.read("a.py", "same content")
        full = s.view()
        sliced = slice_view(full, cut, None)
        self.assertEqual([c.tool_name for c in sliced.calls], ["Read", "Edit", "Read"])
        self.assertGreater(sliced.calls[0].seq, 2, "seq de session : il ne sert pas d'indice dans la tranche")
        cfg = load_config(s.home)
        from agentwatch.detectors import run_detectors
        self.assertEqual(run_detectors(sliced, cfg, only=["redundant_reads"]), [])
        self.assertEqual(run_detectors(full, cfg, only=["redundant_reads"]), [])

    def test_detector_b_on_a_slice_sees_the_correction_between_failures(self) -> None:
        s, cut = self._session_with_prefix("slice-b")
        for i in range(3):
            s.bash("python build.py", stderr="Traceback: boom", fail="Exit code 1\nTraceback: boom")
            if i < 2:
                s.edit("build.py", f"v{i}", f"v{i + 1}")
        sliced = slice_view(s.view(), cut, None)
        cfg = load_config(s.home)
        from agentwatch.detectors import run_detectors
        self.assertEqual([f.kind for f in run_detectors(sliced, cfg, only=["error_loops"])], [])

    def test_call_index_reads_positions_not_seq(self) -> None:
        calls = [Call(key=f"k{i}", client="x", session_id="s", seq=100 + i) for i in range(4)]
        idx = CallIndex(calls)
        self.assertEqual([c.key for c in idx.between(calls[0], calls[3])], ["k1", "k2"])
        self.assertEqual([c.key for c in idx.before(calls[3], 2)], ["k1", "k2"])
        self.assertEqual([c.key for c in idx.after(calls[1])], ["k2", "k3"])
        self.assertEqual([c.key for c in idx.span(calls[1], calls[3])], ["k1", "k2"])

    def test_imported_markers_are_sliced_by_activity_time(self) -> None:
        import_ns = T0 + 3600 * SEC                                  # * import fait une heure plus tard
        usage = {"scope": "session", "source": "jsonl", "input_tokens": 10, "output_tokens": 1}
        events = _call_events("c1", T0, T0 + SEC) + _call_events("c2", T0 + 100 * SEC, T0 + 101 * SEC) + [
            _ev(S.PHASE_USAGE, import_ns, source=S.SOURCE_IMPORT, event_time=_iso(T0 + 10 * SEC),
                usage=dict(usage), hook_event_name="usage_import"),
            _ev(S.PHASE_USAGE, import_ns, source=S.SOURCE_IMPORT, usage=dict(usage, scope="call_free"),
                hook_event_name="usage_import"),
        ]
        view = build_session(events, {})
        placed = [m for m in view.markers if m.phase == S.PHASE_USAGE]
        self.assertEqual(sorted((m.timed, m.ns) for m in placed), [(False, import_ns), (True, T0 + 10 * SEC)])
        self.assertEqual(view.last_ns, T0 + 101 * SEC, "un import ne deplace pas la fin de la session")
        self.assertEqual([m.ns for m in view.markers], sorted(m.ns for m in view.markers))

    def test_partial_slices_keep_imported_messages_by_activity_time(self) -> None:
        import_ns = T0 + 3600 * SEC
        meta = {"role": "user", "chars": 10, "paragraphs": ["fp"], "paragraph_chars": [10]}
        events = _call_events("c1", T0, T0 + SEC) + _call_events("c2", T0 + 100 * SEC, T0 + 101 * SEC) + [
            _ev(S.PHASE_MESSAGE, import_ns, source=S.SOURCE_IMPORT, event_time=_iso(T0 + 10 * SEC), turn_id="t1",
                session_meta=dict(meta, message_id="timed")),
            _ev(S.PHASE_MESSAGE, import_ns, source=S.SOURCE_IMPORT, turn_id="t2", session_meta=dict(meta, message_id="untimed")),
        ]
        view = build_session(events, {})

        def ids(v: SessionView) -> list[str]:
            return sorted(m.meta.get("message_id") for m in v.markers if m.phase == S.PHASE_MESSAGE)
        self.assertEqual(ids(slice_view(view, None, None)), ["timed", "untimed"], "tranche entiere : tout est garde")
        self.assertEqual(ids(slice_view(view, None, T0 + 50 * SEC)), ["timed"])
        self.assertEqual(ids(slice_view(view, T0 + 50 * SEC, None)), [], "l'heure d'import n'est pas une heure d'activite")

    def test_thread_totals_are_rebuilt_from_responses_only_for_partial_slices(self) -> None:
        def resp(ns: int, agent: str | None, inp: int, cw: int) -> dict[str, Any]:
            return _ev(S.PHASE_USAGE, ns, source=S.SOURCE_IMPORT, agent_id=agent,
                       evidence={"import_source": "claude:transcript"},
                       usage={"scope": "response", "source": "claude:transcript", "thread_id": "s1", "agent_id": agent,
                              "input_tokens": inp, "cached_input_tokens": 0, "cache_write_input_tokens": cw,
                              "output_tokens": 5, "reasoning_output_tokens": 0})
        session_total = _ev(S.PHASE_USAGE, T0 + 50 * SEC, source=S.SOURCE_IMPORT, evidence={"import_source": "claude:transcript"},
                            usage={"scope": "session", "source": "claude:transcript", "input_tokens": 600, "output_tokens": 15,
                                   "agents": {"a1": {}}})
        events = (_call_events("c1", T0, T0 + SEC) + [resp(T0 + 2 * SEC, None, 100, 10), resp(T0 + 3 * SEC, "a1", 200, 20),
                                                      resp(T0 + 40 * SEC, None, 300, 30), session_total])
        view = build_session(events, {})
        whole = slice_view(view, None, None)
        self.assertIn(session_total["usage"], [m.meta.get("usage") for m in whole.markers], "tranche entiere : rien de recalcule")
        part = slice_view(view, None, T0 + 10 * SEC)
        totals = [m.meta["usage"] for m in part.markers if m.meta.get("usage", {}).get("scope") == "session"]
        self.assertEqual(len(totals), 1)
        # * Contrat C3 garde dans une tranche : le total de session est celui du fil principal, chaque sous-agent a part
        #   sous `agents` (le sommer dans le total donnait a une demi-session plus de tokens que la session entiere).
        self.assertEqual((totals[0]["requests"], totals[0]["input_tokens"], totals[0]["cache_write_input_tokens"],
                          totals[0]["agent_id"]), (1, 100, 10, None))
        self.assertEqual(totals[0]["agents"]["a1"]["requests"], 1)
        self.assertEqual((totals[0]["agents"]["a1"]["totals"]["input_tokens"],
                          totals[0]["agents"]["a1"]["totals"]["cache_write_input_tokens"]), (200, 20))


# ---------------------------------------------------------------------------- shell en lecture seule
class ReadOnlyShellTests(unittest.TestCase):
    def kind(self, command: str) -> str:
        return N.classify_shell(command)["kind"]

    def test_read_only_invocations_are_reads(self) -> None:
        for cmd in ("curl -s https://api.example.com/v1/items", "curl -sSL -H 'Accept: json' https://x.io/a",
                    "curl -X GET https://x.io/a", "curl -I https://x.io", "wget -qO- https://x.io/a", "wget --spider https://x.io",
                    "kubectl get pods", "kubectl -n prod describe pod web-1", "kubectl logs web-1 --tail 50", "kubectl top nodes",
                    "docker ps -a", "docker logs -f web", "docker inspect web", "docker images", "docker compose ps",
                    "gh pr view 12", "gh run list --repo o/r", "gh pr status", "gh -R o/r issue list",
                    "npm view react version", "npm ls --depth 0", "pip show requests", "pip list", "pip3 freeze",
                    "uv pip list", "rtk curl -s https://x.io"):
            self.assertEqual(self.kind(cmd), "read", cmd)

    def test_writing_forms_stay_writes(self) -> None:
        for cmd in ("curl -X POST https://x.io/a", "curl -XDELETE https://x.io/a", "curl --request=PUT https://x.io",
                    "curl -d a=1 https://x.io", "curl --data-binary @f https://x.io", "curl -F f=@x https://x.io",
                    "curl -T f https://x.io", "curl --upload-file f https://x.io", "curl -o out.html https://x.io",
                    "curl -sSLo out.html https://x.io", "curl -O https://x.io/f.zip", "wget https://x.io/f.zip",
                    "wget -qO page.html https://x.io", "kubectl apply -f k.yaml", "kubectl delete pod web-1",
                    "docker run --rm img", "docker compose up -d", "npm install", "pip install requests", "uv pip install x"):
            self.assertEqual(self.kind(cmd), "write", cmd)
        # * `gh` n'etait pas classe : ses formes inconnues restent inconnues.
        for cmd in ("gh pr create --fill", "gh api repos/o/r", "gh pr merge 3"):
            self.assertEqual(self.kind(cmd), "unknown", cmd)

    def test_a_masked_secret_is_not_a_redirection(self) -> None:
        self.assertEqual(self.kind('curl -H "Authorization: Bearer <secret:0a1b2c3d4e>" https://x.io'), "read")
        self.assertEqual(self.kind("cat notes.txt <secret:0a1b2c3d45>"), "read")
        self.assertEqual(self.kind("cat a.txt > b.txt"), "write")

    def test_stored_kind_is_recomputed_at_analysis(self) -> None:
        def ev(cid: str, cmd: str, kind: str) -> list[dict[str, Any]]:
            params = {"command": cmd, "shell_kind": kind, "shell_heads": [cmd.split()[0]]}
            return _call_events(cid, T0, T0 + SEC, tool="Bash", category=S.CAT_SHELL, params=params, target=cmd,
                                target_kind="command")
        view = build_session(ev("old", "curl -s https://x.io/a", "write") + ev("cut", "curl -s https://x.io/" + "a" * 50 + "...", "write"), {})
        kinds = {c.call_id: c.shell_kind for c in view.calls}
        self.assertEqual(kinds, {"old": "read", "cut": "write"}, "commande tronquee : la classe stockee fait foi")


# ---------------------------------------------------------------------------- operations normalisees du shell
class ShellIntentTests(unittest.TestCase):
    def test_powershell_and_wrapper_forms(self) -> None:
        cases = {
            "& 'C:/venv/Scripts/python.exe' -m pytest tests -q": ("run_tests", "tests"),
            "$env:PYTHONIOENCODING='utf-8'; pytest tests -q": ("run_tests", "tests"),
            "$env:PYTHONPATH = (Resolve-Path -LiteralPath 'src').Path; pytest tests -q": ("run_tests", "tests"),
            "python -B -X utf8 -m pytest tests -q": ("run_tests", "tests"),
            "uv run pytest tests -q": ("run_tests", "tests"),
            "npm run test": ("run_tests", "(suite)"),
            "rtk git status": ("vcs_read", "git status"),
            "rtk read src/a.py": ("read", "src/a.py"),
            "python -c \"print(1)\"": ("run_script", "inline:python"),
            "@' import json print(1) '@ | ..\\venv\\Scripts\\python.exe -": ("run_script", "inline:python"),
        }
        for cmd, (op, target) in cases.items():
            it = _intent(cmd)
            self.assertEqual((it.op, it.target), (op, target), cmd)
        same = {_intent(c).key for c in ("pytest tests -q", "uv run pytest tests -q", "python -B -m pytest tests -q",
                                          "& 'C:/venv/Scripts/python.exe' -m pytest tests -q")}
        self.assertEqual(len(same), 1, "meme lanceur de tests, memes arguments : meme operation")

    def test_line_ranges_are_one_operation_whatever_the_form(self) -> None:
        forms = ["Get-Content src/a.py | Select-Object -First 50", "Get-Content -LiteralPath 'src/a.py' -TotalCount 50",
                 "head -n 50 src/a.py", "sed -n '1,50p' src/a.py", "rtk read src/a.py | head -n 50"]
        keys = {_intent(f).key for f in forms}
        self.assertEqual(len(keys), 1, keys)
        self.assertEqual(_intent(forms[0]).params, {"range": [1, 50]})

    def test_newlines_split_statements_like_normalize(self) -> None:
        it = _intent("cd src\nGet-Content a.py\nGet-Content b.py")
        self.assertEqual(it.op, I.OP_READ_MULTI)
        self.assertEqual(it.params["parts"], ["read:src/a.py:{}", "read:src/b.py:{}"])
        self.assertEqual(N.classify_shell("cat a.py\nrm a.py")["kind"], "write")

    def test_unknown_or_writing_forms_are_not_translated(self) -> None:
        for cmd in ("cat a.py > out.txt", "find . -name '*.pyc' -delete", "git branch -d feature", "Get-Content a | Set-Content b",
                    "$l=Get-Content -LiteralPath 'x.py'; $l[110..255]", "if (Test-Path x) { Get-Content x }"):
            self.assertEqual(_intent(cmd).op, I.OP_UNKNOWN, cmd)

    def test_git_pipeline_is_part_of_the_operation(self) -> None:
        self.assertNotEqual(_intent("git log --oneline").key, _intent("git log --oneline | head -n 5").key)
        self.assertEqual(_intent("git log --oneline | head -n 5").params["pipeline"], ["first:5"])


# ---------------------------------------------------------------------------- G : sondage
class PollingTests(_HomeCase):
    def test_only_same_agent_or_target_writes_explain_a_repeat(self) -> None:
        s = self.synth("strong")
        s.bash("cat status.json", '{"state": "RUNNING"}')
        s.bash("kubectl get pods", "web-1 Running")
        s.set_agent("sub-1", "worker"); s.edit("notes.md", "a", "b"); s.edit("status.json", "a", "b"); s.set_agent(None)
        s.edit("other.md", "a", "b")
        view = s.view()
        file_poll, cmd_poll = [c for c in view.calls if c.tool_name == "Bash"]
        other_agent, target_write, own_write = [c for c in view.calls if c.tool_name == "Edit"]
        ctx = G._Context(view, load_config(s.home))
        # * Commande sans ressource connue : seule une ecriture du meme agent peut l'expliquer.
        self.assertFalse(ctx._strong(other_agent, cmd_poll), "ecriture d'un autre agent ailleurs : n'explique rien")
        self.assertTrue(ctx._strong(own_write, cmd_poll), "ecriture du meme agent : explique la reprise")
        # * Lecture d'un fichier nomme : seule une ecriture de ce fichier (quel que soit l'agent) l'explique.
        self.assertTrue(ctx._strong(target_write, file_poll), "ecriture de la ressource sondee : explique la reprise")
        self.assertFalse(ctx._strong(own_write, file_poll), "ecriture d'un autre fichier : n'explique rien")
        self.assertFalse(ctx._strong(other_agent, file_poll))

    def test_mcp_action_of_another_agent_counts_only_on_the_same_resource(self) -> None:
        s = self.synth("strong-mcp")
        s.mcp("romeo", "job_status", {"job_id": 42}, json.dumps({"status": "RUNNING"}))
        s.set_agent("sub-1", "worker")
        s.mcp("romeo", "cancel_job", {"job_id": 42}, "ok")
        s.mcp("romeo", "submit_job", {"script": "x.sh"}, "ok")
        s.set_agent(None)
        view = s.view()
        poll, cancel, submit = view.calls[0], view.calls[1], view.calls[2]
        ctx = G._Context(view, load_config(s.home))
        self.assertTrue(ctx._strong(cancel, poll))
        self.assertFalse(ctx._strong(submit, poll))

    def _slow_poll(self, sid: str, gap_ms: int = 55_000, n: int = 10) -> Synth:
        s = self.synth(sid)
        s.response_gap_ms = gap_ms
        for _ in range(n):
            s.bash("cat run/status.txt", "step 3 of 9 running")
        return s

    def test_slow_polling_becomes_a_finding(self) -> None:
        s = self._slow_poll("slow")
        view = s.view()
        cfg = load_config(s.home)
        g = next(x for x in G.analyse(view, cfg)["groups"] if x["tool"] == "Bash")
        self.assertEqual(g["kind"], "slow_polling")
        bw = g["cadence"]["blocking_wait"]
        self.assertGreaterEqual(bw["avoided_round_trips"], 3)
        self.assertEqual(bw["max_wait_s"], 600.0)
        rec = g["cadence"]["recommended"]
        self.assertTrue(rec is None or rec["avoided"] < 3, "un delai d'attente ne suffit pas : intervalle deja large")
        self.assertGreaterEqual(g["interval_s"]["median"], g["cadence"]["tolerated_delay_s"])
        findings = G.detect(view, cfg)
        self.assertEqual([f.kind for f in findings], ["slow_polling"])
        self.assertIn("attente bloquante", findings[0].proposal["text"])

    def test_cooldown_candidates_and_blocking_wait_follow_the_cap(self) -> None:
        self.assertEqual(G.cooldown_candidates({}), [10.0, 30.0, 60.0, 120.0, 300.0, 600.0])
        self.assertEqual(G.cooldown_candidates({"max_cooldown_s": 120}), [10.0, 30.0, 60.0, 120.0])
        self.assertEqual(G.cooldown_candidates({"cooldowns_s": [5, "x", -1, 900], "max_cooldown_s": 1200}), [5.0, 900.0])
        self.assertEqual(G.max_cooldown_s({"max_cooldown_s": "bad"}), 600.0)
        s = self._slow_poll("cap")
        cfg = load_config(s.home)
        cfg.setdefault("detectors", {}).setdefault("repeated_calls", {})["max_cooldown_s"] = 120
        g = next(x for x in G.analyse(s.view(), cfg)["groups"] if x["tool"] == "Bash")
        self.assertEqual(g["cadence"]["blocking_wait"]["max_wait_s"], 120.0)
        self.assertLessEqual(max(x["cooldown_s"] for x in g["cadence"]["simulation"]), 120.0)

    def test_blocking_wait_returns_on_phase_change(self) -> None:
        calls = [Call(key=f"k{i}", client="x", session_id="s", start_ns=T0 + i * 60 * SEC) for i in range(6)]
        phases = ["in_progress"] * 5 + ["done"]
        sim = G.simulate_blocking_wait(calls, phases, [(0, 5)], 600.0, [False] + [True] * 5)
        self.assertEqual((sim["calls"], sim["avoided"], sim["avoided_round_trips"], sim["changes"]), (2, 4, 4, 1))
        sim = G.simulate_blocking_wait(calls, ["in_progress"] * 6, [(0, 5)], 120.0, [False] + [True] * 5)
        self.assertEqual(sim["calls"], 4, "sans changement : un retour a chaque plafond de 120 s sur 300 s")

    def test_polled_reads_flagged_by_a_are_merged_into_g(self) -> None:
        s = self._slow_poll("merge")
        cfg = load_config(s.home)
        from agentwatch.detectors import run_detectors
        view = s.view()
        raw = [f for name in ("redundant_reads", "repeated_calls")
               for f in __import__(f"agentwatch.detectors.{name}", fromlist=["detect"]).detect(view, cfg)]
        self.assertTrue(any(f.rule_id == "A.redundant_reads" for f in raw), "A voit les relectures du sondage")
        merged = run_detectors(view, cfg, only=["redundant_reads", "repeated_calls"])
        self.assertEqual([f.rule_id for f in merged], ["G.repeated_calls"])
        self.assertTrue(merged[0].evidence["merged_findings"])
        self.assertIn("fusionnes", merged[0].explanation)

    def test_merge_keeps_reads_outside_the_polled_calls(self) -> None:
        g = Finding(rule_id="G.repeated_calls", rule_version="1", kind="slow_polling", title="g", confidence="medium",
                    confidence_rationale="", calls=["a", "b", "c"], call_refs=[], evidence={}, explanation="G.",
                    counter_indications=[], missing_data=[], observed_cost={}, proposal={}, validation_protocol=[])
        inside = Finding(rule_id="A.redundant_reads", rule_version="1", kind="repeated_read", title="a", confidence="low",
                         confidence_rationale="", calls=["a", "b"], call_refs=[], evidence={}, explanation="",
                         counter_indications=[], missing_data=[], observed_cost={}, proposal={}, validation_protocol=[])
        outside = Finding(**{**inside.__dict__, "calls": ["b", "z"], "finding_id": ""})
        rerun = Finding(**{**inside.__dict__, "kind": "repeated_run", "title": "r", "calls": ["b", "c"], "finding_id": ""})
        other = Finding(**{**inside.__dict__, "rule_id": "B.error_loops", "title": "e", "finding_id": ""})
        out = merge_polled_reads([inside, outside, rerun, other, g])
        self.assertEqual([f.title for f in out], ["a", "e", "g"])
        self.assertEqual(out[0].calls, ["b", "z"])
        self.assertEqual([(m["kind"], m["calls"]) for m in g.evidence["merged_findings"]], [("repeated_read", 2), ("repeated_run", 2)])
        self.assertEqual(g.explanation.count("fusionnes"), 1)
        self.assertEqual(merge_polled_reads([inside]), [inside], "sans sondage signale : rien n'est fusionne")


# ---------------------------------------------------------------------------- B : causes
class ErrorCauseTests(_HomeCase):
    def test_validation_errors_get_schema_advice_not_reconnection(self) -> None:
        s = self.synth("validation")
        for _ in range(3):
            s.mcp("romeo", "job_status", {"session": "x"}, "ignored",
                  fail="MCP error -32602: Invalid params: 'job_id' is a required property (session x)")
        f = [x for x in s.findings(["error_loops"]) if x.kind.startswith("persistent")]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].evidence["cause_kind"], "validation")
        hyp = f[0].proposal["hypotheses"]
        self.assertIn("validation", hyp[0])
        self.assertFalse(any("session distante" in h or "reconnexion" in h for h in hyp), hyp)
        self.assertIn("schema", f[0].proposal["tooling"][0])
        self.assertNotIn("reconnexion avec", f[0].proposal["tooling"][0])
        self.assertIn("Corriger l'entree", f[0].proposal["text"])

    def test_connection_errors_keep_the_reconnection_advice(self) -> None:
        c = Call(key="k", client="x", session_id="s", category=S.CAT_MCP, error_signature="ssh session lost")
        self.assertEqual(EL.cause_kind(c.error_signature), "connection")
        self.assertIn("reconnexion", EL.mcp_tooling(c)[0])
        self.assertEqual(EL.mcp_tooling(Call(key="k", client="x", session_id="s", category=S.CAT_SHELL)), [])
        self.assertIsNone(EL.cause_kind("authentication is required"))

    def test_mcp_soft_errors_are_counted(self) -> None:
        s = self.synth("soft")
        for _ in range(3):
            s.mcp("romeo", "job_status", {"job_id": 1}, json.dumps({"erreur": "session SSH interrompue"}))
        view = s.view()
        self.assertTrue(all(c.status == S.STATUS_SUCCESS and EL.is_soft_failure(c) for c in view.calls if c.category == S.CAT_MCP))
        f = s.findings(["error_loops"])
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].evidence["soft_errors"], 3)
        self.assertIn("reconnexion", f[0].proposal["tooling"][0])


# ---------------------------------------------------------------------------- D : motifs
class AutomationTests(unittest.TestCase):
    @staticmethod
    def _calls(commands: list[str], prefix: str) -> list[Call]:
        out = []
        for i, cmd in enumerate(commands):
            c = _shell_call(cmd, status=S.STATUS_SUCCESS, target=cmd)
            c.key, c.seq = f"{prefix}{i}", i
            out.append(c)
        I.attach_intents(out)
        return out

    def test_stable_operation_with_changing_text_is_mechanical(self) -> None:
        col = self._calls(["head -n 50 src/a.py", "Get-Content src/a.py -TotalCount 50", "sed -n '1,50p' src/a.py"], "r")
        runs = self._calls(["pytest tests", "pytest tests", "pytest tests"], "t")
        info = D._analyse(("read", "run"), [[a, b] for a, b in zip(col, runs)])
        self.assertEqual(info["judgment_steps"], 0)
        self.assertIn("seul le texte de la commande change", info["steps"][0]["reason"])
        inline = self._calls(['python -c "print(1)"', 'python -c "print(2)"', 'python -c "print(3)"'], "i")
        info = D._analyse(("inline", "run"), [[a, b] for a, b in zip(inline, runs)])
        self.assertEqual(info["steps"][0]["kind"], "judgment")

    def test_filters_apply_before_the_top_k_cut(self) -> None:
        def occ(n: int, prefix: str, split: bool) -> list[list[Call]]:
            out = []
            for k in range(n):
                pair = []
                for j, tool in enumerate(("Read", "Grep")):
                    c = Call(key=f"{prefix}{k}{j}", client="x", session_id="s", tool_name=tool,
                             category=S.CAT_READ if tool == "Read" else S.CAT_SEARCH, status=S.STATUS_SUCCESS,
                             target=f"{prefix}.py", start_ns=T0 + k * 100 * SEC + j * 10 * SEC,
                             usage={"emitter_request_id": f"{prefix}{k}{j if split else 0}"})
                    pair.append(c)
                out.append(pair)
            return out
        mined = [((f"g{i}a", f"g{i}b"), occ(4, f"same{i}", split=False)) for i in range(12)]
        mined.append((("ok-a", "ok-b"), occ(4, "ok", split=True)))
        view = SessionView(client="x", session_id="s")
        view.calls = [Call(key="dummy", client="x", session_id="s")]
        with mock.patch.object(D, "_mine", return_value=mined):
            findings = D.detect(view, {})
        self.assertEqual(len(findings), 1, "les 12 motifs sans gain sont ecartes avant la coupe aux 10 premiers")
        self.assertEqual(findings[0].evidence["pattern"], ["ok-a", "ok-b"])


# ---------------------------------------------------------------------------- E : mots entiers
class ToolGapWordsTests(unittest.TestCase):
    def test_keywords_match_whole_words_only(self) -> None:
        self.assertEqual(E.related_servers("slurm", "slurm", {"jobber": {"run"}}), [])
        self.assertEqual(E.related_servers("ssh", "remote-host", {"sshfs": {"mount"}}), [])
        self.assertEqual([r["server"] for r in E.related_servers("slurm", "slurm", {"hpc": {"submitJob"}})], ["hpc"])
        self.assertEqual([r["server"] for r in E.related_servers("slurm", "slurm", {"cluster-jobs": set()})], ["cluster-jobs"])
        self.assertEqual([r["server"] for r in E.related_servers("ssh", "romeo", {"romeo2": set()})], ["romeo2"])
        self.assertEqual(E.related_servers("http", "api.example.com", {"examplesite": set()}), [])
        self.assertEqual([r["server"] for r in E.related_servers("http", "api.example.com", {"examples": set()})], ["examples"],
                         "pluriel d'un mot entier : meme mot")
        self.assertEqual(E.name_words("submitJob_v2"), {"submit", "job", "v2"})


# ---------------------------------------------------------------------------- F : tout client
class GuidanceAnyClientTests(unittest.TestCase):
    def _message(self, ns: int, turn: str, mid: str, paragraphs: list[str] | None, client: str) -> dict[str, Any]:
        meta = {"role": "user", "chars": 300, "message_id": mid, "paragraph_chars": [150, 150]}
        if paragraphs is not None:
            meta["paragraphs"] = paragraphs
        return _ev(S.PHASE_MESSAGE, ns, client=client, turn_id=turn, source=S.SOURCE_IMPORT,
                   evidence={"import_source": "claude:transcript"}, session_meta=meta)

    def test_claude_message_markers_feed_detector_f(self) -> None:
        events = [self._message(T0 + i * SEC, f"p{i}", f"m{i}", ["fp-a", f"fp-{i}"], CLIENT_CLAUDE_CODE) for i in range(3)]
        events.append(self._message(T0 + 9 * SEC, "p9", "m9", None, CLIENT_CLAUDE_CODE))
        view = build_session(events, {})
        msg = [m for m in view.markers if m.phase == S.PHASE_MESSAGE]
        self.assertEqual({m.meta["client"] for m in msg}, {CLIENT_CLAUDE_CODE})
        findings = F.detect(view, {"detectors": {"repeated_guidance": {"min_chars": 100}}})
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].evidence["turns"], ["p0", "p1", "p2"])
        self.assertIn("CLAUDE.md", findings[0].proposal["text"])
        self.assertEqual(F.instructions_file(CLIENT_CODEX), "AGENTS.md")


# ---------------------------------------------------------------------------- correlation
class CorrelateTests(unittest.TestCase):
    def test_inherited_history_is_excluded_and_counted(self) -> None:
        events = (_call_events("own", T0, T0 + SEC)
                  + [dict(e, evidence={"inherited_from_parent": True}) for e in _call_events("parent", T0 - 9 * SEC, T0 - 8 * SEC)])
        view = build_session(events, {})
        self.assertEqual([c.call_id for c in view.calls], ["own"])
        self.assertEqual(view.counts["inherited_events"], 2)
        self.assertTrue(any("herite" in w for w in view.warnings))
        self.assertEqual(view.first_ns, T0)

    def test_codex_spawn_call_is_linked_through_its_receivers(self) -> None:
        events = _call_events("spawn", T0, T0 + SEC, tool="collaboration.spawn_agent", category=S.CAT_AGENT, client=CLIENT_CODEX,
                              evidence_end={"collab_receivers": ["thread-child"]})
        events += [_ev(S.PHASE_SUBAGENT_START, T0 + 5 * SEC, client=CLIENT_CODEX, agent_id="thread-child")]
        events += _call_events("child-1", T0 + 6 * SEC, T0 + 7 * SEC, client=CLIENT_CODEX, agent_id="thread-child")
        view = build_session(events, {})
        a = next(x for x in view.agent_infos if x.agent_id == "thread-child")
        self.assertEqual((a.link_basis, a.parent_agent_id), ("exact:collab_receivers", "main"))
        self.assertEqual(a.parent_call_key, next(c.key for c in view.calls if c.call_id == "spawn"))
        self.assertEqual((a.first_ns, a.last_ns), (T0 + 5 * SEC, T0 + 7 * SEC))

    def test_nested_claude_subagents_get_their_parent_agent(self) -> None:
        events = _call_events("A1", T0, T0 + 100 * SEC, tool="Agent", category=S.CAT_AGENT,
                              evidence_end={"spawned_agent_id": "a1"})
        events += [_ev(S.PHASE_SUBAGENT_START, T0 + 10 * SEC, agent_id="a1")]
        events += _call_events("A2", T0 + 20 * SEC, T0 + 80 * SEC, tool="Agent", category=S.CAT_AGENT, agent_id="a1")
        events += [_ev(S.PHASE_SUBAGENT_START, T0 + 30 * SEC, agent_id="a2")]
        events += _call_events("r", T0 + 40 * SEC, T0 + 41 * SEC, agent_id="a2")
        view = build_session(events, {})
        agents = {a.agent_id: a for a in view.agent_infos}
        self.assertEqual((agents["a1"].parent_agent_id, agents["a1"].depth, agents["a1"].link_basis),
                         ("main", 1, "exact:tool_response.agentId"))
        # * A1 est deja lie exactement a a1 : seul A2 (lance par a1) contient a2.
        self.assertEqual((agents["a2"].parent_agent_id, agents["a2"].depth), ("a1", 2))
        self.assertTrue(agents["a2"].link_basis.startswith("temporal_containment"))
        self.assertEqual(agents["a2"].parent_call_key, next(c.key for c in view.calls if c.call_id == "A2"))

    def test_models_turns_and_fallback_basis(self) -> None:
        events = [_ev(S.PHASE_SESSION_START, T0, session_meta={"model": "session-model"}, turn_id="t1"),
                  _ev(S.PHASE_TURN_START, T0 + SEC, turn_id="t2")]
        events += _call_events("seen", T0 + 2 * SEC, T0 + 3 * SEC, model="call-model", turn_id="t2")
        events += _call_events("bare", T0 + 4 * SEC, T0 + 5 * SEC, turn_id="t2")
        events += _call_events("sub-seen", T0 + 6 * SEC, T0 + 7 * SEC, agent_id="a1", model="sub-model", turn_id="ta")
        events += _call_events("sub-bare", T0 + 8 * SEC, T0 + 9 * SEC, agent_id="a1", turn_id="tb")
        view = build_session(events, {})
        calls = {c.call_id: c for c in view.calls}
        self.assertEqual((calls["seen"].model, calls["seen"].model_observed, calls["seen"].model_basis),
                         ("call-model", "call-model", "observed"))
        self.assertEqual((calls["bare"].model, calls["bare"].model_observed, calls["bare"].model_basis),
                         ("session-model", None, "session_fallback"))
        self.assertEqual((calls["sub-bare"].model, calls["sub-bare"].model_basis), ("sub-model", "agent"))
        self.assertEqual(view.turns, 2, "les tours du sous-agent ne sont pas des tours de la session")

    def test_model_comes_from_any_phase_of_the_call(self) -> None:
        events = _call_events("c", T0, T0 + SEC)
        events.append(_ev(S.PHASE_OBSERVATION, T0 + 2 * SEC, call_id="c", model="emitter-model", source=S.SOURCE_IMPORT))
        view = build_session(events, {})
        self.assertEqual((view.calls[0].model_observed, view.calls[0].model_basis), ("emitter-model", "observed"))


if __name__ == "__main__":
    unittest.main()
