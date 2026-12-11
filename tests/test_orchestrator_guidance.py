"""Consignes redonnees (proposals, type guidance) : messages d'un programme pilote, pas d'un utilisateur.

# ! Constate le 2026-12-11 sur le magasin complet : les rangs 2 a 4 (sur 50) des propositions etaient des instantanes
#   JSON (snapshot_id, plan_revision differents a chaque tour) envoyes comme messages « utilisateur » a des sessions
#   `codex exec` par un pilote d'agents, presentes comme « texte long redonne par l'utilisateur » (~970 000 tokens).
#   Les rollouts ci-dessous sont SYNTHETIQUES, d'apres la forme observee.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agentwatch import CLIENT_CODEX
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.correlate import Marker, SessionView
from agentwatch.core.session import load_session
from agentwatch.reports import proposals as P
from tests.test_analysis_proposals import BASE_SIG, FAR_SIG, NEAR_SIG, T0, _shape
from tests.test_collect_claude_transcripts import SID, Tx, _Base, _usage
from tests.test_rollouts import RolloutBuilder

THREADS = [f"01a0bbbb-0000-7000-8000-00000000000{i}" for i in range(1, 4)]


def _snapshot(rev: int, sid: str) -> str:
    trees = {"T1": {"objective": "Explorer la parallelisation OpenMP des lignes disjointes sans changer la recurrence. " * 8,
                    "status": "open", "nodes": [{"id": f"n{rev}-{k}", "score": rev * 10 + k} for k in range(6)]}}
    return json.dumps({"snapshot_id": f"{sid}{rev:04d}" * 8, "plan_revision": rev, "trees": trees,
                       "contract": {"budget": 12, "mode": "explore"}})


class JsonFlagTests(unittest.TestCase):
    def test_only_a_whole_json_object_is_flagged(self) -> None:
        self.assertTrue(R.is_json_object('  {"snapshot_id": "a", "plan_revision": 3}\n'))
        self.assertFalse(R.is_json_object('["a", "b"]'))
        self.assertFalse(R.is_json_object('{"a": 1}\n\nPourquoi cela echoue-t-il ?'))
        self.assertFalse(R.is_json_object("{pas du json}"))
        self.assertFalse(R.is_json_object("Merci de verifier le build."))



class ClaudeTranscriptJsonFlagTests(_Base):
    def test_user_message_made_of_a_json_object_is_flagged(self) -> None:
        tx = Tx()
        tx.prompt(_snapshot(1, "a"), prompt_id="p1")
        tx.text("r1", "ok", _usage(1, 50, 0, 5), stop="end_turn")
        tx.prompt("Relance les tests du module de paiement et resume les echecs restants en trois points.", prompt_id="p2")
        tx.text("r2", "ok", _usage(1, 50, 0, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        users = [e["session_meta"] for e in self.of(self.events(), S.PHASE_MESSAGE) if e["session_meta"]["role"] == "user"]
        self.assertEqual([bool(m.get("json_object")) for m in users], [True, False])


class ExecRolloutTests(unittest.TestCase):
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

    def _rollout(self, thread: str, source: str, prompts: list[str]) -> str:
        b = RolloutBuilder(thread)
        b.meta()
        meta = json.loads(b.lines[0])
        meta["payload"]["source"] = source
        b.lines[0] = json.dumps(meta)
        for i, text in enumerate(prompts):
            b.turn(f"turn-{i}", text)
            b.end_turn(f"turn-{i}")
        p = self.day / f"rollout-2026-09-19T10-00-00-{thread}.jsonl"
        p.write_text(b.text(), encoding="utf-8", newline="\n")
        return str(p)

    def _views(self) -> dict[str, Any]:
        return {k: load_session(self.store, c, k, self.cfg) for c, k, _ in self.store.iter_sessions()}

    def test_exec_snapshots_are_not_user_guidance(self) -> None:
        brief = ("Tu es le travailleur de l'arbre T1. Lis l'etat fourni, propose une seule hypothese, mesure-la et rends "
                 "un rapport JSON conforme au schema demande, sans modifier les fichiers hors de src.")
        paths = [self._rollout(t, "exec", [brief, *(_snapshot(rev, t[-1]) for rev in range(4))]) for t in THREADS]
        out = R.import_rollouts(self.store, self.cfg, paths)
        self.assertEqual(out["errors"], [])
        views = self._views()
        self.assertEqual(len(views), 3)
        for view in views.values():
            starts = [m for m in view.markers if m.phase == S.PHASE_SESSION_START]
            self.assertEqual(starts[0].meta.get("session_source"), "exec")
            self.assertTrue(P.non_interactive(view))
            flags = [bool(m.meta.get("json_object")) for m in view.markers
                     if m.phase == S.PHASE_MESSAGE and m.meta.get("role") == "user" and m.meta.get("paragraphs")]
            self.assertEqual(flags, [False, True, True, True, True])
        shapes = [P.session_shapes(v, self.cfg) for v in views.values()]
        for sh in shapes:
            self.assertEqual([(p["role"], "fp" in p) for p in sh["paragraphs"]], [("agent_instruction", True)],
                             "instantanes JSON ecartes ; consigne du pilote = orchestrateur, empreinte exacte")
        pats = [p for p in P.mine_patterns(shapes, 3, self.cfg) if p["kind"] == "guidance"]
        self.assertEqual(len(pats), 1)
        self.assertIn("l'orchestrateur", pats[0]["label"])
        self.assertNotIn("l'utilisateur", pats[0]["label"])
        self.assertEqual((pats[0]["sessions"], pats[0]["occurrences"]), (3, 3))

    def test_interactive_session_keeps_user_role(self) -> None:
        text = "Rappel : ne jamais toucher au dossier Content, seulement Source, et relancer les tests avant de conclure."
        self._rollout(THREADS[0], "vscode", [text, '{"note": "colle par l\'utilisateur", "valeur": 3}'])
        R.import_rollouts(self.store, self.cfg, [str(next(self.day.iterdir()))])
        (view,) = self._views().values()
        self.assertFalse(P.non_interactive(view))
        sh = P.session_shapes(view, self.cfg)
        self.assertEqual([(p["role"], "fp" in p) for p in sh["paragraphs"]], [("user", False)])


class OrchestratorShapeTests(unittest.TestCase):
    @staticmethod
    def _msg(mid: str, role: str, sigs: list[str], sizes: list[int], fps: list[str], **extra: Any) -> Marker:
        return Marker(S.PHASE_MESSAGE, T0, None, None, meta={"role": role, "message_id": mid, "paragraph_sigs": sigs,
                                                              "paragraph_chars": sizes, "paragraphs": fps, **extra})

    def _view(self, source: str | None, *markers: Marker) -> SessionView:
        start = Marker(S.PHASE_SESSION_START, T0, None, None, meta={"session_source": source} if source else {})
        return SessionView(client=CLIENT_CODEX, session_id="v", markers=[start, *markers])

    def test_json_messages_skipped_and_exec_user_messages_become_orchestrator(self) -> None:
        view = self._view("exec",
                          self._msg("m1", "user", [BASE_SIG], [14000], ["a" * 16], json_object=True),
                          self._msg("m2", "user", [NEAR_SIG], [500], ["b" * 16]),
                          self._msg("m3", "user", [NEAR_SIG], [500], ["b" * 16]),
                          self._msg("m4", "user", [NEAR_SIG], [500], ["c" * 16]))
        rows = P.session_shapes(view)["paragraphs"]
        self.assertEqual(sorted((r["role"], r.get("fp"), r["n"]) for r in rows),
                         [("agent_instruction", "b" * 16, 2), ("agent_instruction", "c" * 16, 1)])
        plain = self._view("vscode", self._msg("m1", "user", [BASE_SIG], [14000], ["a" * 16], json_object=True),
                           self._msg("m2", "user", [NEAR_SIG], [500], ["b" * 16]))
        self.assertEqual([(r["role"], r.get("fp"), r["n"]) for r in P.session_shapes(plain)["paragraphs"]], [("user", None, 1)])

    def test_orchestrator_near_duplicates_are_not_grouped(self) -> None:
        # * Meme modele, identifiants differents : signatures proches, empreintes exactes differentes.
        varied = [_shape(f"s{i}", paragraphs=[{"sig": BASE_SIG if i != 1 else NEAR_SIG, "chars": 20000,
                                                "role": "agent_instruction", "n": 3, "fp": f"{i:016x}"}]) for i in range(3)]
        self.assertEqual(P.mine_patterns(varied), [])
        same = [_shape(f"s{i}", paragraphs=[{"sig": BASE_SIG, "chars": 900, "role": "agent_instruction", "n": 1,
                                              "fp": "f" * 16}]) for i in range(3)]
        (p,) = P.mine_patterns(same)
        self.assertEqual((p["sessions"], p["occurrences"]), (3, 3))
        self.assertIn("l'orchestrateur", p["label"])
        both = [_shape(f"s{i}", paragraphs=[{"sig": BASE_SIG, "chars": 900, "role": "agent_instruction", "n": 1, "fp": "f" * 16},
                                             {"sig": BASE_SIG, "chars": 900, "role": "user", "n": 1},
                                             {"sig": FAR_SIG, "chars": 900, "role": "user", "n": 1}]) for i in range(3)]
        keys = [p["key"] for p in P.mine_patterns(both)]
        self.assertEqual(len(keys), 3)
        self.assertEqual(len(set(keys)), 3, "reprise exacte et groupe par similarite : cles distinctes")


if __name__ == "__main__":
    unittest.main()
