"""Import complet des transcripts Claude Code sans hooks (contrats C1 a C6) : requetes en flux, sous-agents, chemins
longs, import incremental et idempotent, fusion avec les hooks, inventaire du contexte, messages, bornes du store.

# * Transcripts SYNTHETIQUES ecrits d'apres le format observe (Claude Code 2.1.260 a 2.1.334, releve du 2026-12-07) :
#   aucune capture reelle. Les textes "SECRET" verifient que rien n'est conserve en clair.
"""

from __future__ import annotations

import bisect
import json
import os
import random
import shutil
import tempfile
import time
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentwatch.collector import claude_reader as CR
from agentwatch.collector import inventory as INV
from agentwatch.collector import rollouts as R
from agentwatch.collector import transcripts as T
from agentwatch.collector.store import EventStore, longpath
from agentwatch.config import load_config
from agentwatch.core import schema as S
from agentwatch.core.session import load_session
from agentwatch.reports.claude_context import OccurrenceGraph
from agentwatch.selftest import Synth

SID = "5e55a000-0000-4000-8000-000000000001"
CWD = r"C:\proj" if os.name == "nt" else "/proj"


def _usage(inp: int, cw: int, cr: int, out: int, w5: int | None = None, w1: int | None = None) -> dict[str, Any]:
    u: dict[str, Any] = {"input_tokens": inp, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
                         "output_tokens": out, "service_tier": "standard"}
    if w5 is not None or w1 is not None:
        u["cache_creation"] = {"ephemeral_5m_input_tokens": w5 or 0, "ephemeral_1h_input_tokens": w1 or 0}
    return u


class Tx:
    """Lignes d'un transcript Claude Code (fil principal ou sous-agent), horloge controlee."""

    def __init__(self, agent: str | None = None, start: datetime | None = None) -> None:
        self.agent = agent
        self.t = start or datetime(2026, 11, 2, 9, 0, 0, tzinfo=timezone.utc)
        self.lines: list[str] = []
        self.n = 0
        self.prev: str | None = None

    def _row(self, kind: str, ms: int = 500, **kw: Any) -> dict[str, Any]:
        self.t += timedelta(milliseconds=ms)
        self.n += 1
        uid = f"{self.agent or 'm'}-u{self.n}"
        o = {"type": kind, "uuid": uid, "parentUuid": self.prev, "sessionId": SID, "cwd": CWD, "version": "2.1.330",
             "gitBranch": "main", "timestamp": self.t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{self.t.microsecond // 1000:03d}Z",
             "isSidechain": bool(self.agent), **kw}
        if self.agent:
            o["agentId"] = self.agent
        self.prev = uid
        self.lines.append(json.dumps(o))
        return o

    def prompt(self, text: str, prompt_id: str = "p1", **kw: Any) -> None:
        self._row("user", promptId=prompt_id, message={"role": "user", "content": text}, **kw)

    def block(self, rid: str, block: dict[str, Any], usage: dict[str, Any], stop: str | None = None,
              model: str = "claude-test-1") -> None:
        self._row("assistant", requestId=rid, message={"id": "msg_" + rid, "role": "assistant", "model": model,
                                                       "content": [block], "stop_reason": stop, "usage": usage})

    def text(self, rid: str, text: str, usage: dict[str, Any], stop: str | None = None) -> None:
        self.block(rid, {"type": "text", "text": text}, usage, stop)

    def tool(self, rid: str, cid: str, name: str, inp: dict[str, Any], usage: dict[str, Any], stop: str | None = "tool_use") -> None:
        self.block(rid, {"type": "tool_use", "id": cid, "name": name, "input": inp}, usage, stop)

    def result(self, cid: str, content: Any, tur: Any = None, error: bool = False, prompt_id: str = "p1", ms: int = 800) -> None:
        b: dict[str, Any] = {"type": "tool_result", "tool_use_id": cid, "content": content}
        if error:
            b["is_error"] = True
        kw: dict[str, Any] = {"promptId": prompt_id, "message": {"role": "user", "content": [b]}}
        if tur is not None:
            kw["toolUseResult"] = tur
        self._row("user", ms=ms, **kw)

    def attachment(self, att: dict[str, Any]) -> None:
        self._row("attachment", attachment=att)

    def compact(self, pre: int, post: int) -> None:
        self._row("system", subtype="compact_boundary", compactMetadata={"trigger": "auto", "preTokens": pre, "postTokens": post})

    def text_bytes(self) -> bytes:
        return ("\n".join(self.lines) + "\n").encode("utf-8")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.projects = root / "projects"
        self.home.mkdir()
        self.write_config({})
        self.slug = self.projects / T.project_slug(CWD)

    def tearDown(self) -> None:
        shutil.rmtree(longpath(self.tmp.name), ignore_errors=True)      # * chemins de plus de 260 caracteres
        self.tmp.cleanup()

    def write_config(self, transcripts: dict[str, Any], **top: Any) -> None:
        cfg = {"transcripts": {"claude_projects_dir": str(self.projects), **transcripts}, **top}
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.cfg = load_config(self.home)

    def put(self, rel: str, data: bytes | str) -> str:
        path = os.path.join(str(self.slug), rel)
        os.makedirs(longpath(os.path.dirname(path)), exist_ok=True)
        with open(longpath(path), "wb") as fh:
            fh.write(data.encode("utf-8") if isinstance(data, str) else data)
        return path

    def run_import(self, **kw: Any) -> dict[str, Any]:
        out = T.import_changed(str(self.home), self.cfg, **kw)
        self.assertEqual(out["errors"], [])
        return out

    def events(self, sid: str = SID) -> list[dict[str, Any]]:
        return EventStore(self.home, self.cfg).read_session_events("claude-code", sid)[0]

    def view(self, sid: str = SID):
        return load_session(EventStore(self.home, self.cfg), "claude-code", sid, self.cfg)

    @staticmethod
    def of(events: list[dict[str, Any]], phase: str, **match: Any) -> list[dict[str, Any]]:
        return [e for e in events if e.get("phase") == phase and all(e.get(k) == v for k, v in match.items())]


class StreamedRequests(_Base):
    """Une requete en flux : bloc, resultat, bloc de la MEME requete, resultat. Le consommateur des deux resultats
    est la requete suivante (identifiant different), pas celle qui continue apres le premier resultat (contrat C2)."""

    def build(self) -> Tx:
        tx = Tx()
        tx.prompt("SECRET PROMPT : lis a.py puis cherche TODO")
        tx.text("rA", "SECRET REPLY je regarde", _usage(3, 1000, 0, 5))
        tx.tool("rA", "toolu_A1", "Read", {"file_path": os.path.join(CWD, "a.py")}, _usage(3, 1000, 0, 40))
        tx.result("toolu_A1", "x" * 100, tur={"type": "text", "file": {"filePath": os.path.join(CWD, "a.py")}})
        tx.tool("rA", "toolu_A2", "Grep", {"pattern": "TODO", "path": "."}, _usage(3, 1000, 0, 60, w5=0, w1=1000))
        tx.result("toolu_A2", "y" * 300, tur={"mode": "content", "numFiles": 1})
        tx.text("rB", "SECRET REPLY fini", _usage(0, 400, 1000, 20, w5=400, w1=0), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        return tx

    def test_consumer_is_next_request_and_shares_are_size_weighted(self) -> None:
        self.build()
        out = self.run_import()
        self.assertEqual((out["files_read"], out["sessions"]), (1, 1))
        evs = self.events()
        responses = sorted((e for e in self.of(evs, S.PHASE_USAGE) if e["usage"]["scope"] == "response"),
                           key=lambda e: e["usage"]["index"])
        self.assertEqual([e["usage"]["response_id"] for e in responses], ["rA", "rB"], "un releve par requete")
        ra, rb = (e["usage"] for e in responses)
        self.assertEqual((ra["input_tokens"], ra["output_tokens"], ra["emitted_calls"], ra["consumed_outputs"]), (1003, 60, 2, 0),
                         "dernier bloc de la requete en flux")
        self.assertEqual((ra["cache_write_5m"], ra["cache_write_1h"]), (0, 1000))
        self.assertEqual((rb["input_tokens"], rb["cached_input_tokens"], rb["cache_write_input_tokens"], rb["consumed_outputs"]),
                         (1400, 1000, 400, 2))
        self.assertEqual(responses[0]["model"], "claude-test-1")
        self.assertIsNone(responses[0]["agent_id"])
        alloc = {e["call_id"]: e["usage"] for e in self.of(evs, S.PHASE_OBSERVATION)}
        self.assertEqual({u["consumer_request_id"] for u in alloc.values()}, {"rB"}, "consommateur : requete d'identifiant different")
        self.assertEqual((alloc["toolu_A1"]["uncached_input_tokens"], alloc["toolu_A2"]["uncached_input_tokens"]), (100, 300),
                         "entree non mise en cache de rB (400) au prorata des octets lus (100 / 300)")
        self.assertEqual((alloc["toolu_A1"]["cached_input_tokens"], alloc["toolu_A2"]["cached_input_tokens"]), (250, 750))
        weights = [INV.json_bytes({"file_path": os.path.join(CWD, "a.py")}), INV.json_bytes({"pattern": "TODO", "path": "."})]
        self.assertEqual([alloc["toolu_A1"]["output_tokens"], alloc["toolu_A2"]["output_tokens"]], R.split_exact(60, weights),
                         "sortie de rA au prorata des octets de l'entree de chaque appel")
        self.assertEqual(alloc["toolu_A1"]["emitter_request_id"], "rA")
        # * Appels complets (contrat C4/C5) : debut et fin, modele, statut, duree depuis les heures du transcript.
        starts, ends = self.of(evs, S.PHASE_START), self.of(evs, S.PHASE_END)
        self.assertEqual(sorted(e["call_id"] for e in starts), ["toolu_A1", "toolu_A2"])
        self.assertEqual({e["model"] for e in starts + ends}, {"claude-test-1"})
        self.assertEqual({e["status"] for e in ends}, {"success"})
        self.assertEqual({e["duration_source"] for e in ends}, {CR.DURATION_TRANSCRIPT})
        self.assertEqual(next(e for e in ends if e["call_id"] == "toolu_A1")["output_size_bytes"], 100)
        self.assertEqual({e["evidence"]["import_source"] for e in evs}, {"claude:transcript"})
        phases = {e["phase"] for e in evs}
        self.assertTrue({S.PHASE_SESSION_START, S.PHASE_TURN_START, S.PHASE_TURN_END, S.PHASE_MESSAGE} <= phases)
        start = self.of(evs, S.PHASE_SESSION_START)[0]
        self.assertEqual((start["session_meta"]["model"], start["session_meta"]["git_branch"]), ("claude-test-1", "main"))
        # ! Aucun texte d'invite, de reponse ou de resultat en clair.
        self.assertNotIn("SECRET", json.dumps(evs))
        view = self.view()
        self.assertEqual({c.call_id: c.usage["uncached_input_tokens"] for c in view.calls}, {"toolu_A1": 100, "toolu_A2": 300})

    def test_open_request_waits_and_final_block_wins_across_passes(self) -> None:
        now = datetime.now(timezone.utc) - timedelta(seconds=30)
        tx = Tx(start=now)
        tx.prompt("SECRET PROMPT")
        tx.tool("rA", "toolu_A1", "Read", {"file_path": os.path.join(CWD, "a.py")}, _usage(3, 1000, 0, 5, w5=0, w1=1000), stop=None)
        data = tx.text_bytes()
        self.put(f"{SID}.jsonl", data + b'{"type":"assistant","requestId":"rA","message":{"usage":')     # ligne en cours d'ecriture
        first = self.run_import()
        self.assertEqual(first["open_files"], 1)
        evs = self.events()
        self.assertEqual([e for e in self.of(evs, S.PHASE_USAGE) if e["usage"]["scope"] == "response"], [],
                         "requete encore en flux : aucun releve")
        self.assertEqual(len(self.of(evs, S.PHASE_START)), 1)
        # * La suite arrive : dernier bloc de rA (sortie finale), resultat, puis rB. Le debut d'appel lu au premier
        #   passage est relu dans le transcript pour la fin (entree jamais gardee dans l'etat).
        tx.tool("rA", "toolu_A2", "Grep", {"pattern": "TODO"}, _usage(3, 1000, 0, 70, w5=0, w1=1000))
        tx.result("toolu_A1", "x" * 10)
        tx.result("toolu_A2", "y" * 10)
        tx.text("rB", "fini", _usage(0, 10, 1003, 4), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        second = self.run_import()
        self.assertEqual(second["files_read"], 1)
        evs = self.events()
        responses = [e for e in self.of(evs, S.PHASE_USAGE) if e["usage"]["scope"] == "response"]
        self.assertEqual([e["usage"]["response_id"] for e in responses], ["rA"], "rB reste ouverte (fichier actif)")
        self.assertEqual(responses[0]["usage"]["output_tokens"], 70, "le dernier bloc de la requete fait foi")
        end = next(e for e in self.of(evs, S.PHASE_END) if e["call_id"] == "toolu_A1")
        self.assertIsNotNone(end["target"], "entree de l'appel relue a son octet dans le transcript")
        self.assertNotIn("tool_input not found again in the transcript", end["warnings"])
        # * Fichier inactif depuis `request_idle_s` : la derniere requete est close sans nouvelle ligne.
        self.write_config({"request_idle_s": 1})
        third = self.run_import()
        # * Rouvert pour clore sa requete, sans ligne nouvelle : pas une lecture (le collecteur continu ralentit).
        self.assertEqual((third["files_opened"], third["files_read"], third["open_files"]), (1, 0, 0))
        responses = [e for e in self.of(self.events(), S.PHASE_USAGE) if e["usage"]["scope"] == "response"]
        self.assertEqual(sorted(e["usage"]["response_id"] for e in responses), ["rA", "rB"])
        self.assertEqual(self.run_import()["files_read"], 0, "plus rien d'ouvert : fichier saute")

    def test_reimport_is_idempotent_and_unchanged_pass_reads_nothing(self) -> None:
        self.build()
        first = self.run_import()
        n = len(self.events())
        self.assertEqual(first["events_written"], n)
        t0 = time.perf_counter()
        again = self.run_import()
        self.assertLess(time.perf_counter() - t0, 1.0)
        self.assertEqual((again["files_read"], again["skipped_unchanged"], again["events_written"]), (0, 1, 0))
        # * Index perdu : l'etat de chaque fichier fait foi, rien n'est relu (seul le total de session, meme identifiant).
        calls = {c.call_id: (c.status, c.usage) for c in self.view().calls}
        os.unlink(T.state_path(str(self.home)))
        self.assertLessEqual(self.run_import()["events_written"], 1)
        # * Tout l'etat perdu : relecture complete, memes identifiants, rien n'est recopie (deja dans le store), vue
        #   inchangee.
        os.unlink(T.state_path(str(self.home)))
        shutil.rmtree(os.path.join(str(self.home), T.STATE_DIRNAME, T.STATES_DIRNAME))
        again = self.run_import()
        self.assertEqual((again["files_read"], again["events_written"]), (1, 0))
        self.assertEqual(len(self.events()), n, "aucune copie dans le store")
        self.assertEqual(len({e["event_id"] for e in self.events()}), n)
        self.assertEqual({c.call_id: (c.status, c.usage) for c in self.view().calls}, calls)
        # * Import d'une session par la commande (sans etat) : tout est deja present.
        store = EventStore(self.home, self.cfg)
        summary = T.import_session(store, self.cfg, "claude-code", SID, self.view(), {e["event_id"] for e in self.events()})
        self.assertEqual((summary["written"], summary["requests"]), (0, 2))
        self.assertEqual(summary["skipped"], n)

    def test_active_session_does_not_rewrite_the_index_every_pass(self) -> None:
        # * Collecteur continu (`deadline`) sans total de session du (session active, total recent) : rien n'oblige a
        #   enregistrer l'index a chaque passage. Un total ecrit l'est aussitot (test suivant).
        tx = self.build()
        self.run_import(deadline=time.monotonic() + 60)
        sig = T._index_sig(str(self.home))
        tx.prompt("encore", prompt_id="p2")
        tx.text("rC", "ok", _usage(0, 1, 1400, 2))
        self.put(f"{SID}.jsonl", tx.text_bytes())
        with mock.patch.object(T, "_usage_due", return_value=False):
            self.assertEqual(self.run_import(deadline=time.monotonic() + 60)["files_read"], 1)
            self.assertEqual(T._index_sig(str(self.home)), sig, "index ecrit au plus toutes les index_save_s secondes")
            self.assertEqual(self.run_import(deadline=time.monotonic() + 60)["files_read"], 0, "index a jour en memoire")
        self.write_config({"index_save_s": 0.001})
        tx.prompt("fin", prompt_id="p3")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import(deadline=time.monotonic() + 60)
        self.assertNotEqual(T._index_sig(str(self.home)), sig)

    def test_one_shot_import_saves_the_index_at_once(self) -> None:
        tx = self.build()
        self.run_import()
        sig = T._index_sig(str(self.home))
        tx.prompt("encore", prompt_id="p2")
        tx.text("rC", "ok", _usage(0, 1, 1400, 2))
        self.put(f"{SID}.jsonl", tx.text_bytes())
        with mock.patch.object(T, "_usage_due", return_value=False):
            self.run_import()
        self.assertNotEqual(T._index_sig(str(self.home)), sig, "import ponctuel : rien de differe")

    def test_collector_pass_saves_the_index_when_it_writes_a_session_total(self) -> None:
        tx = self.build()
        self.run_import(deadline=time.monotonic() + 60)
        sig = T._index_sig(str(self.home))
        tx.prompt("encore", prompt_id="p2")
        tx.text("rC", "ok", _usage(0, 1, 1400, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        with mock.patch.object(T, "_usage_due", return_value=True):
            self.run_import(deadline=time.monotonic() + 60)
        self.assertNotEqual(T._index_sig(str(self.home)), sig, "sinon un redemarrage reecrirait ce total")

    def test_oversized_line_is_skipped_and_counted(self) -> None:
        tx = Tx()
        tx.prompt("p")
        tx.text("rA", "z" * 5000, _usage(1, 1, 1, 1), stop="end_turn")
        tx.prompt("q", prompt_id="p2")
        tx.text("rB", "ok", _usage(1, 1, 1, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.write_config({"max_line_bytes": 2000})
        self.run_import()
        responses = [e["usage"]["response_id"] for e in self.of(self.events(), S.PHASE_USAGE) if e["usage"]["scope"] == "response"]
        self.assertEqual(responses, ["rB"])
        state = T.load_index(str(self.home))["files"][f"{T.project_slug(CWD)}/{SID}.jsonl"]
        self.assertFalse(state["open"])

    def test_truncated_file_is_read_again_from_start(self) -> None:
        self.build()
        self.run_import()
        tx = Tx()
        tx.prompt("autre")
        tx.text("rZ", "ok", _usage(1, 2, 3, 4), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        ids = [e["usage"]["response_id"] for e in self.of(self.events(), S.PHASE_USAGE) if e["usage"]["scope"] == "response"]
        self.assertIn("rZ", ids)


MISSION_1 = "SECRET MISSION : explore le depot et liste les modules qui lisent la configuration.\n\nRends un rapport court."
MISSION_2 = "SECRET MISSION deux : verifie que chaque test du dossier tests passe sous Windows et sous Linux."


class SubAgents(_Base):
    def build(self) -> None:
        tx = Tx()
        tx.prompt("SECRET PROMPT explore")
        tx.tool("rA", "toolu_AG1", "Agent", {"prompt": MISSION_1, "subagent_type": "Explore",
                                             "description": "explore"}, _usage(1, 100, 0, 30))
        tx.result("toolu_AG1", [{"type": "text", "text": "SECRET REPORT"}],
                  tur={"status": "completed", "agentId": "a1", "agentType": "Explore", "totalDurationMs": 4000,
                       "totalTokens": 999, "usage": {"input_tokens": 5, "output_tokens": 6}})
        tx.tool("rB", "toolu_AG2", "Agent", {"prompt": MISSION_2, "subagent_type": "general-purpose",
                                             "run_in_background": True}, _usage(1, 100, 100, 20))
        tx.result("toolu_AG2", "Async agent launched", tur={"status": "async_launched"})
        tx.text("rC", "ok", _usage(1, 50, 200, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        for aid, mission, meta in (("a1", MISSION_1, {"agentType": "Explore"}),
                                   ("a2", MISSION_2, {"agentType": "general-purpose", "toolUseId": "toolu_AG2",
                                                                  "spawnDepth": 1, "description": "SECRET DESC"})):
            sub = Tx(agent=aid)
            sub.prompt(mission)
            sub.tool("s1-" + aid, f"toolu_{aid}_R", "Read", {"file_path": os.path.join(CWD, "b.py")}, _usage(2, 300, 0, 8))
            sub.result(f"toolu_{aid}_R", "B" * 50)
            sub.text("s2-" + aid, "SECRET SUB REPLY", _usage(0, 60, 300, 12), stop="end_turn")
            self.put(f"{SID}/subagents/agent-{aid}.jsonl", sub.text_bytes())
            self.put(f"{SID}/subagents/agent-{aid}.meta.json", json.dumps(meta))

    def test_agent_calls_link_to_their_subagent(self) -> None:
        self.build()
        out = self.run_import()
        self.assertEqual(out["files_read"], 3)
        evs = self.events()
        ends = {e["call_id"]: e for e in self.of(evs, S.PHASE_END)}
        self.assertEqual((ends["toolu_AG1"]["evidence"]["spawned_agent_id"], ends["toolu_AG1"]["evidence"]["spawned_agent_link"]),
                         ("a1", "toolUseResult.agentId"))
        self.assertEqual((ends["toolu_AG2"]["evidence"]["spawned_agent_id"], ends["toolu_AG2"]["evidence"]["spawned_agent_link"]),
                         ("a2", "agent meta toolUseId"))
        self.assertIsNone(ends["toolu_AG1"]["usage"], "usage de l'agent en preuve : la part calculee de l'appel s'applique")
        self.assertEqual(ends["toolu_AG1"]["evidence"]["spawned_agent_usage"]["scope"], "agent")
        starts = {e["agent_id"]: e["session_meta"] for e in self.of(evs, S.PHASE_SUBAGENT_START)}
        self.assertEqual(set(starts), {"a1", "a2"})
        self.assertEqual((starts["a2"]["parent_tool_use_id"], starts["a2"]["depth"], starts["a2"]["agent_type"]),
                         ("toolu_AG2", 1, "general-purpose"))
        self.assertEqual(starts["a1"]["agent_transcript_path"], f"{T.project_slug(CWD)}/{SID}/subagents/agent-a1.jsonl")
        self.assertEqual([e["agent_id"] for e in self.of(evs, S.PHASE_SUBAGENT_STOP)], ["a1"], "seul a1 est termine")
        sub_calls = [e for e in self.of(evs, S.PHASE_START) if e["call_id"].endswith("_R")]
        self.assertEqual(sorted(e["agent_id"] for e in sub_calls), ["a1", "a2"])
        # * Invite du sous-agent : meme empreinte de contenu que l'instruction de l'appel Agent (echanges entre agents).
        msgs = self.of(evs, S.PHASE_MESSAGE)
        instr = {e["session_meta"]["message_id"]: e["session_meta"] for e in msgs if e["session_meta"]["role"] == "agent_instruction"}
        received = {e["agent_id"]: e["session_meta"] for e in msgs if e["session_meta"]["role"] == "agent"}
        self.assertEqual(instr["toolu_AG1"]["payload_fp"], received["a1"]["payload_fp"])
        self.assertEqual(instr["toolu_AG2"]["payload_fp"], received["a2"]["payload_fp"])
        self.assertTrue(received["a1"].get("paragraph_sigs"), "signatures MinHash (detecteur F)")
        agent_start = next(e for e in self.of(evs, S.PHASE_START) if e["call_id"] == "toolu_AG1")
        self.assertTrue(agent_start["input_fingerprint"])
        # * Total de session (contrat C3) : fil principal + un total par sous-agent.
        sess = [e for e in self.of(evs, S.PHASE_USAGE) if e["usage"]["scope"] == "session"]
        self.assertEqual(len(sess), 1)
        self.assertEqual(sess[0]["usage"]["requests"], 3)
        agents = sess[0]["session_meta"]["agents"]
        self.assertEqual(set(agents), {"a1", "a2"})
        a2 = agents["a2"]
        self.assertEqual((a2["agent_type"], a2["parent_tool_use_id"], a2["spawn_depth"], a2["requests"], a2["model"]),
                         ("general-purpose", "toolu_AG2", 1, 2, "claude-test-1"))
        self.assertEqual(a2["totals"], {"input_tokens": 662, "cached_input_tokens": 300, "cache_write_input_tokens": 360,
                                        "output_tokens": 20, "cache_write_5m": None, "cache_write_1h": None})
        self.assertEqual(a2["transcript"], f"{T.project_slug(CWD)}/{SID}/subagents/agent-a2.jsonl")
        self.assertEqual(a2["output_tokens"], 20, "anciennes cles gardees")
        self.assertNotIn("SECRET", json.dumps(evs))
        # * Vue : appels des sous-agents rattaches a leur agent, usage par appel present.
        view = self.view()
        by = {c.call_id: c for c in view.calls}
        self.assertEqual(by["toolu_a2_R"].agent_id, "a2")
        self.assertIsNotNone(by["toolu_a2_R"].usage)

    def test_background_agent_ends_and_workflow_agents_link_to_their_run(self) -> None:
        # * Constate le 2026-12-11 : agents d'arriere-plan (110b9991 : 13 sur 13) toujours `not_observed`, leur fin
        #   n'etant ecrite que par une notification de tache ; sous-agents de workflow (430e9532 : 304) sans lanceur.
        tx = Tx()
        tx.prompt("lance")
        tx.tool("rA", "toolu_BG", "Agent", {"prompt": MISSION_2, "subagent_type": "general-purpose",
                                            "run_in_background": True}, _usage(1, 100, 0, 10))
        tx.result("toolu_BG", "Async agent launched", tur={"status": "async_launched", "agentId": "abg", "isAsync": True})
        tx.tool("rB", "toolu_WF", "Workflow", {"script": "SECRET SCRIPT"}, _usage(1, 100, 100, 10))
        tx.result("toolu_WF", "Workflow launched", tur={"status": "async_launched", "taskId": "w1",
                                                        "taskType": "local_workflow", "runId": "wf_ab-12"})
        note = ("<task-notification>\n<task-id>{}</task-id>\n<tool-use-id>{}</tool-use-id>\n<status>{}</status>\n"
                "<summary>SECRET SUMMARY</summary>\n</task-notification>")
        done = note.format("abg", "toolu_BG", "completed")
        # * Une notification sous ses trois formes : un seul arret ; celle du workflow n'est pas celle d'un agent.
        tx._row("queue-operation", operation="enqueue", content=done)
        tx.attachment({"type": "queued_command", "prompt": done})
        tx.prompt(done, prompt_id="p2", origin={"kind": "task-notification"})
        tx._row("queue-operation", operation="enqueue", content=note.format("w1", "toolu_WF", "completed"))
        tx.text("rC", "ok", _usage(1, 50, 200, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        for aid, rel, meta in (("abg", "", {"agentType": "general-purpose", "toolUseId": "toolu_BG"}),
                               ("aw1", "workflows/wf_ab-12/", {"agentType": "workflow-subagent", "inWorkflowRun": True})):
            sub = Tx(agent=aid)
            sub.prompt("SECRET MISSION")
            sub.tool("s1-" + aid, f"toolu_{aid}_R", "Read", {"file_path": os.path.join(CWD, "b.py")}, _usage(2, 300, 0, 8))
            sub.result(f"toolu_{aid}_R", "B" * 50)
            sub.text("s2-" + aid, "SECRET SUB REPLY", _usage(0, 60, 300, 12), stop="end_turn")
            self.put(f"{SID}/subagents/{rel}agent-{aid}.jsonl", sub.text_bytes())
            self.put(f"{SID}/subagents/{rel}agent-{aid}.meta.json", json.dumps(meta))
        self.run_import()
        evs = self.events()
        stops = self.of(evs, S.PHASE_SUBAGENT_STOP)
        self.assertEqual([(e["agent_id"], e["session_meta"]["task_status"]) for e in stops], [("abg", "completed")])
        self.assertNotIn("SECRET", json.dumps(evs))
        agents = {a.agent_id: a for a in self.view().agent_infos}
        self.assertEqual((agents["abg"].link_basis, agents["abg"].end_state), ("exact:tool_response.agentId", "stopped"))
        wf = next(c for c in self.view().calls if c.call_id == "toolu_WF")
        self.assertEqual((agents["aw1"].link_basis, agents["aw1"].parent_call_seq, agents["aw1"].parent_agent_id),
                         ("exact:workflow_run", wf.seq, "main"))
        # * Relecture : aucun arret de plus.
        self.assertEqual(self.run_import()["events_written"], 0)

    def test_unchanged_session_marker_is_not_rewritten(self) -> None:
        self.build()
        self.run_import()
        sub = Tx(agent="a1", start=datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc))
        sub.text("s3-a1", "encore", _usage(0, 1, 2, 3), stop="end_turn")
        path = os.path.join(str(self.slug), SID, "subagents", "agent-a1.jsonl")
        with open(longpath(path), "ab") as fh:
            fh.write(sub.text_bytes())
        out = self.run_import()
        self.assertEqual(out["files_read"], 1, "seul le fichier modifie est relu")
        sess = [e for e in self.of(self.events(), S.PHASE_USAGE) if e["usage"]["scope"] == "session"]
        self.assertEqual(len(sess), 2, "nouveau total de session (le plus complet fait foi)")
        self.assertEqual(max(s["session_meta"]["agents"]["a1"]["requests"] for s in sess), 3)
        self.assertEqual(self.run_import()["events_written"], 0)


class CallSourceReread(_Base):
    def test_truncated_exit_1_search_is_settled_from_the_transcript(self) -> None:
        # * Cas reel (430e9532) : 24 recherches Bash en code 1 au resume tronque restaient indeterminees, la relecture
        #   ne cherchant que des rollouts Codex ; 23 etaient sans erreur, 1 portait une erreur Python. Une sortie de plus
        #   de 2 000 caracteres est jugee sur son texte entier.
        tx = Tx()
        tx.prompt("cherche")
        quiet = "Exit code 1\n" + "\n".join(f"src/module_{i}.py-{i}-    return value_{i}" for i in range(150))
        loud = ("Exit code 1\nTraceback (most recent call last):\n  File \"x.py\", line 1, in <module>\nValueError: boom\n"
                + "\n".join(f"ligne {i}" for i in range(200)))
        for n, (cid, out) in enumerate((("toolu_G1", quiet), ("toolu_G2", loud), ("toolu_G3", "Exit code 1\n"))):
            tx.tool(f"r{n}", cid, "Bash", {"command": f"grep -rn absent{n} src | head -50"}, _usage(1, 10, 0, 5))
            tx.result(cid, out, error=True)
        tx.text("r9", "fini", _usage(1, 10, 0, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        self.assertGreater(len(quiet), 2000)
        by = {c.call_id: c for c in self.view().calls}
        got = {cid: (by[cid].status, by[cid].evidence.get("status_basis")) for cid in ("toolu_G1", "toolu_G2", "toolu_G3")}
        self.assertEqual(got, {"toolu_G1": ("success", "reinterpreted_exit_code"),
                               "toolu_G2": ("error", "error_found_in_source"),
                               "toolu_G3": ("success", "reinterpreted_exit_code")})

    def test_error_breakdown_recovers_the_cause_from_the_transcript(self) -> None:
        # * Cas reel (3cf06b60) : 9 echecs non classes ; le detail des erreurs ne relisait que des rollouts Codex. Trois
        #   causes (TypeError, KeyError, ModuleNotFoundError) etaient dans les 2 000 premiers caracteres de la sortie,
        #   apres des lignes normales, hors du resume (ses 400 premiers caracteres pour Claude Code).
        from agentwatch.core import normalize as N
        from agentwatch.detectors import run_detectors
        from agentwatch.reports.json_report import build_report
        from agentwatch.reports.markdown import render_markdown
        from agentwatch.reports.stats import compute_stats, coverage_matrix, error_breakdown
        tx = Tx()
        tx.prompt("lance")
        steps = "\n".join(f"etape {i} terminee normalement" for i in range(20))
        out = ("Exit code 2\n" + steps + "\ntoken=SECRETABCDEFGHIJKLMNOP1234567890\nTraceback (most recent call last):\n"
               "  File \"run.py\", line 3, in <module>\nModuleNotFoundError: No module named 'kimodo'\n" + steps + "\n")
        self.assertTrue(500 < out.index("Traceback") < 1500)
        tx.tool("r0", "toolu_E1", "Bash", {"command": "python run.py && python suite.py"}, _usage(1, 10, 0, 5))
        tx.result("toolu_E1", out, error=True)
        tx.text("r9", "fini", _usage(1, 10, 0, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        view = self.view()
        call = next(c for c in view.calls if c.call_id == "toolu_E1")
        self.assertEqual(N.classify_error(call.error_summary)["kind"], "unclassified")   # * la fin ne dit rien
        err = error_breakdown(view, 12, self.cfg)
        self.assertEqual((err["recovered_from_source"], err["unclassified"]), (1, 0))
        g = err["groups"][0]
        self.assertEqual((g["kind"], g["detail"]), ("python", "ModuleNotFoundError: No module named 'kimodo'"))
        self.assertIn(f"{SID}.jsonl", g["detail_source"])
        md = render_markdown(build_report(view, compute_stats(view, self.cfg), coverage_matrix(view),
                                          run_detectors(view, self.cfg), self.cfg, {}, None))
        self.assertIn("1 cause(s) ont ete retrouvees en relisant le debut de la sortie dans la source de l'appel", md)
        self.assertNotIn("rollout source", md)
        self.assertNotIn("SECRETABCDEFGHIJKLMNOP", md)

    def test_missing_transcript_leaves_the_status_undetermined(self) -> None:
        tx = Tx()
        tx.prompt("cherche")
        tx.tool("r0", "toolu_G1", "Bash", {"command": "grep -rn absent src"}, _usage(1, 10, 0, 5))
        tx.result("toolu_G1", "Exit code 1\n" + "x\n" * 400, error=True)
        path = self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        os.remove(longpath(path))
        call = next(c for c in self.view().calls if c.call_id == "toolu_G1")
        self.assertEqual((call.status, call.evidence.get("status_basis")), ("unknown", "undetermined_truncated_output"))


class LongPaths(_Base):
    def test_deep_workflow_subagents_are_found_and_read(self) -> None:
        # * Chemins reels de plus de 260 caracteres (sous-agents de workflow) : 265 transcripts de sous-agents sur 847 le 2026-12-07.
        long_slug = "C--Users-someone-AppData-Roaming-Claude-scratch-workspaces-" + "-".join(["5c587efe-b2e0-4a89-9a5f-360c399a6053"] * 3)
        self.slug = self.projects / long_slug
        main = Tx()
        main.prompt("go")
        main.text("rA", "ok", _usage(1, 2, 3, 4), stop="end_turn")
        self.put(f"{SID}.jsonl", main.text_bytes())
        rel = f"{SID}/subagents/workflows/wf_0123456789abcdef/agent-a0a60827c9f0f459e0123456789.jsonl"
        sub = Tx(agent="a0a60827c9f0f459e0123456789")
        sub.prompt("mission")
        sub.text("sA", "ok", _usage(1, 2, 3, 5), stop="end_turn")
        path = self.put(rel, sub.text_bytes())
        self.assertGreater(len(path), 260)
        found = T.discover_transcripts(self.cfg)
        self.assertEqual(sorted(r["kind"] for r in found.values()), ["main", "sub"])
        self.run_import()
        responses = [e for e in self.of(self.events(), S.PHASE_USAGE) if e["usage"]["scope"] == "response"]
        self.assertEqual(sorted(e["agent_id"] or "main" for e in responses), ["a0a60827c9f0f459e0123456789", "main"])
        # * Lecture historique et inspection : chemins utilisables tels quels.
        main_path, subs = T.find_transcripts(None, None, self.cfg, stored_path=os.path.join(str(self.slug), f"{SID}.jsonl"))
        self.assertEqual(len(subs), 1)
        self.assertEqual(len(T.parse_transcript(subs[0])["requests"]), 1)
        self.assertIn(f"{long_slug}/{rel}", found, "cle relative au dossier des projets, separateur '/'")

    def test_relative_keys_match_relpath_with_or_without_a_trailing_separator(self) -> None:
        root = os.path.abspath(str(self.projects))
        path = os.path.join(root, "proj", "s.jsonl")
        for r in (root, root + os.sep):
            self.assertEqual(T._rel(path, r), "proj/s.jsonl")
        other = os.path.join(os.path.dirname(root), "elsewhere", "x.jsonl")
        self.assertEqual(T._rel(other, root), os.path.relpath(other, root).replace("\\", "/"))


class HookMerge(_Base):
    def test_hook_session_gets_usage_and_only_unseen_calls(self) -> None:
        s = Synth(self.home, session_id=SID, cwd=CWD, cfg=self.cfg)
        s.t = (time.time_ns() // 1_000_000_000 - 3600) * 1_000_000_000          # * il y a une heure : rien a retenir
        tx = Tx(start=datetime.fromtimestamp(s.t / 1e9, tz=timezone.utc))      # * meme periode que les hooks
        s.session_start()
        s.user_prompt()
        s.read("a.py", "x")                       # toolu_0001, vu par les hooks
        s.call("Grep", {"pattern": "x"}, no_end=True)   # toolu_0002 : debut seulement (fin perdue)
        s.stop()
        tx.prompt("SECRET PROMPT")
        tx.tool("rA", "toolu_0001", "Read", {"file_path": os.path.join(CWD, "a.py")}, _usage(1, 100, 0, 10))
        tx.result("toolu_0001", "x" * 40)
        tx.tool("rB", "toolu_0002", "Grep", {"pattern": "x"}, _usage(1, 50, 100, 10))
        tx.result("toolu_0002", "y" * 40)
        tx.tool("rC", "toolu_T3", "Bash", {"command": "echo hi"}, _usage(1, 50, 150, 10))   # jamais vu des hooks
        tx.result("toolu_T3", "SECRET OUTPUT")
        tx.text("rD", "fin", _usage(1, 20, 200, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        before = self.view()
        self.run_import()
        evs = [e for e in self.events() if e["evidence"].get("import_source") == "claude:transcript"]
        self.assertEqual(sorted(e["call_id"] for e in self.of(evs, S.PHASE_START)), ["toolu_T3"])
        self.assertEqual(sorted(e["call_id"] for e in self.of(evs, S.PHASE_END)), ["toolu_0002", "toolu_T3"],
                         "fin manquante aux hooks ajoutee, aucune autre")
        for phase in (S.PHASE_SESSION_START, S.PHASE_TURN_START, S.PHASE_TURN_END):
            self.assertEqual(self.of(evs, phase), [], f"pas de doublon de {phase}")
        self.assertEqual(len(self.of(evs, S.PHASE_OBSERVATION)), 3)
        view = self.view()
        self.assertEqual(len(view.calls), len(before.calls) + 1)
        by = {c.call_id: c for c in view.calls}
        self.assertEqual(by["toolu_0002"].status, "success")
        self.assertEqual({c.call_id for c in view.calls if c.usage}, {"toolu_0001", "toolu_0002", "toolu_T3"})
        self.assertNotIn("SECRET", json.dumps(evs))
        # * Re-import : rien de neuf.
        self.assertEqual(self.run_import()["events_written"], 0)


class Inventory(_Base):
    def test_context_inventory_markers_only_on_change(self) -> None:
        tx = Tx()
        tx.attachment({"type": "deferred_tools_delta", "addedNames": ["WebFetch", "mcp__srv__find"],
                       "addedLines": ["WebFetch", "mcp__srv__find"], "removedNames": []})
        tx.attachment({"type": "mcp_instructions_delta", "addedNames": ["srv"], "addedBlocks": ["SECRET INSTRUCTIONS " * 10],
                       "removedNames": []})
        tx.attachment({"type": "skill_listing", "content": "- skill-a: SECRET\n- skill-b: x", "skillCount": 2, "isInitial": True})
        tx.attachment({"type": "prompt_snapshot", "tools": [
            {"name": "Read", "description": "SECRET DESC", "schema": {"type": "object"}},
            {"name": "mcp__srv__find", "description": "find", "schema": {"type": "object"}}]})
        tx.prompt("go")
        tx.text("rA", "ok", _usage(1, 2, 3, 4), stop="end_turn")
        tx.attachment({"type": "deferred_tools_delta", "readdedNames": ["WebFetch"], "addedNames": [], "removedNames": []})
        tx.attachment({"type": "deferred_tools_delta", "addedNames": [], "removedNames": ["mcp__srv__find"]})
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        evs = self.of(self.events(), S.PHASE_CONTEXT_INVENTORY)
        kinds = [e["session_meta"]["inventory"]["kind"] for e in evs]
        self.assertEqual(kinds, ["deferred_tools", "mcp_instructions", "skill_listing", "tool_definitions", "deferred_tools"],
                         "un marqueur par changement : le re-ajout identique n'en ecrit pas")
        deferred = evs[0]["session_meta"]["inventory"]
        self.assertEqual((deferred["by_server"]["srv"]["tools"], deferred["builtin"]["tools"]), (1, 1))
        self.assertEqual(evs[-1]["session_meta"]["inventory"]["by_server"], {})
        mcp = evs[1]["session_meta"]["inventory"]
        self.assertEqual(mcp["by_server"]["srv"]["bytes"], len(("SECRET INSTRUCTIONS " * 10).encode()) + 1)
        self.assertEqual(evs[2]["session_meta"]["inventory"]["skills"], 2)
        defs = evs[3]["session_meta"]["inventory"]
        self.assertEqual((defs["builtin"]["tools"], defs["by_server"]["srv"]["tools"], defs["source"]), (1, 1, "claude:transcript"))
        self.assertNotIn("SECRET", json.dumps(evs))


class Compaction(_Base):
    def test_compaction_marker_and_window_index(self) -> None:
        tx = Tx()
        tx.prompt("go")
        tx.text("rA", "ok", _usage(1, 2, 3, 4), stop="end_turn")
        tx.compact(150000, 12000)
        tx.prompt("suite", prompt_id="p2", isCompactSummary=True)
        tx.text("rB", "ok", _usage(1, 2, 3, 4), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        evs = self.events()
        comp = self.of(evs, S.PHASE_COMPACT_END)
        self.assertEqual(len(comp), 1)
        self.assertEqual((comp[0]["session_meta"]["pre_tokens"], comp[0]["session_meta"]["post_tokens"],
                          comp[0]["session_meta"]["compact_type"]), (150000, 12000, "auto"))
        windows = {e["usage"]["response_id"]: e["usage"]["window"] for e in self.of(evs, S.PHASE_USAGE) if e["usage"]["scope"] == "response"}
        self.assertEqual(windows, {"rA": 0, "rB": 1})
        roles = [e["session_meta"]["role"] for e in self.of(evs, S.PHASE_MESSAGE)]
        self.assertIn("context", roles, "resume de compaction : contexte, pas une invite")


class StoreBounds(_Base):
    def test_oversized_events_are_reduced_or_dropped_without_error(self) -> None:
        store = EventStore(self.home, self.cfg)
        store.config["max_event_bytes"] = 1500
        base = S.empty_event()
        base.update({"event_id": "e1", "source": S.SOURCE_IMPORT, "client": "claude-code", "session_id": SID,
                     "phase": S.PHASE_START, "received_time": S.now_iso(), "params": {"command": "x" * 3000}})
        base["evidence"]["import_source"] = "claude:transcript"
        big = json.loads(json.dumps(base))
        big.update({"event_id": "e2", "session_meta": {"blob": "y" * 3000}, "cwd": "z" * 3000})
        out = store.write_import_events("claude-code", SID, [base, big], "-transcript")
        self.assertEqual((out["written"], out["reduced"], out["dropped"]), (1, 1, 1))
        evs = self.events()
        self.assertEqual([e["event_id"] for e in evs], ["e1"])
        self.assertEqual(evs[0]["params"], {"_dropped": "event too large"})

    def test_tiered_segment_merge(self) -> None:
        store = EventStore(self.home, self.cfg)
        for i in range(6):
            ev = S.empty_event()
            ev.update({"event_id": f"e{i % 5}", "source": S.SOURCE_IMPORT, "client": "claude-code", "session_id": SID,
                       "phase": S.PHASE_MESSAGE, "received_time": S.now_iso()})
            store.write_import_events("claude-code", SID, [ev], "-transcript")
        seg_dir = os.path.join(store.segments_s, "claude-code", SID)
        names = sorted(os.listdir(seg_dir))
        segs = [n for n in names if n.endswith("-transcript.jsonl")]
        self.assertEqual(len(segs), 6)
        big = os.path.join(seg_dir, segs[0])
        self.assertEqual(store.merge_import_segments("claude-code", SID, "-transcript", max_segments=10), 0)
        merged = store.merge_import_segments("claude-code", SID, "-transcript", max_segments=3,
                                             big_bytes=os.path.getsize(big) + 1)
        self.assertEqual(merged, 6)
        left = [n for n in os.listdir(seg_dir) if n.endswith("-transcript.jsonl")]
        self.assertEqual(len(left), 1)
        self.assertEqual(sorted(e["event_id"] for e in self.events()), ["e0", "e1", "e2", "e3", "e4"], "dedoublonne")


class BoundaryMemo(unittest.TestCase):
    """La frontiere memorisee rend exactement ce que rendait la remontee sans memoire (copies, cycles, absents)."""

    @staticmethod
    def naive(graph: OccurrenceGraph, uid: str | None, cutoff: int) -> tuple[str | None, list[str]]:
        seen = set()
        while uid:
            if uid in seen:
                return None, ["cycle_parentUuid"]
            seen.add(uid)
            rank = bisect.bisect_right(graph.lines.get(uid, []), cutoff) - 1
            if rank < 0:
                return None, ["parentUuid_absent_ou_posterieur:" + uid]
            node = graph.nodes[uid][rank]
            if node["compaction"]:
                return uid, []
            if node["parent"] is None:
                return "initial:" + uid, ["debut_du_graphe_observe_pas_preuve_de_demarrage"]
            uid = node["parent"]
        return None, ["uuid_absent"]

    def test_memo_matches_naive_walk(self) -> None:
        rnd = random.Random(7)
        for trial in range(40):
            graph = OccurrenceGraph()
            uids = [f"u{i}" for i in range(25)]
            line = 0
            for _ in range(120):
                line += rnd.randint(1, 3)
                uid = rnd.choice(uids)
                parent = rnd.choice([None, *uids, "ghost"]) if rnd.random() < 0.9 else None
                graph.add(uid, {"source": {"line": line}, "parent": parent, "compaction": rnd.random() < 0.05})
                # * Requetes entrelacees avec les ajouts (comme inspect_runs) puis apres coup (comme claude_context).
                for _ in range(3):
                    q, cut = rnd.choice([*uids, "ghost", None]), rnd.randint(0, line + 2)
                    self.assertEqual(graph.boundary(q, cut), self.naive(graph, q, cut), (trial, q, cut))
            for _ in range(200):
                q, cut = rnd.choice([*uids, "ghost", None]), rnd.randint(0, line + 2)
                self.assertEqual(graph.boundary(q, cut), self.naive(graph, q, cut), (trial, q, cut))

    def test_long_chain_is_linear(self) -> None:
        graph = OccurrenceGraph()
        n = 20000
        t = time.perf_counter()
        for i in range(n):
            graph.add(f"u{i}", {"source": {"line": i + 1}, "parent": f"u{i - 1}" if i else None, "compaction": False})
            graph.boundary(f"u{i}", i + 1)
        self.assertLess(time.perf_counter() - t, 5.0, "remontee sans memoire : 2e8 pas")
        self.assertEqual(graph.boundary(f"u{n - 1}", n), ("initial:u0", ["debut_du_graphe_observe_pas_preuve_de_demarrage"]))


if __name__ == "__main__":
    unittest.main()
