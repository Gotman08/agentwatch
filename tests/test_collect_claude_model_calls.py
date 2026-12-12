"""Requetes au modele ecrites hors de la conversation (`<session>/subagents/model-calls/*.record`) : resumes de
compaction comptes dans les totaux et les couts de la session, et designes comme demandes de compaction.

# * Format releve le 2026-12-11 (Claude Code 2.1.340, 7 sessions, 33 resumes) : triplets `attachment` model_call `sent`
#   (modele) -> `user` isMeta (la demande) -> `attachment` model_call `came` (requestId, usage), relies par parentUuid.
#   Fichiers SYNTHETIQUES de meme forme.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentwatch.collector import transcripts as T
from agentwatch.core import schema as S
from agentwatch.reports.stats import compaction_requests, compute_stats
from agentwatch.reports.tokens import token_breakdown
from tests.test_collect_claude_transcripts import CWD, SID, Tx, _Base, _usage

BASE = datetime(2026, 12, 9, 22, 0, 0, tzinfo=timezone.utc)
SECRET = "SECRET DEMANDE DE RESUME"


def _ts(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _record(calls: list[dict[str, Any]]) -> bytes:
    """Lignes d'un `calls.jsonl.record` : pour chaque appel, demande, invite, puis reponse (si `usage`)."""
    lines = []
    for i, c in enumerate(calls):
        t = c["at"]
        common = {"isSidechain": True, "agentId": "model-calls", "sessionId": SID, "cwd": CWD, "version": "2.1.340",
                  "userType": "external", "entrypoint": "claude-desktop"}
        sent = {"parentUuid": None, "type": "attachment", "uuid": f"s{i}", "timestamp": _ts(t),
                "attachment": {"type": "model_call", "source": c.get("source", "compact"),
                               "sent": {"model": c.get("model", "claude-opus-5-5"), "max_tokens": 128000}}, **common}
        prompt = {"parentUuid": f"s{i}", "type": "user", "uuid": f"u{i}", "timestamp": _ts(t), "isMeta": True,
                  "promptId": f"p{i}", "message": {"role": "user", "content": SECRET}, **common}
        lines += [json.dumps(sent), json.dumps(prompt)]
        if c.get("usage") is not None:
            came = {"parentUuid": f"u{i}", "type": "attachment", "uuid": f"c{i}",
                    "timestamp": _ts(t + timedelta(seconds=c.get("seconds", 84))),
                    "attachment": {"type": "model_call", "source": c.get("source", "compact"),
                                   "came": {"requestId": c["rid"], "isAborted": False, "isAnswered": True,
                                            "stop_reason": "end_turn", "usage": c["usage"]}}, **common}
            lines.append(json.dumps(came))
    return ("\n".join(lines) + "\n").encode("utf-8")


class ModelCalls(_Base):
    def main_transcript(self) -> None:
        tx = Tx(start=BASE)
        tx.prompt("travail", "p1")
        tx.text("r1", "un", _usage(3, 100, 0, 10), stop="end_turn")
        tx.compact(300_000, 20_000)
        tx.prompt("suite", "p2")
        tx.text("r2", "deux", _usage(2, 50, 100, 20), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())

    def record(self, calls: list[dict[str, Any]]) -> str:
        return self.put(f"{SID}/subagents/model-calls/calls.jsonl.record", _record(calls))

    def test_compaction_requests_are_read_and_counted_in_the_session(self) -> None:
        self.main_transcript()
        self.record([
            {"at": BASE + timedelta(minutes=5), "rid": "req_c1", "usage": _usage(2608, 250, 322659, 9727, w5=0, w1=250)},
            {"at": BASE + timedelta(minutes=30), "rid": "req_c2", "usage": None},               # * sans reponse
            {"at": BASE + timedelta(minutes=50), "rid": "req_c3", "model": "claude-sonnet-5-5",
             "usage": _usage(2141, 663, 281461, 10179, w5=0, w1=663)},
        ])
        found = T.discover_transcripts(self.cfg)
        self.assertEqual(sorted(r["kind"] for r in found.values()), ["calls", "main"])
        main, subs = T.find_transcripts(CWD, SID, self.cfg)
        self.assertEqual(subs, [], "un fichier de requetes n'est pas le transcript d'un sous-agent")
        self.run_import()
        evs = self.events()
        calls = [e for e in evs if e.get("hook_event_name") == "transcript_model_call_usage"]
        self.assertEqual([e["usage"]["response_id"] for e in calls], ["req_c1", "req_c3"])
        first = calls[0]
        self.assertEqual((first["model"], first["agent_id"], first["usage"]["compaction"]), ("claude-opus-5-5", None, True))
        self.assertEqual(calls[1]["model"], "claude-sonnet-5-5", "modele de SA demande")
        self.assertEqual(first["usage"]["model_call_source"], "compact")
        self.assertEqual(first["usage"]["input_tokens"], 2608 + 250 + 322659)
        self.assertEqual((first["usage"]["output_tokens"], first["usage"]["cache_write_1h"]), (9727, 250))
        self.assertEqual(first["usage"]["latency_ms"], 84_000)
        self.assertIsNone(first["usage"]["index"], "hors des fenetres de la conversation")
        record_events = [e for e in evs if (e["evidence"].get("source") or {}).get("file") == "calls.jsonl.record"]
        self.assertEqual({e["phase"] for e in record_events}, {S.PHASE_USAGE}, "ni debut de session, ni message, ni agent")
        self.assertNotIn(SECRET, json.dumps(evs), "la demande n'est jamais lue")
        # * Total de session : fil principal + resumes, detailles a part.
        total = next(e for e in evs if e["phase"] == S.PHASE_USAGE and e["usage"]["scope"] == "session")
        self.assertEqual(total["usage"]["requests"], 4)
        self.assertEqual(total["usage"]["output_tokens"], 10 + 20 + 9727 + 10179)
        self.assertEqual(total["usage"]["usage_coverage"]["status"], "complete")
        self.assertEqual(total["session_meta"]["model_calls"]["requests"], 2)
        self.assertEqual(total["session_meta"]["model_calls"]["output_tokens"], 9727 + 10179)
        self.assertEqual(total["session_meta"]["subagent_transcripts"], 0)
        # * Rapports : totaux et couts, et les demandes designees comme compactions.
        view = self.view()
        t = token_breakdown(view)["totals"]
        self.assertEqual((t["requests"], t["output"]), (4, 10 + 20 + 9727 + 10179))
        self.assertEqual(compaction_requests(view), {"req_c1": "enregistrement", "req_c3": "enregistrement"})
        self.assertIn("dont 2 demande(s) de compaction", compute_stats(view, self.cfg)["usage"]["status"])
        self.assertEqual(self.run_import()["events_written"], 0)

    def test_same_request_twice_is_counted_once_and_a_growing_record_is_followed(self) -> None:
        self.main_transcript()
        one = {"at": BASE + timedelta(minutes=5), "rid": "req_c1", "usage": _usage(1, 2, 3, 4)}
        self.record([one])
        self.run_import()
        # * Le fichier grandit (nouvelle compaction) et repete le premier releve : lu une fois.
        self.record([one, {"at": BASE + timedelta(minutes=9), "rid": "req_c2", "usage": _usage(5, 6, 7, 8)},
                     {**one, "at": BASE + timedelta(minutes=12)}])
        self.run_import()
        rids = [e["usage"]["response_id"] for e in self.events() if e.get("hook_event_name") == "transcript_model_call_usage"]
        self.assertEqual(sorted(rids), ["req_c1", "req_c2"])
        self.assertEqual(token_breakdown(self.view())["totals"]["requests"], 4)

    def test_session_imported_before_gets_its_compactions_at_the_next_pass(self) -> None:
        # * Store construit par une version qui ignorait ces fichiers : le fichier est nouveau pour l'index, il est lu au
        #   passage suivant et le total de session est recalcule ; rien n'est relu ni efface.
        self.main_transcript()
        self.run_import()
        self.assertEqual(token_breakdown(self.view())["totals"]["requests"], 2)
        self.record([{"at": BASE + timedelta(minutes=5), "rid": "req_c1", "usage": _usage(1, 2, 3, 4)}])
        out = self.run_import()
        self.assertEqual(out["files_read"], 1)
        self.assertEqual(token_breakdown(self.view())["totals"]["requests"], 3)

    def test_session_import_reads_the_record_too(self) -> None:
        from agentwatch.collector.store import EventStore
        from agentwatch.core.session import load_session
        self.main_transcript()
        self.record([{"at": BASE + timedelta(minutes=5), "rid": "req_c1", "usage": _usage(1, 2, 3, 4)}])
        store = EventStore(self.home, self.cfg)
        self.run_import()
        view = load_session(store, "claude-code", SID, self.cfg)
        existing = {e["event_id"] for e in self.events()}
        out = T.import_session(store, self.cfg, "claude-code", SID, view, existing)
        self.assertEqual((out["requests"], out["subagent_transcripts"]), (3, 0))
        self.assertEqual(out["written"], 0, "memes evenements que le suivi incremental, compactions comprises")

    def test_merge_of_summaries_keeps_unknown_fields_unknown(self) -> None:
        a = {"requests": 2, "model": "m", "totals": {"output_tokens": 30, "cache_write_5m": None}, "raw": {},
             "total_tokens": None, "observed_tokens": 100,
             "usage_coverage": {"requests": 2, "complete_requests": 1, "field_requests": {"output": 2}}}
        b = {"requests": 1, "model": "x", "totals": {"output_tokens": 4, "cache_write_5m": 7}, "raw": {},
             "total_tokens": 10, "observed_tokens": 10,
             "usage_coverage": {"requests": 1, "complete_requests": 1, "field_requests": {"output": 1}}}
        m = T.merge_summaries(a, b)
        self.assertEqual((m["requests"], m["model"], m["totals"]["output_tokens"]), (3, "m", 34))
        self.assertIsNone(m["totals"]["cache_write_5m"], "inconnu d'un cote : inconnu")
        self.assertIsNone(m["total_tokens"])
        self.assertEqual(m["usage_coverage"]["status"], "partial")
        empty = {"requests": 0, "totals": {}, "total_tokens": None, "observed_tokens": None, "model": None, "copied": None}
        self.assertEqual(T.merge_summaries(empty, b)["totals"], b["totals"], "un fil sans requete n'apporte rien")

    def test_merge_of_summaries_has_the_same_bytes_in_every_process(self) -> None:
        # ! Cles parcourues dans un ensemble : leur ordre suivait la graine du hachage des chaines du processus, et le
        #   total de session (C3) de deux imports des memes fichiers differait en octets, a identifiant egal.
        code = (
            "import json\n"
            "from agentwatch.collector import transcripts as T\n"
            "keys = ['input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens', 'cache_write_5m',"
            " 'cache_write_1h']\n"
            "raw = ['input_tokens', 'cache_creation_tokens', 'cache_read_tokens', 'output_tokens']\n"
            "fields = ['input', 'cache_write', 'cache_read', 'output']\n"
            "def summ(n, order, extra):\n"
            "    return {'requests': n, 'model': 'm', 'totals': {k: n for k in order + extra}, 'raw': {k: n for k in raw},\n"
            "            'total_tokens': n, 'observed_tokens': n,\n"
            "            'usage_coverage': {'requests': n, 'complete_requests': n, 'field_requests': {k: n for k in fields}}}\n"
            "a = summ(2, keys, [])\n"
            "b = summ(1, keys[::-1], ['reasoning_tokens'])\n"
            "b['raw'] = dict(reversed(list(b['raw'].items())))\n"
            "b['usage_coverage']['field_requests'] = dict(reversed(list(b['usage_coverage']['field_requests'].items())))\n"
            "print(json.dumps(T.merge_summaries(a, b)))\n")
        root = str(Path(__file__).resolve().parents[1])
        outs = {subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, check=True,
                               env={**os.environ, "PYTHONHASHSEED": str(seed)}).stdout for seed in range(6)}
        self.assertEqual(len(outs), 1, "memes octets quelle que soit la graine du hachage")
        m = json.loads(outs.pop())
        self.assertEqual(list(m["totals"]), ["input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                                             "output_tokens", "cache_write_5m", "cache_write_1h", "reasoning_tokens"],
                         "ordre de `a`, puis les cles de `b` seulement")
        self.assertEqual(list(m["raw"]), ["input_tokens", "cache_creation_tokens", "cache_read_tokens", "output_tokens"])
        self.assertEqual(list(m["usage_coverage"]["field_requests"]), ["input", "cache_write", "cache_read", "output"])
        self.assertEqual((m["totals"]["output_tokens"], m["totals"]["reasoning_tokens"]), (3, None))


if __name__ == "__main__":
    import unittest
    unittest.main()
