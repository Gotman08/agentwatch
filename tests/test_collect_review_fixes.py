"""Corrections de la relecture du lot COLLECT (2026-12-07) : total de session par paquets et espace (C3), historique
recopie d'une session reprise (C7), course avec les hooks en arriere-plan (C4), lignes au format inattendu, derniere
ligne incomplete, listage en echec, veille du collecteur, rollouts compresses endommages ou lus par tranches, reduction
d'un evenement trop gros, journal d'incidents du hook.

# * Transcripts et rollouts SYNTHETIQUES au format observe (voir test_collect_claude_transcripts, test_rollouts).
"""

from __future__ import annotations

import json
import os
import random
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from agentwatch import hook_entry as HE
from agentwatch.collector import daemon as D
from agentwatch.collector import follow as F
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector import rollouts as R
from agentwatch.collector import transcripts as T
from agentwatch.collector.ingest import ingest_payload, sanitize_event
from agentwatch.collector.store import EventStore, longpath
from agentwatch.config import load_config
from agentwatch.core import correlate as C
from agentwatch.core import schema as S
from agentwatch.reports.stats import session_tokens
from agentwatch.selftest import Synth
from tests.test_collect_claude_transcripts import CWD, SID, Tx, _Base, _usage
from tests.test_collect_codex_zst import _Base as _RolloutBase
from tests.test_collect_codex_zst import _compress, _main
from tests.test_rollouts import ROOT, RolloutBuilder

SID2 = "5e55a000-0000-4000-8000-000000000002"
DEEP = "[" * 100_000 + "]" * 100_000          # * JSON valide mais trop imbrique : json.loads leve RecursionError


def _ago(seconds: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def _session_markers(evs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in evs if e.get("phase") == S.PHASE_USAGE and (e.get("usage") or {}).get("scope") == "session"]


def _diags(home: Path, kind: str) -> list[dict[str, Any]]:
    d = home / "diagnostics"
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob(f"*-{kind}.json"))] if d.is_dir() else []


class SessionTotalMarkers(_Base):
    """Contrat C3 : sous-agents par paquets (jamais au-dela de max_event_bytes), marqueur borne pendant l'activite."""

    def test_many_subagents_split_under_the_event_limit_and_unchanged_parts_not_rewritten(self) -> None:
        base = datetime(2026, 11, 2, 9, 0, 0, tzinfo=timezone.utc)
        main = Tx(start=base)
        main.prompt("go")
        main.text("rM", "ok", _usage(1, 10, 0, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", main.text_bytes())
        n = 300                    # * un seul marqueur depassait 256 Ko vers 295 sous-agents
        for i in range(n):
            sub = Tx(agent=f"a{i:03d}", start=base + timedelta(seconds=10 + i))
            sub.prompt("tache")
            sub.text(f"rs{i}", "fait", _usage(2, 30, 40, 5), stop="end_turn")
            self.put(f"{SID}/subagents/agent-a{i:03d}.jsonl", sub.text_bytes())
        out = self.run_import()
        self.assertEqual((out["reduced_events"], out["dropped_events"]), (0, 0))
        markers = _session_markers(self.events())
        self.assertEqual(len(markers), (n + T.AGENTS_PER_MARKER - 1) // T.AGENTS_PER_MARKER)
        limit = int(self.cfg["max_event_bytes"])
        self.assertTrue(all(len(json.dumps(m, ensure_ascii=False)) < limit // 2 for m in markers))
        totals = [m for m in markers if m["usage"]["requests"]]
        self.assertEqual(len(totals), 1, "un seul total du fil principal ; les autres marqueurs ne portent que des agents")
        self.assertEqual(sorted(m["session_meta"]["agents_part"][0] for m in markers), list(range(len(markers))))
        agents = C._transcript_agent_totals(self.view())
        self.assertEqual(len(agents), n)
        self.assertEqual(agents["a299"]["requests"], 1)
        tokens = session_tokens(self.view())
        self.assertEqual(tokens["requests"], 1, "le total de session reste celui du fil principal")
        self.assertEqual(self.run_import()["events_written"], 0, "rien de neuf : aucun marqueur reecrit")
        # * Un sous-agent tardif change : seul le dernier paquet est reecrit (pas une copie de tous les agents).
        last = Tx(agent="a299", start=base + timedelta(seconds=10 + 299))
        last.prompt("tache")
        last.text("rs299", "fait", _usage(2, 30, 40, 5), stop="end_turn")
        last.text("rs299b", "encore", _usage(1, 5, 70, 3), stop="end_turn")
        self.put(f"{SID}/subagents/agent-a299.jsonl", last.text_bytes())
        self.run_import()
        after = _session_markers(self.events())
        self.assertEqual(len(after), len(markers) + 1)
        new = [m for m in after if m["event_id"] not in {x["event_id"] for x in markers}]
        self.assertEqual(new[0]["session_meta"]["agents_part"][0], len(markers) - 1)
        self.assertEqual(C._transcript_agent_totals(self.view())["a299"]["requests"], 2)

    def test_active_session_total_is_throttled_then_written_at_rest(self) -> None:
        tx = Tx(start=_ago(40))
        tx.prompt("go")
        tx.text("rA", "un", _usage(1, 10, 0, 2))
        tx.text("rB", "deux", _usage(1, 10, 10, 2))
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        self.assertEqual([m["usage"]["requests"] for m in _session_markers(self.events())], [1])
        tx.text("rC", "trois", _usage(1, 10, 20, 2))
        self.put(f"{SID}.jsonl", tx.text_bytes())
        second = self.run_import()
        self.assertEqual(second["files_read"], 1)
        self.assertEqual(len(_session_markers(self.events())), 1, "session active : total reecrit au plus toutes les 60 s")
        self.write_config({"request_idle_s": 1})         # * fichier au repos : derniere requete close, total ecrit
        third = self.run_import()
        self.assertEqual(third["open_files"], 0)
        self.assertEqual(sorted(m["usage"]["requests"] for m in _session_markers(self.events())), [1, 3])
        sess = T.load_index(str(self.home))["sessions"][SID]
        self.assertEqual(len(sess["usage_eids"]), 1)
        self.assertNotIn("usage_eid", sess)

    def test_long_subagent_transcript_path_is_kept_whole(self) -> None:
        main = Tx()
        main.prompt("go")
        main.text("rM", "ok", _usage(1, 10, 0, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", main.text_bytes())
        sub = Tx(agent="deep")
        sub.prompt("tache")
        sub.text("rs", "fait", _usage(2, 30, 40, 5), stop="end_turn")
        rel = f"{SID}/subagents/workflows/{'w' * 170}/agent-deep.jsonl"
        self.put(rel, sub.text_bytes())
        self.run_import()
        entry = _session_markers(self.events())[0]["session_meta"]["agents"]["deep"]
        key = f"{T.project_slug(CWD)}/{rel}"
        self.assertGreater(len(key), 200)
        self.assertEqual(entry["transcript"], key, "chemin entier, pas coupe a 200 caracteres")

    def test_sanitize_bounds_agent_transcripts_like_commands(self) -> None:
        path = "C--proj/s/subagents/" + "x" * 400 + "/agent-a.jsonl"
        ev = S.empty_event()
        ev["session_meta"] = {"agents": {"a": {"transcript": path, "requests": 1}, "b": {"requests": 2}}, "note": "y" * 300}
        out = sanitize_event(ev, b"k" * 32, {"max_command_chars": 2000})
        self.assertEqual(out["session_meta"]["agents"]["a"]["transcript"], path)
        self.assertEqual(out["session_meta"]["agents"]["b"], {"requests": 2})
        self.assertLess(len(out["session_meta"]["note"]), 300, "les autres valeurs restent bornees a 200")
        short = sanitize_event({**S.empty_event(), "session_meta": {"agents": {"a": {"transcript": path}}}}, b"k" * 32,
                               {"max_command_chars": 100})
        self.assertLessEqual(len(short["session_meta"]["agents"]["a"]["transcript"]), 120)


class CopiedHistory(_Base):
    """Contrat C7 : une session reprise recopie l'historique de la session d'origine ; il n'est compte qu'une fois."""

    def test_resumed_session_marks_copied_prefix_inherited_and_counts_only_its_own_requests(self) -> None:
        parent = Tx(start=datetime(2026, 11, 2, 9, 0, 0, tzinfo=timezone.utc))
        parent.prompt("SECRET A", "p1")
        parent.text("r1", "premier", _usage(3, 100, 0, 10), stop="end_turn")
        parent.prompt("SECRET B", "p2")
        parent.text("r2", "second", _usage(2, 50, 100, 20), stop="end_turn")
        self.put(f"{SID}.jsonl", parent.text_bytes())
        time.sleep(0.05)                                # * la reprise nait apres la session d'origine
        own = Tx(start=parent.t + timedelta(hours=1))
        own.n = 1000                                    # * lignes propres : uuid nouveaux
        own.prompt("SECRET C", "p3")
        own.text("r3", "troisieme", _usage(1, 20, 150, 5), stop="end_turn")
        child = [ln.replace(SID, SID2) for ln in parent.lines + own.lines]
        self.put(f"{SID2}.jsonl", ("\n".join(child) + "\n").encode("utf-8"))
        self.run_import()
        evs = self.events(SID2)
        responses = [e for e in evs if e["phase"] == S.PHASE_USAGE and e["usage"]["scope"] == "response"]
        self.assertEqual([e["usage"]["response_id"] for e in responses], ["r3"], "requetes recopiees : aucun releve")
        total = _session_markers(evs)[0]
        self.assertEqual(total["usage"]["requests"], 1)
        self.assertEqual(total["usage"]["output_tokens"], 5)
        self.assertEqual(total["session_meta"]["copied_history"], {"from": [SID], "requests": 2, "lines": 4})
        inherited = {e["session_meta"].get("message_id") for e in self.of(evs, S.PHASE_MESSAGE)
                     if e["evidence"].get("inherited_from_parent")}
        self.assertEqual(inherited, {"m-u1", "m-u2", "m-u3", "m-u4"})
        own_msgs = [e for e in self.of(evs, S.PHASE_MESSAGE) if not e["evidence"].get("inherited_from_parent")]
        self.assertEqual(sorted(e["session_meta"]["message_id"] for e in own_msgs), ["m-u1001", "m-u1002"])
        start = self.of(evs, S.PHASE_SESSION_START)
        self.assertEqual(len(start), 1)
        self.assertNotIn("inherited_from_parent", start[0]["evidence"], "le debut de la reprise est le sien")
        self.assertEqual(session_tokens(self.view(SID2))["requests"], 1)
        # * La session d'origine garde tout.
        origin = _session_markers(self.events(SID))[0]
        self.assertEqual(origin["usage"]["requests"], 2)
        self.assertNotIn("copied_history", origin["session_meta"])
        self.assertEqual(self.run_import()["events_written"], 0)


class HookRace(_Base):
    """Contrat C4 avec des hooks lances en arriere-plan : leur evenement peut arriver apres la lecture du transcript."""

    def _hooks(self, seconds_ago: float) -> Synth:
        s = Synth(self.home, session_id=SID, cwd=CWD, cfg=self.cfg)
        s.t = time.time_ns() - int(seconds_ago * 1e9)
        return s

    def test_unseen_call_is_held_then_skipped_if_the_hook_writes_it_late(self) -> None:
        s = self._hooks(20)
        s.session_start()
        s.user_prompt()
        tx = Tx(start=_ago(12))
        tx.prompt("SECRET PROMPT")
        tx.tool("rA", "toolu_0001", "Read", {"file_path": os.path.join(CWD, "a.py")}, _usage(1, 100, 0, 10))
        tx.result("toolu_0001", "x" * 40)
        tx.tool("rB", "toolu_T9", "Bash", {"command": "echo hi"}, _usage(1, 50, 100, 10))
        tx.result("toolu_T9", "SECRET OUTPUT")
        tx.text("rC", "fin", _usage(1, 20, 150, 5), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        evs = [e for e in self.events() if e["evidence"].get("import_source") == "claude:transcript"]
        self.assertEqual(self.of(evs, S.PHASE_START) + self.of(evs, S.PHASE_END), [], "retenus : delai des hooks")
        entry = T.load_index(str(self.home))["files"][f"{T.project_slug(CWD)}/{SID}.jsonl"]
        self.assertIsNotNone(entry["held_ns"])
        s.read("a.py", "x")                            # * le hook de toolu_0001 arrive en retard
        self.write_config({"hook_grace_s": 1})
        again = self.run_import()
        self.assertEqual((again["files_opened"], again["files_read"]), (1, 0), "relu pour liberer, sans ligne nouvelle")
        evs = [e for e in self.events() if e["evidence"].get("import_source") == "claude:transcript"]
        self.assertEqual(sorted(e["call_id"] for e in self.of(evs, S.PHASE_START)), ["toolu_T9"])
        self.assertEqual(sorted(e["call_id"] for e in self.of(evs, S.PHASE_END)), ["toolu_T9"])
        end = self.of(evs, S.PHASE_END)[0]
        self.assertIsNotNone(end["target"], "entree relue dans le transcript a la liberation")
        view = self.view()
        self.assertEqual(view.counts.get("duplicate_events", 0), 0)
        self.assertEqual(sum(1 for c in view.calls if c.call_id == "toolu_0001"), 1)
        # * Index en memoire (son ecriture sur disque est espacee pendant un suivi continu).
        self.assertIsNone(T._index_for(str(self.home))["files"][f"{T.project_slug(CWD)}/{SID}.jsonl"]["held_ns"])

    def test_markers_before_late_installed_hooks_come_from_the_transcript(self) -> None:
        t0 = _ago(7200)
        tx = Tx(start=t0)
        tx.prompt("avant les hooks", "p1")
        tx.text("r1", "un", _usage(1, 10, 0, 2), stop="end_turn")
        tx.t = t0 + timedelta(seconds=3600) - timedelta(milliseconds=500)
        tx.prompt("apres", "p2")
        tx.text("r2", "deux", _usage(1, 10, 10, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        s = Synth(self.home, session_id=SID, cwd=CWD, cfg=self.cfg)
        s.t = int((t0 + timedelta(seconds=3600)).timestamp() * 1e9)      # * hooks installes une heure apres le debut
        s.user_prompt()
        s.stop()
        self.run_import()
        evs = [e for e in self.events() if e["evidence"].get("import_source") == "claude:transcript"]
        self.assertEqual(len(self.of(evs, S.PHASE_SESSION_START)), 1, "aucun SessionStart des hooks")
        self.assertEqual([e["turn_id"] for e in self.of(evs, S.PHASE_TURN_START)], ["p1"])
        self.assertEqual([e["session_meta"]["stop_reason"] for e in self.of(evs, S.PHASE_TURN_END)], ["end_turn"])
        self.assertEqual(len(self.of(evs, S.PHASE_TURN_END)), 1, "le tour couvert par les hooks n'est pas double")


class ReaderRobustness(_Base):
    def test_unexpected_line_is_skipped_counted_and_reported_once(self) -> None:
        tx = Tx()
        tx.prompt("go")
        tx.text("rA", "un", _usage(1, 10, 0, 2), stop="end_turn")
        tx.lines.append(DEEP)
        # * Champ d'un autre type (liste attendue) : lu comme vide, plus de TypeError (liste + texte).
        tx.attachment({"type": "deferred_tools_delta", "addedNames": ["WebFetch"], "readdedNames": "Grep",
                       "addedLines": "WebFetch", "removedNames": []})
        tx.prompt("encore", "p2")
        tx.text("rB", "deux", _usage(1, 10, 10, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        out = self.run_import()
        self.assertEqual(out["bad_lines"], 1)
        responses = sorted(e["usage"]["response_id"] for e in self.events()
                           if e["phase"] == S.PHASE_USAGE and e["usage"]["scope"] == "response")
        self.assertEqual(responses, ["rA", "rB"], "la suite du fichier est lue")
        inv = [e["session_meta"]["inventory"] for e in self.of(self.events(), S.PHASE_CONTEXT_INVENTORY)]
        self.assertEqual([i["kind"] for i in inv], ["deferred_tools"])
        diags = _diags(self.home, "transcript_bad_line")
        self.assertEqual([(d["line"], d["error"], d["count"]) for d in diags], [(3, "RecursionError", 1)])
        tx.text("rC", "trois", _usage(1, 10, 20, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.assertEqual(self.run_import()["bad_lines"], 0)
        self.assertEqual(len(_diags(self.home, "transcript_bad_line")), 1, "signale une fois")

    def test_partial_last_line_is_not_reread_every_pass(self) -> None:
        tx = Tx(start=_ago(7200))
        tx.prompt("go")
        tx.text("rA", "un", _usage(1, 10, 0, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes() + b'{"type":"assistant","requestId":"rB"')
        first = self.run_import()
        self.assertEqual((first["files_read"], first["open_files"]), (1, 0), "inactif : requete close malgre la fin coupee")
        second = self.run_import()
        self.assertEqual((second["files_opened"], second["files_read"], second["skipped_unchanged"]), (0, 0, 1))
        tx.text("rB", "deux", _usage(1, 10, 10, 2), stop="end_turn")
        self.put(f"{SID}.jsonl", tx.text_bytes())
        self.assertEqual(self.run_import()["files_read"], 1)
        responses = sorted(e["usage"]["response_id"] for e in self.events()
                           if e["phase"] == S.PHASE_USAGE and e["usage"]["scope"] == "response")
        self.assertEqual(responses, ["rA", "rB"])

    def test_listing_failure_forgets_nothing(self) -> None:
        tx = Tx()
        tx.prompt("go")
        tx.text("rA", "un", _usage(1, 10, 0, 2), stop="end_turn")
        path = self.put(f"{SID}.jsonl", tx.text_bytes())
        self.run_import()
        index = T.load_index(str(self.home))
        root = os.path.abspath(str(self.projects))
        self.assertEqual(T._forget_missing(str(self.home), index, {}, root), 0, "dossier liste vide, fichier present")
        self.assertEqual(len(index["files"]), 1)
        os.unlink(longpath(path))
        self.assertEqual(T._forget_missing(str(self.home), index, {}, root), 1)
        self.assertEqual(index["files"], {})


class RolloutFixes(_RolloutBase):
    def test_unexpected_rollout_line_is_skipped_and_reported_once(self) -> None:
        b = _main()
        lines = b.text().splitlines()
        lines.insert(3, DEEP)
        p = self.plain(RolloutBuilder(ROOT), "\n".join(lines) + "\n")
        out = R.import_rollouts(self.store, self.cfg, [str(p)])
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["lines"], len(lines))
        self.assertEqual(len(self.view().calls), 4, "la suite du rollout est lue")
        st = R.load_state(str(self.home))["files"][RIO.state_key(str(p))]
        self.assertEqual((st["bad_lines"], st["bad_line"]["error"]), (1, "RecursionError"))
        self.assertEqual(len(_diags(self.home, "rollout_bad_line")), 1)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"timestamp": "2026-09-19T11:00:00.000Z", "type": "compacted",
                                 "payload": {"window_number": "pas un nombre"}}) + "\n")
        self.assertEqual(R.import_rollouts(self.store, self.cfg, [str(p)])["errors"], [])
        self.assertEqual(len(_diags(self.home, "rollout_bad_line")), 1)

    def test_safe_numbers(self) -> None:
        self.assertEqual([R._as_int(v) for v in (3, 2.9, "7", "x", None, True, float("nan"), float("inf"), [1])],
                         [3, 2, 7, 0, 0, 0, 0, 0, 0])
        self.assertEqual(R._duration_ms({"secs": 1, "nanos": "x"}), 1000)
        self.assertEqual(R._duration_ms({"secs": float("inf")}), 0)
        self.assertEqual(R._usage_numbers({"input_tokens": "12", "output_tokens": None})["input_tokens"], 12)

    def test_damaged_zst_keeps_decoded_lines_and_is_reported_once(self) -> None:
        rnd = random.Random(7)
        b = RolloutBuilder(ROOT).meta()
        for i in range(1500):                          # * plusieurs blocs zstd (texte peu compressible)
            b.turn(f"turn-{i}", "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz ") for _ in range(300)))
        z = self.zst(b)
        blob = z.read_bytes()
        z.write_bytes(blob[: len(blob) * 2 // 3])      # * fichier tronque
        out = R.import_rollouts(self.store, self.cfg, [str(z)])
        self.assertGreater(out["lines"], 100, "lignes decompressees avant l'erreur gardees")
        self.assertLess(out["lines"], len(b.lines))
        self.assertEqual(len(out["errors"]), 1)
        self.assertIn("endommage", out["errors"][0])
        st = R.load_state(str(self.home))["files"][RIO.state_key(str(z))]
        self.assertIsNotNone(st["sig"])
        self.assertIn("damaged", st)
        again = R.import_rollouts(self.store, self.cfg, [str(z)])
        self.assertEqual((again["errors"], again["files"], again["lines"]), ([], 0, 0), "ni relu ni resignale")

    def test_unbounded_import_reads_and_writes_by_chunks(self) -> None:
        text = _main().text()
        p = self.plain(RolloutBuilder(ROOT), text)
        calls: list[int] = []
        real = R.write_events

        def counting(store: Any, sid: Any, events: list[dict[str, Any]]) -> Any:
            calls.append(len(events))
            return real(store, sid, events)

        with mock.patch.object(R, "CHUNK_BYTES", 1500), mock.patch.object(R, "write_events", counting):
            out = R.import_rollouts(self.store, self.cfg, [str(p)])
        self.assertEqual((out["errors"], out["files"], out["more"]), ([], 1, 0))
        self.assertEqual(out["lines"], len(text.splitlines()))
        self.assertGreater(len(calls), 2, "plusieurs tranches, chacune ecrite avant la suivante")
        st = R.load_state(str(self.home))["files"][RIO.state_key(str(p))]
        self.assertEqual(st["offset"], len(text.encode("utf-8")))
        self.assertEqual(len(self.view().calls), 4)


class CollectorFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_watch_keeps_a_growing_file_whose_date_stays_frozen(self) -> None:
        p = self.root / "rollout.jsonl"
        p.write_bytes(b"{}\n")
        old = time.time() - 10 * 3600
        os.utime(p, (old, old))
        w = D.Watch()
        now = time.monotonic()
        w.rebuild([str(p)], [], now)
        self.assertNotIn(str(p), w.sigs, "date ancienne et aucune croissance vue : hors veille")
        with open(p, "ab") as fh:
            fh.write(b"{}\n")
        os.utime(p, (old, old))                       # * Windows : date figee pendant l'ecriture
        w.rebuild([str(p)], [], now + 1)
        self.assertIn(str(p), w.sigs, "a grandi : surveille malgre sa date")
        with open(p, "ab") as fh:
            fh.write(b"{}\n")
        os.utime(p, (old, old))
        self.assertTrue(w.changed())
        w2 = D.Watch()
        w2.rebuild([], [], now, grown=[str(p)])       # * index des imports au demarrage
        self.assertIn(str(p), w2.sigs)

    def test_background_mode_only_in_the_collectors_own_thread(self) -> None:
        seen: list[bool] = []

        def run() -> None:
            with D.background_thread(True) as began:
                seen.append(began)

        th = threading.Thread(target=run)
        th.start()
        th.join()
        self.assertEqual(seen, [False], "fil d'une console : jamais en arriere-plan (GIL)")
        with D.background_thread(False) as began:
            self.assertFalse(began)

    def test_now_iso_takes_an_optional_time(self) -> None:
        self.assertEqual(F.now_iso(0), "1970-01-01T00:00:00Z")
        self.assertRegex(F.now_iso(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertFalse(hasattr(D, "_now_iso"))

    def test_oversized_hook_event_gets_the_store_reduction(self) -> None:
        payload = {"session_id": "s1", "hook_event_name": "PreToolUse", "tool_name": "mcp__srv__do", "tool_use_id": "t1",
                   "cwd": CWD, "tool_input": {f"k{i}": "v" * 900 for i in range(4)}}

        def ingest(limit: int | None) -> tuple[str | None, str | None]:
            home = self.root / f"home-{limit}"
            home.mkdir()
            (home / "config.json").write_text(json.dumps({"max_event_bytes": limit} if limit else {}), encoding="utf-8")
            return ingest_payload(dict(payload), "claude-code", home, load_config(home))

        full, _ = ingest(None)
        size = len(Path(full or "").read_bytes())
        path, incident = ingest(size - 1)              # * un octet de trop : reduit (meme regle que les imports)
        self.assertIsNone(incident)
        ev = json.loads(Path(path or "").read_text(encoding="utf-8"))
        self.assertEqual(ev["params"], {"_dropped": "event too large"})
        self.assertIn(f"store: event too large (> {size - 1} octets)", ev["warnings"])
        self.assertEqual((ev["call_id"], ev["tool_name"], ev["mcp_server"]), ("t1", "mcp__srv__do", "srv"))
        self.assertLessEqual(len(Path(path or "").read_bytes()), size - 1)

    def test_crash_note_rotates_like_the_store(self) -> None:
        diag = self.root / "home" / "diagnostics"
        diag.mkdir(parents=True)
        for i in range(20):
            (diag / f"{i:020d}-1-hook_crash.json").write_text("{}", encoding="utf-8")
        (diag / "notes.txt").write_text("x", encoding="utf-8")
        (diag / "_dropped.json").write_text(json.dumps({"dropped": 5}), encoding="utf-8")
        with mock.patch.object(HE, "MAX_DIAGNOSTICS", 20):
            HE._crash_note(["--client", "claude-code", "--home", str(self.root / "home")], ImportError("casse"))
        names = sorted(p.name for p in diag.glob("*.json") if not p.name.startswith("_"))
        self.assertEqual(len(names), 20 - (1 + 20 // 10) + 1, "les plus anciens retires, le nouvel incident ecrit")
        self.assertNotIn(f"{0:020d}-1-hook_crash.json", names)
        self.assertTrue(names[-1].endswith("-hook_crash.json") and not names[-1].startswith("0000"))
        self.assertTrue((diag / "notes.txt").exists(), "seuls les incidents comptent et tournent")
        self.assertEqual(json.loads((diag / "_dropped.json").read_text(encoding="utf-8"))["dropped"], 5 + 3)
        self.assertEqual(EventStore(self.root / "home", load_config(self.root / "home")).diagnostics_dropped(), 8)


if __name__ == "__main__":
    unittest.main()
