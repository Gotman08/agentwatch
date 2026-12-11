"""Couts du collecteur : chaque raccourci donne exactement le resultat du calcul d'origine.

# * Les textes ci-dessous sont SYNTHETIQUES : ils reproduisent les cas des donnees reelles (paragraphes ASCII ou
#   accentues, mots repetes d'un message a l'autre) sans en reprendre le contenu.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from agentwatch.collector import daemon as D
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.config import load_config
from tests.test_rollouts import ROOT, RolloutBuilder


def _reference_signature(norm: str, sig: tuple[bytes, list[tuple[int, int]]]) -> str | None:
    """paragraph_signature avant le cache : NFKD sur tout le texte, 32 permutations recalculees pour chaque mot."""
    plain = "".join(ch for ch in unicodedata.normalize("NFKD", norm) if not unicodedata.combining(ch))
    words = {w[:6] for w in R._WORD_RE.findall(plain) if w not in R._STOP}
    if len(words) < 4:
        return None
    wkey, params = sig
    hs = [int.from_bytes(hashlib.blake2b(w.encode("utf-8"), key=wkey, digest_size=8).digest(), "big") for w in words]
    return "".join(f"{min((a * h + b) % R._SIG_P for h in hs) & 0xFFFF:04x}" for a, b in params)


PARAGRAPHS = [
    "rappel : ne jamais toucher au dossier content, seulement source.",
    "rappel important : ne touche jamais le dossier content ; travaille seulement dans source.",
    "lance la suite de tests unitaires puis envoie le rapport de couverture.",
    "verifie que le depot compile avant de pousser la branche principale.",
    "vérifie que le dépôt compile avant de pousser la branche principale.",         # * accents retires par NFKD
    "la ﬁnale du ﬁchier ｃｏｎｆｉｇ reste à revoir après la réunion de lundi.",      # * ligature, pleine chasse
    "the quick brown fox jumps over the lazy dog while the build keeps running.",
    "trois mots seulement",                                                          # * moins de 4 mots : None
    "",
]


class ParagraphSignatureTests(unittest.TestCase):
    def setUp(self) -> None:
        R._SIG_CACHE.clear()

    def tearDown(self) -> None:
        R._SIG_CACHE.clear()

    def test_cached_signature_equals_the_original_computation(self) -> None:
        for key in (b"k" * 32, b"z" * 32):
            sig = R.signature_params(key)
            for _ in range(2):                      # * deuxieme tour : tous les mots viennent du cache
                for p in PARAGRAPHS:
                    self.assertEqual(R.paragraph_signature(p, sig), _reference_signature(p, sig), p)

    def test_full_cache_still_gives_the_same_signature(self) -> None:
        sig = R.signature_params(b"k" * 32)
        with mock.patch.object(R, "_SIG_CACHE_WORDS", 5):
            for p in PARAGRAPHS * 2:
                self.assertEqual(R.paragraph_signature(p, sig), _reference_signature(p, sig), p)
            self.assertLessEqual(len(R._SIG_CACHE[sig[0]][1]), 5)

    def test_other_permutations_with_the_same_word_key_do_not_reuse_the_cache(self) -> None:
        wkey, params = R.signature_params(b"k" * 32)
        p = PARAGRAPHS[0]
        R.paragraph_signature(p, (wkey, params))
        other = [(a, (b + 1) % R._SIG_P) for a, b in params]
        self.assertEqual(R.paragraph_signature(p, (wkey, other)), _reference_signature(p, (wkey, other)))


class RolloutStateSaveTests(unittest.TestCase):
    """Suivi en direct d'un rollout : un passage ecrit l'etat de l'import une fois, et le collecteur ne le relit pas
    s'il n'a pas change sur disque (1 Mo de JSON a pleine echelle, reecrit deux fois et relu a chaque passage)."""

    def setUp(self) -> None:
        R._KEPT_STATE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.sessions = root / "home", root / "sessions"
        self.day = self.sessions / "2026" / "09" / "19"
        self.day.mkdir(parents=True)
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(self.sessions)},
                                                           "rollouts": {"background_priority": False},
                                                           "collector": {"background_priority": False}}), encoding="utf-8")
        self.cfg = load_config(self.home)
        self.store = EventStore(self.home, self.cfg)
        self.b = RolloutBuilder(ROOT).meta().turn("turn-1", "Merci de verifier le build avant la livraison.")
        self.b.exec_("call_1", [self.b.cmd("exec-a", "git status", "rien a signaler")])
        self.path = self.day / f"rollout-2026-09-19T10-00-00-{ROOT}.jsonl"
        self._flush()

    def tearDown(self) -> None:
        R._KEPT_STATE.clear()
        self.tmp.cleanup()

    def _flush(self) -> None:
        self.path.write_text(self.b.text(), encoding="utf-8", newline="\n")

    def _grow(self, call: str) -> None:
        self.b.exec_(call, [self.b.cmd("exec-" + call, "git diff --stat", "1 file changed")])
        self._flush()

    def test_a_live_pass_writes_the_state_once_with_its_trace(self) -> None:
        R.import_changed_rollouts(self.store, self.cfg)
        self._grow("call_2")
        with mock.patch.object(R, "save_state", wraps=R.save_state) as save:
            out = R.import_changed_rollouts(self.store, self.cfg)
        self.assertGreater(out["events"], 0)
        self.assertEqual(save.call_count, 1)            # * avant : apres la tranche, puis de nouveau pour last_run
        st = R.load_state(str(self.home))
        run = dict(st["last_run"])
        self.assertTrue(run.pop("time"))
        self.assertEqual(run, {"files_checked": 1, "files_read": 1, "lines": out["lines"], "events": out["events"],
                               "errors": 0})
        self.assertEqual((st["last_import"]["files"], st["last_import"]["events"]), (1, out["events"]))
        self.assertEqual(st["last_import"]["time"], st["last_run"]["time"])

    def test_an_error_after_the_last_slice_still_records_the_trace(self) -> None:
        missing = str(self.day / "rollout-2026-09-19T11-00-00-01a0aaaa-0000-7000-8000-00000000dead.jsonl")
        with mock.patch.object(R, "save_state", wraps=R.save_state) as save:
            R.import_rollouts(self.store, self.cfg, [str(self.path), missing])
        self.assertEqual(save.call_count, 2)
        st = R.load_state(str(self.home))
        self.assertEqual((st["last_run"]["files_checked"], st["last_run"]["files_read"], st["last_run"]["errors"]), (2, 1, 1))
        self.assertEqual(len(st["errors"]), 1)

    def test_the_collector_reuses_its_state_until_the_file_changes(self) -> None:
        home = self.store.home_s
        R.import_changed_rollouts(self.store, self.cfg, reuse_state=True)
        kept = R._KEPT_STATE[home][1]
        kept["_marque"] = 1                              # * en memoire seulement : une relecture la perdrait
        R.import_changed_rollouts(self.store, self.cfg, reuse_state=True)
        self.assertIs(R._KEPT_STATE[home][1], kept)      # * passage sans changement : rien relu
        self._grow("call_2")
        out = R.import_changed_rollouts(self.store, self.cfg, reuse_state=True)
        self.assertGreater(out["events"], 0)
        self.assertIs(R._KEPT_STATE[home][1], kept)      # * ecrit par ce processus : toujours le meme etat
        disk = R.load_state(home)
        disk.pop("_marque")
        kept.pop("_marque")
        self.assertEqual(disk, kept)
        # * Etat reecrit par un autre processus (import en ligne de commande) : relu.
        R.save_state(home, {**R.load_state(home), "externe": 1})
        R.import_changed_rollouts(self.store, self.cfg, reuse_state=True)
        self.assertIsNot(R._KEPT_STATE[home][1], kept)
        self.assertEqual(R._KEPT_STATE[home][1].get("externe"), 1)

    def test_a_failed_pass_forgets_the_kept_state(self) -> None:
        home = self.store.home_s
        R.import_changed_rollouts(self.store, self.cfg, reuse_state=True)
        with mock.patch.object(R, "plan_rollouts", side_effect=RuntimeError("panne")):
            with self.assertRaises(RuntimeError):
                R.import_changed_rollouts(self.store, self.cfg, reuse_state=True)
        self.assertNotIn(home, R._KEPT_STATE)

    def test_the_continuous_collector_keeps_the_state_between_passes(self) -> None:
        col = D.Collector(self.home, self.cfg, codex_sessions_dir=self.sessions, sources=("codex",))
        with mock.patch.object(R, "import_changed_rollouts", wraps=R.import_changed_rollouts) as icr:
            col.run_once()
        self.assertTrue(icr.call_args.kwargs.get("reuse_state"))


if __name__ == "__main__":
    unittest.main()
