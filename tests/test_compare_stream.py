"""compare : arguments verifies avant toute lecture, sessions lues une a une (jamais toutes en memoire), memes resultats.

# * Constate le 2026-12-11 : `compare` chargeait les vues de toutes les sessions dans une liste avant meme de lire ses
#   arguments (354 sessions, 106 000 appels : MemoryError apres 50 s pour « precisez --at »). Les resultats attendus
#   ci-dessous sont recalcules par l'ancien algorithme (toutes les vues en liste) : le passage en flux ne change rien.
"""

from __future__ import annotations

import gc
import io
import json
import tempfile
import unittest
import weakref
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import cli
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import session as SESSION
from agentwatch.core.session import list_sessions, load_session
from agentwatch.core.timeslice import parse_when, slice_view
from agentwatch.reports import compare as CMP
from tests.test_rollouts import RolloutBuilder

IDS = ["01a0bbbb-0000-7000-8000-00000000000" + str(i) for i in range(1, 4)]


def _session(tid: str, start: datetime, md: list[str], waits: int) -> RolloutBuilder:
    """Un fil Codex : une version d'AGENTS.md injectee a chaque tour (world_state), des attentes repetees."""
    b = RolloutBuilder(tid)
    b.t = start
    b.meta()
    for n, text in enumerate(md):
        b.turn(f"turn-{n}", "Lance le build et attends-le.")
        b.add("world_state", {"full": True, "state": {"agents_md": {"text": text}}})
        for i in range(waits):
            b.fn(f"w{n}-{i}", "collaboration", "wait_agent", {"targets": ["w"], "timeout_ms": 30000}, '{"timed_out": true}')
        b.exec_(f"x{n}", [b.cmd(f"exec-{n}", "git status --short", " M a.cpp")])
        b.end_turn(f"turn-{n}")
        b.t = b.t.replace(hour=b.t.hour + 2)
    return b


class CompareStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, sessions = root / "home", root / "sessions"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(sessions)},
                                                           "rollouts": {"background_priority": False}}), encoding="utf-8")
        self.cfg = load_config(self.home)
        self.store = EventStore(self.home, self.cfg)
        v1, v2 = "Regles v1 : compiler avant de conclure.", "Regles v2 : compiler avant de conclure ; ne pas relancer une attente."
        plans = [(IDS[0], datetime(2026, 9, 18, 8, 0, tzinfo=timezone.utc), [v1, v1], 5),
                 (IDS[1], datetime(2026, 9, 19, 9, 0, tzinfo=timezone.utc), [v1, v2], 4),
                 (IDS[2], datetime(2026, 9, 20, 10, 0, tzinfo=timezone.utc), [v2, v2], 2)]
        paths = []
        for tid, start, md, waits in plans:
            day = sessions / start.strftime("%Y/%m/%d")
            day.mkdir(parents=True, exist_ok=True)
            p = day / f"rollout-{start.strftime('%Y-%m-%dT%H-%M-%S')}-{tid}.jsonl"
            p.write_text(_session(tid, start, md, waits).text(), encoding="utf-8", newline="\n")
            paths.append(str(p))
        R.import_rollouts(self.store, self.cfg, paths)
        self.v2_fp = next(r["fingerprint"] for r in self._old_versions() if r["chars"] == len(v2))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ------------------------------------------------------------------ ancien algorithme (toutes les vues en liste)
    def _old_views(self) -> list[Any]:
        views = [load_session(self.store, r["client"], r["session_key"], self.cfg) for r in list_sessions(self.store, self.cfg)]
        return [v for v in views if not v.timing_unreliable_agents]

    def _old_versions(self) -> list[dict[str, Any]]:
        return CMP.agents_md_versions(self._old_views())

    def _old_at(self, at: int, since: int | None = None, until: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        before, after = [], []
        for v in self._old_views():
            if not v.calls or (since and (v.last_ns or 0) < since) or (until and (v.first_ns or 0) >= until):
                continue
            if (v.first_ns or 0) < at:
                before.append(CMP.measure(slice_view(v, since, at), self.cfg))
            if (v.last_ns or 0) >= at:
                after.append(CMP.measure(slice_view(v, at, until), self.cfg))
        return CMP.merge(before), CMP.merge(after)

    def _cli(self, *args: str) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["--home", str(self.home), "compare", *args]), 0)
        return buf.getvalue()

    @staticmethod
    def _plain(obj: Any) -> Any:
        return json.loads(json.dumps(obj, ensure_ascii=False))

    # ------------------------------------------------------------------ memes resultats
    def test_streamed_results_equal_the_old_all_in_memory_ones(self) -> None:
        at = parse_when("2026-09-19T10:00:00Z")
        got = json.loads(self._cli("--at", "2026-09-19T10:00:00Z", "--format", "json"))
        b, a = self._old_at(at)
        self.assertEqual(got["before"], self._plain(b))
        self.assertEqual(got["after"], self._plain(a))
        self.assertEqual(got["before"]["sessions"], 2)                 # * la session du 19 est coupee en deux
        self.assertEqual(got["after"]["sessions"], 2)
        # * --at agents-md: : l'instant (premiere apparition) depend de toutes les sessions ; second passage pour mesurer.
        got = json.loads(self._cli("--at", f"agents-md:{self.v2_fp[:8]}", "--format", "json"))
        first_v2 = next(r for r in self._old_versions() if r["fingerprint"] == self.v2_fp)
        self.assertEqual(got["at_ns"], first_v2["first_ns"])
        b, a = self._old_at(int(first_v2["first_ns"]))
        self.assertEqual((got["before"], got["after"]), (self._plain(b), self._plain(a)))
        since, until = parse_when("2026-09-18T12:00:00Z"), parse_when("2026-09-20T11:00:00Z")
        got = json.loads(self._cli("--at", f"agents-md:{self.v2_fp[:8]}", "--since", "2026-09-18T12:00:00Z",
                                   "--until", "2026-09-20T11:00:00Z", "--format", "json"))
        b, a = self._old_at(int(first_v2["first_ns"]), since, until)
        self.assertEqual((got["before"], got["after"]), (self._plain(b), self._plain(a)))
        listed = self._cli("--list-agents-md")
        for r in self._old_versions():
            self.assertIn(f"agents-md:{r['fingerprint'][:8]} : {r['chars']} caracteres ; vue du {r['first_time']} au "
                          f"{r['last_time']} ; {r['sessions']} session(s)", listed)

    def test_saved_reference_keeps_agents_md_versions_seen_outside_the_period(self) -> None:
        ref_path = Path(self.tmp.name) / "ref.json"
        self._cli("--save-reference", str(ref_path), "--since", "2026-09-19T00:00:00Z", "--until", "2026-09-19T23:00:00Z")
        ref = json.loads(ref_path.read_text(encoding="utf-8"))
        old = [{k: r[k] for k in ("fingerprint", "chars", "first_time", "last_time")} for r in self._old_versions()]
        self.assertEqual(ref["agents_md_versions"], old)                # * v1 vue des le 18 : premiere date gardee
        b, _ = self._old_at(parse_when("2026-09-19T23:00:00Z"), parse_when("2026-09-19T00:00:00Z"))
        self.assertEqual(ref["measure"], self._plain(b))

    # ------------------------------------------------------------------ une vue a la fois
    def test_no_view_is_kept_while_the_next_session_loads(self) -> None:
        alive: list[weakref.ref[Any]] = []
        leaks: list[int] = []
        real = SESSION.load_session

        def tracking(*a: Any, **kw: Any) -> Any:
            gc.collect()
            leaks.append(sum(1 for r in alive if r() is not None))
            view = real(*a, **kw)
            alive.append(weakref.ref(view))
            return view

        with mock.patch.object(SESSION, "load_session", tracking):
            self._cli("--at", f"agents-md:{self.v2_fp[:8]}", "--format", "json")
            self._cli("--at", "2026-09-19T10:00:00Z", "--format", "json")
            self._cli("--list-agents-md")
        self.assertGreaterEqual(len(leaks), 9)
        self.assertEqual(set(leaks), {0})

    # ------------------------------------------------------------------ arguments avant toute lecture
    def test_bad_arguments_fail_before_any_session_is_read(self) -> None:
        bad_ref = Path(self.tmp.name) / "bad-ref.json"
        bad_ref.write_text(json.dumps({"kind": "agentwatch-reference"}), encoding="utf-8")
        cases = [((), "precisez --at"),
                 (("--at", "2026-99-99"), "instant illisible"),
                 (("--list-agents-md", "--since", "hier"), "instant illisible"),
                 (("--at", "2026-09-19", "--until", "demain"), "instant illisible"),
                 (("--save-reference", "r.json", "--since", "2026-09-19"), "periode explicite"),
                 (("--save-reference", str(Path(self.tmp.name) / "absent" / "r.json"), "--since", "2026-09-19",
                   "--until", "2026-09-20"), "impossible a ecrire"),
                 (("--reference", str(Path(self.tmp.name) / "absente.json"), "--since", "2026-09-21"), "reference illisible"),
                 (("--reference", str(bad_ref), "--since", "2026-09-21"), "reference illisible")]
        boom = mock.Mock(side_effect=AssertionError("store lu avant la verification des arguments"))
        with mock.patch.object(cli, "_catch_up", boom), mock.patch.object(SESSION, "list_sessions", boom), \
                mock.patch.object(SESSION, "load_session", boom):
            for args, message in cases:
                with self.subTest(args=args), redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        cli.main(["--home", str(self.home), "compare", *args])
                    self.assertIn(message, str(ctx.exception.code))
        boom.assert_not_called()


if __name__ == "__main__":
    unittest.main()
