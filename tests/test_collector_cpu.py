"""Couts du collecteur : chaque raccourci donne exactement le resultat du calcul d'origine.

# * Les textes ci-dessous sont SYNTHETIQUES : ils reproduisent les cas des donnees reelles (paragraphes ASCII ou
#   accentues, mots repetes d'un message a l'autre) sans en reprendre le contenu.
"""

from __future__ import annotations

import hashlib
import unicodedata
import unittest
from unittest import mock

from agentwatch.collector import rollouts as R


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


if __name__ == "__main__":
    unittest.main()
