"""Couts du collecteur : chaque raccourci donne exactement le resultat du calcul d'origine.

# * Les textes ci-dessous sont SYNTHETIQUES : ils reproduisent les cas des donnees reelles (paragraphes ASCII ou
#   accentues, mots repetes d'un message a l'autre) sans en reprendre le contenu.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import random
import re
import tempfile
import time
import unicodedata
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from agentwatch import cli
from agentwatch.adapters import base as B
from agentwatch.collector import daemon as D
from agentwatch.collector import health as H
from agentwatch.collector import privacy as P
from agentwatch.collector import rollouts as R
from agentwatch.collector.store import EventStore
from agentwatch.collector.rollout_io import iso_to_ns
from agentwatch.config import load_config
from agentwatch.core import schema as S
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


def _segments(seq: list, limit: int = 20_000) -> list[list[str]]:
    """Chemins possibles d'un motif sre : pour chacun, les morceaux de texte litteral (en minuscules) qu'une
    correspondance contient forcement, chacun d'un seul tenant. Un element non litteral coupe le morceau en cours."""
    try:
        from re import _constants as C
    except ImportError:  # pragma: no cover - Python < 3.11
        import sre_constants as C  # type: ignore[no-redef]
    paths: list[list[str]] = [[""]]

    def cut(ps: list[list[str]]) -> list[list[str]]:
        return [p if p[-1] == "" else p + [""] for p in ps]

    def walk(items: list, ps: list[list[str]]) -> list[list[str]]:
        for op, av in items:
            if op is C.LITERAL:
                ps = [p[:-1] + [p[-1] + chr(av).lower()] for p in ps]
            elif op is C.IN:
                chars = set()
                for iop, iav in av:
                    if iop is C.LITERAL:
                        chars.add(chr(iav).lower())
                    elif iop is C.RANGE and iav[1] - iav[0] < 8:
                        chars.update(chr(c).lower() for c in range(iav[0], iav[1] + 1))
                    else:
                        chars = set()
                        break
                ps = [p[:-1] + [p[-1] + c] for p in ps for c in sorted(chars)] if 0 < len(chars) <= 8 else cut(ps)
            elif op is C.SUBPATTERN:
                ps = walk(list(av[3]), ps)
            elif op is C.BRANCH:
                ps = [q for alt in av[1] for q in walk(list(alt), ps)]
            elif op in (C.MAX_REPEAT, C.MIN_REPEAT):
                lo, hi, sub = av
                if lo == 0 and hi == 1:
                    ps = ps + walk(list(sub), ps)
                elif lo >= 1:
                    ps = cut(walk(list(sub), ps))
                else:
                    ps = cut(ps)
            elif op is C.ASSERT:
                ps = cut(walk(list(av[1]), cut(ps)))   # * texte voisin exige (lookahead, lookbehind)
            elif op in (C.ASSERT_NOT, C.AT):
                pass                                   # * largeur nulle : le morceau continue
            else:
                ps = cut(ps)
            if len(ps) > limit:
                raise AssertionError("motif trop combinatoire pour ce test")
        return ps

    return walk(seq, paths)


def _secret_reference(text: str, key: bytes) -> str:
    """mask_secrets sans le filtre : le motif applique a toutes les chaines."""
    with mock.patch.object(P, "_may_hold_secret", return_value=True):
        return P.mask_secrets(text, key)


KEY = b"k" * 32
SECRETS = [
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\n-----END RSA PRIVATE KEY-----",
    "-----begin private key-----\nabc\n-----end private key-----",
    "Authorization: Bearer abcdefghijklmnop1234",
    "BEARER abcdefghijklmnop1234",
    "api_key=abcdef123456", "API-KEY: 'abcdefgh1234'", "apikey = zzzzzzzzzz", "password=hunter2hunter2",
    "Passwd: s3cr3t!!", "PWD=abcdefgh", "client_secret: zzzzzzzz", "Private-Key=abcdefabcdef", "token: abcdef123",
    "access_token=ya29.abcdefgh", "Refresh-Token=1//abcdefgh", "auth_token=abcdefgh", "authorization=Basic_abcdef",
    "https://x.storage.googleapis.com/o?x-goog-signature=abcdef0123456789&x-goog-credential=svc%40p.iam",
    "https://s3.amazonaws.com/b?X-Amz-Credential=AKIDEXAMPLE%2F2026&X-Amz-Signature=fe5f80f77d5f",
    "https://cdn.example.net/a?Signature=abcdefgh123&Key-Pair-Id=K2JCJMDEHXQW5F",
    "https://acct.blob.core.windows.net/c?sig=abc%2Bdef%3D",
    "AKIAABCDEFGHIJKLMNOP", "asiaABCDEFGHIJKLMNOP", "ghp_" + "a" * 36, "GHO_" + "B" * 30, "ghs_" + "c1" * 12,
    "github_pat_" + "a" * 30, "sk-ant-" + "a" * 20, "SK-proj-" + "Z" * 20, "sk-" + "x" * 16, "xoxb-1234567890-abc",
    "eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeKKF2QT4", "AIza" + "a" * 35, "https://user:pa55word@host.example/x",
    "git clone https://oauth2:glpat-abcdefgh@gitlab.example/x.git",
    "ſecret=abcdefgh",                       # * U+017F : re.I le replie sur s
    "api_\u212aey=abcdef123456",            # * U+212A (signe kelvin) : replie sur k
    "mot de passe : password=élan-du-matin",
]
CLEAN = ["Get-Content Source/a.cpp -TotalCount 40", "C:\\Users\\x\\proj\\build.ps1", "git status --short",
         "rien a signaler", "{\"cmd\": \"ls -la\", \"cwd\": \"/home/x\"}", "ratio: 0.5", "https://example.com/a/b",
         "x = 1 + 2", "keyboard layout", "ghost_town", "task-runner", "the monkey sat", "ébauche du plan"]


class SecretPrefilterTests(unittest.TestCase):
    """Le filtre ecarte avant le motif les chaines qui ne peuvent contenir aucun secret : meme resultat qu'avant."""

    def test_every_alternative_of_the_pattern_needs_one_of_the_anchors(self) -> None:
        try:
            from re import _parser as sre_parse
        except ImportError:  # pragma: no cover - Python < 3.11
            import sre_parse  # type: ignore[no-redef]
        tree = sre_parse.parse(P._SECRET_RE.pattern, P._SECRET_RE.flags)
        paths = _segments(list(tree))
        self.assertGreater(len(paths), 100)
        for segs in paths:
            hit = (any(a in seg for seg in segs for a in P._SECRET_ANCHORS)
                   or (any(a in seg for seg in segs for a in P._KV_ANCHORS) and any(":" in seg or "=" in seg for seg in segs))
                   or (any("://" in seg for seg in segs) and any("@" in seg for seg in segs)))
            self.assertTrue(hit, f"alternative sans ancrage du filtre : {segs}")

    def test_real_secret_forms_are_still_masked(self) -> None:
        for s in SECRETS:
            masked = P.mask_secrets(s, KEY)
            self.assertIn("<secret:", masked, s)
            self.assertEqual(masked, _secret_reference(s, KEY), s)

    def test_strings_without_anchor_skip_the_pattern_unchanged(self) -> None:
        for s in CLEAN:
            self.assertEqual(P.mask_secrets(s, KEY), _secret_reference(s, KEY), s)
        with mock.patch.object(P, "_SECRET_RE") as rx:
            self.assertEqual(P.mask_secrets("git status --short", KEY), "git status --short")
            rx.sub.assert_not_called()

    def test_random_strings_give_the_same_output_as_the_pattern_alone(self) -> None:
        rnd = random.Random(20261211)
        parts = ["api", "Key", "_", "-", "=", ":", " ", "token", "Bearer", "bearer ", "sig", "://", "@", "ghp_", "gHs_",
                 "sk-", "xoxp-", "eyJ", ".", "AKIA", "aIzA", "pass", "PWD", "auth", "-----BEGIN ", "PRIVATE KEY-----",
                 "-----END ", "'", '"', "/", "ſ", "K", "é", "\n", "x", "Z9", "abcdefgh", "0123456789ABCDEF"]
        texts = ["".join(rnd.choice(parts) for _ in range(rnd.randint(1, 14))) for _ in range(4000)]
        with mock.patch.object(P, "_may_hold_secret", return_value=True):
            expected = [P.mask_secrets(s, KEY) for s in texts]
        for s, want in zip(texts, expected):
            self.assertEqual(P.mask_secrets(s, KEY), want, repr(s))
        self.assertGreater(sum(want != s for s, want in zip(texts, expected)), 100)     # * des secrets dans le lot


class FixedCostTests(unittest.TestCase):
    """Couts fixes par evenement : HMAC sans recalcul des blocs de cle, dossier utilisateur calcule une fois."""

    def test_hmac_with_cached_pads_matches_the_standard_library(self) -> None:
        rnd = random.Random(7)
        for klen in (16, 32, 64, 65, 100):
            key = bytes(rnd.randrange(256) for _ in range(klen))
            for size in (0, 1, 63, 64, 65, 1024, 20_000):
                msg = bytes(rnd.randrange(256) for _ in range(size))
                for _ in range(2):                       # * deuxieme appel : blocs de cle repris du cache
                    self.assertEqual(P.hmac_sha256_hex(key, msg), hmac.new(key, msg, hashlib.sha256).hexdigest())
        self.assertEqual(P.fingerprint(KEY, "cafe"), hmac.new(KEY, "cafe".encode(), hashlib.sha256).hexdigest())

    @unittest.skipIf(os.name == "nt", "HOME n'est pas lu par expanduser sous Windows")
    def test_user_home_follows_the_environment(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": "/home/alice"}):
            self.assertEqual(P.user_home(), "/home/alice")
            self.assertEqual(P.user_home(), os.path.expanduser("~"))
        with mock.patch.dict(os.environ, {"HOME": "/home/bob"}):
            self.assertEqual(P.user_home(), "/home/bob")

    @unittest.skipIf(os.name == "nt", "HOME n'est pas lu par expanduser sous Windows")
    def test_sanitize_event_masks_the_current_home(self) -> None:
        from agentwatch.collector.ingest import sanitize_event
        from agentwatch.core import schema as S
        for user in ("alice", "bob"):
            with mock.patch.dict(os.environ, {"HOME": f"/home/{user}"}):
                ev = S.empty_event()
                ev.update(cwd=f"/home/{user}/proj", target=f"/home/{user}/proj/a.py", target_kind="path")
                out = sanitize_event(ev, KEY, {})
                self.assertEqual((out["cwd"], out["target"]), ("~/proj", "~/proj/a.py"))


# * Motifs d'origine (avant l'ancrage sur un chiffre), reference des tests ci-dessous.
_OLD_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
                        r"|\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b|\b\d{10,13}(?:\.\d+)?\b")
_OLD_DUR_RE = re.compile(r"(?i)\b\d+(?:[.,]\d+)?\s?(?:ms|us|ns|s|sec|secs|second|seconds|seconde|secondes|min|mins|minute|"
                         r"minutes|h|hr|hrs|hour|hours|heure|heures|d|day|days|jour|jours)\b")


class TimeNeutralizationTests(unittest.TestCase):
    """Heures et durees neutralisees dans un resultat d'outil (detecteur G) : memes remplacements qu'avant."""

    CASES = [
        "job 42 en cours depuis 12 min (2026-12-11T09:57:16.737Z)", "uptime 3 days, 04:05:06", "a1:23:45 b12:34:56,789",
        "epoch 1764000000 et 1764000000123.5 ; id 17640000001234", "x1764000000", "_1764000000", "12345678901234",
        "2026-12-11 9:05 +01:00", "2026-12-11T09:57-0530", "attendu 1.5s puis 250 ms, 2,5 heures, 3jours", "v2 4s",
        "4S 5MS 6Min 7Hours", "pas de chiffre ici", "", "1", "12:3", "1:23:45.6789", "a12:00:00", "é12:00:00",
        "١٢:٣٠:٤٥", "x١٢٣s", "_12s", "9.5,3 s", "2026-12-11T", "07:08:09Z", "123456789012s", "Ⅻ12:00:00",
    ]

    def test_digit_led_patterns_replace_exactly_like_the_old_ones(self) -> None:
        for s in self.CASES:
            want = _OLD_DUR_RE.sub("<d>", _OLD_TS_RE.sub("<t>", s))
            self.assertEqual(B._DUR_RE.sub("<d>", B._TS_RE.sub("<t>", s)), want, s)
            self.assertEqual(B._TS_RE.sub("<t>", s), _OLD_TS_RE.sub("<t>", s), s)
            self.assertEqual(B._DUR_RE.sub("<d>", s), _OLD_DUR_RE.sub("<d>", s), s)

    def test_random_mixes_of_digits_letters_and_separators(self) -> None:
        rnd = random.Random(3)
        parts = ["1", "12", "123", "2026-12-11", "T", " ", "10:", "09:57", ":30", ".5", ",25", "Z", "+01:00", "-0530",
                 "ms", "s", "min", "h", "jours", "Days", "a", "_", "x1", "١٢", "é", "1764000000", ".123", "-", "/"]
        for _ in range(20_000):
            s = "".join(rnd.choice(parts) for _ in range(rnd.randint(1, 10)))
            self.assertEqual(B._DUR_RE.sub("<d>", B._TS_RE.sub("<t>", s)),
                             _OLD_DUR_RE.sub("<d>", _OLD_TS_RE.sub("<t>", s)), repr(s))

    def test_result_facts_are_unchanged_on_a_waiting_output(self) -> None:
        fp = lambda s: hashlib.sha256(s.encode()).hexdigest()   # noqa: E731
        a = B.result_facts("Job 7 still running (elapsed 12 min, 2026-12-11T09:57:16Z)", "success", fp, tool="job_status")
        b = B.result_facts("Job 7 still running (elapsed 14 min, 2026-12-11T09:59:30Z)", "success", fp, tool="job_status")
        self.assertEqual(a["state_fp"], b["state_fp"])
        self.assertEqual(a["result_phase"], "in_progress")


def _iso_reference(ns: int) -> str:
    secs, rem = divmod(ns, 1_000_000_000)
    return datetime.fromtimestamp(secs, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{rem // 1_000_000:03d}Z"


class TimestampTests(unittest.TestCase):
    """Heures ecrites a la milliseconde : calculees en entiers, jamais la milliseconde precedente."""

    def test_the_raw_millisecond_is_kept(self) -> None:
        ns = iso_to_ns("2026-11-23T09:27:16.737Z")       # * cas reel : `sessions` affichait .736Z
        assert ns is not None
        self.assertEqual(S.iso_ns(ns), "2026-11-23T09:27:16.737Z")
        self.assertEqual(S.now_iso(ns / 1e9), "2026-11-23T09:27:16.737Z")
        self.assertEqual(S.now_iso(1758276000.1), "2025-09-19T10:00:00.100Z")

    def test_millisecond_and_microsecond_times_round_trip(self) -> None:
        rnd = random.Random(11)
        for _ in range(20_000):
            ms = rnd.randrange(1_600_000_000_000, 1_900_000_000_000)
            us = ms * 1000 + rnd.randrange(1000)
            for ns in (ms * 1_000_000, us * 1000):
                want = _iso_reference(ns)
                self.assertEqual(S.iso_ns(ns), want)
                self.assertEqual(S.now_iso(ns / 1e9), want)

    def test_any_nanosecond_time_is_truncated_to_the_millisecond(self) -> None:
        rnd = random.Random(12)
        for ns in [0, 999_999, 1_000_000, 1_764_000_000_736_999_999, 1_764_000_000_737_000_000] + \
                  [rnd.randrange(10 ** 18, 2 * 10 ** 18) for _ in range(5000)]:
            self.assertEqual(S.iso_ns(ns), _iso_reference(ns))

    def test_now_and_empty_event_use_one_clock_reading(self) -> None:
        before = time.time_ns()
        ev = S.empty_event()
        self.assertGreaterEqual(ev["received_time_ns"], before)
        self.assertEqual(ev["received_time"], S.iso_ns(ev["received_time_ns"]))
        self.assertRegex(S.now_iso(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

    def test_imported_rollout_events_keep_their_line_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, sessions = root / "home", root / "sessions"
            day = sessions / "2026" / "11" / "23"
            day.mkdir(parents=True)
            home.mkdir()
            (home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(sessions)},
                                                          "rollouts": {"background_priority": False}}), encoding="utf-8")
            cfg = load_config(home)
            store = EventStore(home, cfg)
            b = RolloutBuilder(ROOT)
            b.t = datetime(2026, 11, 23, 9, 27, 16, 637_000, tzinfo=timezone.utc)
            b.meta().turn("turn-1", "Merci de verifier le build.")
            b.exec_("call_1", [b.cmd("exec-a", "git status", "ok")])
            b.end_turn("turn-1")
            p = day / f"rollout-2026-11-23T09-27-16-{ROOT}.jsonl"
            p.write_text(b.text(), encoding="utf-8")
            R.import_rollouts(store, cfg, [str(p)])
            line_times = {json.loads(line)["timestamp"] for line in b.lines}
            events = [json.loads(line) for f in (home / "segments").rglob("segment-*.jsonl")
                      for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertTrue(events)
            for ev in events:
                self.assertEqual(ev["received_time"], S.iso_ns(ev["received_time_ns"]))
            self.assertIn("2026-11-23T09:27:16.737Z", {ev["received_time"] for ev in events})
            stamped = [ev["received_time"] for ev in events if ev["received_time"] in line_times]
            self.assertGreater(len(stamped), len(events) // 2)

    def test_stored_early_millisecond_is_read_from_the_ns(self) -> None:
        # * Store ecrit avant la correction (cas reels 110b9991 et 01a1a265) : texte stocke d'une milliseconde en avance,
        #   jamais reecrit. Debut, fin, appels et marqueurs prennent l'heure des nanosecondes, a la lecture.
        from agentwatch.core.correlate import build_session
        t0 = iso_to_ns("2026-11-23T09:27:16.737Z")
        assert t0 is not None

        def ev(phase: str, ns: int, stored: str | None, **kw: object) -> dict[str, object]:
            e = S.empty_event()
            e.update({"client": "codex", "session_id": "s1", "phase": phase, "received_time_ns": ns, **kw})
            e["received_time"] = stored
            return e

        events = [ev(S.PHASE_SESSION_START, t0, "2026-11-23T09:27:16.736Z"),
                  ev(S.PHASE_START, t0 + 1_000_000, "2026-11-23T09:27:16.737Z", call_id="c1", tool_name="Bash",
                     tool_category=S.CAT_SHELL),
                  ev(S.PHASE_END, t0 + 263_000_000, "2026-11-23T09:27:16.999Z", call_id="c1", tool_name="Bash",
                     tool_category=S.CAT_SHELL, status=S.STATUS_SUCCESS),
                  ev(S.PHASE_TURN_END, t0 + 1_263_000_000, "2026-11-23T09:27:17.999Z")]
        stored_ids = [e["event_id"] for e in events]
        view = build_session(events, {})
        self.assertEqual((view.first_time, view.last_time), ("2026-11-23T09:27:16.737Z", "2026-11-23T09:27:18.000Z"))
        call = view.calls[0]
        self.assertEqual((call.start_time, call.end_time), ("2026-11-23T09:27:16.738Z", "2026-11-23T09:27:17.000Z"))
        self.assertEqual([m.time for m in view.markers], ["2026-11-23T09:27:16.737Z", "2026-11-23T09:27:18.000Z"])
        # * Rien de reecrit : texte stocke, identifiants et ordre inchanges.
        self.assertEqual(events[0]["received_time"], "2026-11-23T09:27:16.736Z")
        self.assertEqual([e["event_id"] for e in events], stored_ids)
        self.assertEqual(call.event_ids, stored_ids[1:3])
        # * Sans heure en nanosecondes : le texte stocke, comme avant.
        bare = ev(S.PHASE_SESSION_START, 0, "2026-11-23T09:27:16.736Z")
        bare["received_time_ns"] = None
        self.assertEqual(build_session([bare], {}).markers[0].time, "2026-11-23T09:27:16.736Z")


class CodexSilenceTests(unittest.TestCase):
    """Sante de la collecte Codex sur un dossier de rollouts copie puis lu jusqu'au bout : pas de panne annoncee."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.sessions = root / "home", root / "sessions"
        self.day = self.sessions.joinpath(*time.strftime("%Y %m %d", time.localtime()).split())
        self.day.mkdir(parents=True)
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"health": {"codex_sessions_dir": str(self.sessions)},
                                                           "rollouts": {"background_priority": False}}), encoding="utf-8")
        self.cfg = load_config(self.home)
        self.store = EventStore(self.home, self.cfg)
        # * Fil termine il y a 15 jours, fichier copie maintenant : date de modification de la copie, bien apres.
        self.b = RolloutBuilder(ROOT)
        self.b.t = datetime.now(timezone.utc) - timedelta(days=15, hours=1)
        self.b.meta().turn("turn-1", "Merci de verifier le build.")
        self.b.exec_("call_1", [self.b.cmd("exec-a", "git status", "ok")])
        self.b.end_turn("turn-1")
        self.path = self.day / f"rollout-2026-11-26T09-57-00-{ROOT}.jsonl"
        self.path.write_text(self.b.text(), encoding="utf-8")
        R.import_rollouts(self.store, self.cfg, [str(self.path)])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _codex(self) -> dict:
        return next(r for r in H.collection_status(self.home, self.cfg, self.store) if r["client"] == "codex")

    def test_a_copied_rollout_read_to_the_end_is_not_a_silent_failure(self) -> None:
        state = R.load_state(str(self.home))
        last_ns = next(iter(state["files"].values()))["last_ns"]
        self.assertGreater(self.path.stat().st_mtime - last_ns / 1e9, 14 * 86400)
        self.assertAlmostEqual(H.client_activity_mtime("codex", self.cfg, state) or 0, last_ns / 1e9, delta=1)
        row = self._codex()
        self.assertEqual((row["state"], row["code"]), ("ok", "ok"), row["detail_fr"])
        self.assertEqual([w for w in H.check_collection(self.home, self.cfg, self.store) if w["client"] == "codex"], [])

    def test_a_rollout_written_after_its_import_is_still_a_silence_shown_in_days(self) -> None:
        self.b.t = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.b.turn("turn-2", "Et maintenant ?")
        self.path.write_text(self.b.text(), encoding="utf-8")       # * Codex ecrit encore, rien ne le lit
        row = self._codex()
        self.assertEqual((row["state"], row["code"]), ("stale", "silent_since_activity"))
        self.assertIn("(15 j sans evenement)", row["detail_fr"])

    def test_gaps_are_written_in_minutes_hours_or_days(self) -> None:
        self.assertEqual([H._gap(s) for s in (45 * 60, 119 * 60, 2 * 3600, 47 * 3600 + 59 * 60, 48 * 3600, 21882 * 60)],
                         ["45 min", "119 min", "2 h", "47 h", "2 j", "15 j"])


class InstalledElsewhereTests(unittest.TestCase):
    """Store copie d'une autre machine : ses hooks ne sont pas verifiables ici, sans alarme ni `configure` conseille."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({
            "transcripts": {"claude_projects_dir": str(Path(self.tmp.name) / "projects"), "auto_import": False},
            "health": {"codex_sessions_dir": str(Path(self.tmp.name) / "sessions")},
            "rollouts": {"auto_import": False}}), encoding="utf-8")
        self.cfg = load_config(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _meta(self, **meta: object) -> None:
        p = H.install_meta_path(self.home, "claude-code")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"client": "claude-code", "configured_at": "2026-09-16T07:32:06Z", "scope": "local",
                                 **meta}), encoding="utf-8")

    def _windows_copy(self) -> None:
        # * Cas reel : store Windows copie sur Linux (et l'inverse sous Windows).
        if os.name == "nt":
            self._meta(python="/usr/bin/python3", hook_entry="/home/alice/agentwatch/hook_entry.py",
                       config_path="/home/alice/proj/.claude/settings.local.json", home="/home/alice/.agentwatch")
        else:
            self._meta(python="C:\\Python314\\pythonw.exe", hook_entry="C:\\Users\\nicol\\Desktop\\agentwatch\\hook_entry.py",
                       config_path="C:\\Users\\nicol\\Documents\\Simplexe\\.claude\\settings.local.json",
                       home="C:\\Users\\nicol\\.agentwatch")

    def _doctor(self) -> str:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(cli, "_client_version", return_value=(None, None)):
            self.assertEqual(cli.main(["--home", str(self.home), "doctor", "--no-codex-trust"]), 0)
        return out.getvalue() + err.getvalue()

    def test_hooks_of_another_system_give_one_information_line(self) -> None:
        self._windows_copy()
        self.assertEqual([w for w in H.check_collection(self.home, self.cfg) if w["client"] == "claude-code"], [])
        text = self._doctor()
        self.assertIn("hooks installes sur une autre machine (", text)
        self.assertIn(") : non verifiables ici", text)
        self.assertEqual(text.count("non verifiables ici"), 1)
        self.assertNotIn("configure --client claude-code --apply", text)
        self.assertNotIn("panne silencieuse", text)
        self.assertNotIn("n'existe plus", text)

    def test_another_data_folder_is_not_checked_either(self) -> None:
        other = Path(self.tmp.name) / "autre-home"
        self._meta(python=str(Path(self.tmp.name) / "nope" / "python"), hook_entry=str(Path(self.tmp.name) / "x.py"),
                   config_path=str(Path(self.tmp.name) / "settings.json"), home=str(other))
        self.assertEqual(H.check_collection(self.home, self.cfg), [])
        meta = H.read_install_meta(self.home, "claude-code") or {}
        self.assertIn("autre dossier de donnees", H.installed_elsewhere(self.home, meta) or "")

    def test_hooks_installed_here_are_still_checked(self) -> None:
        self._meta(python=str(Path(self.tmp.name) / "nope" / "python"), config_path=str(Path(self.tmp.name) / "settings.json"),
                   home=str(self.home.resolve()))
        self.assertIsNone(H.installed_elsewhere(self.home, H.read_install_meta(self.home, "claude-code") or {}))
        codes = [w["code"] for w in H.check_collection(self.home, self.cfg)]
        self.assertIn("interpreter_missing", codes)
        self.assertIn("panne silencieuse", self._doctor())


if __name__ == "__main__":
    unittest.main()
