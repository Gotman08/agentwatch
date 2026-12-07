"""Releves d'usage en tokens ramenes a une seule convention, quel que soit leur format d'origine.

# * Partage par l'analyse (correlate, rapports) : aucune dependance vers les rapports, pour que tout module puisse
#   l'importer sans cycle.
"""

from __future__ import annotations

from typing import Any


# * Octets par token : conversion ESTIMEE, reservee aux tailles dont aucun releve ne donne le poids (definitions d'outils,
#   texte visible d'une sortie MCP, texte qu'un outil eviterait d'ecrire).
BYTES_PER_TOKEN = 4


def as_int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def as_count(v: Any) -> int:
    """Compteur lu dans une donnee stockee (requetes, tokens, octets) : entier positif ou nul, 0 si absent ou illisible
    (texte, liste, booleen, valeur negative). Jamais d'exception : un marqueur abime ne casse pas l'analyse."""
    n = as_int(v)
    return n if n is not None and n > 0 else 0


def usage_parts(u: Any) -> dict[str, Any] | None:
    """Composantes d'un releve d'usage, quel que soit son format, ramenees a une seule convention :
    uncached_input (entree payee au tarif plein, ecriture en cache comprise), cached_input (lue en cache), cache_write,
    output, reasoning, prompt (= uncached_input + cached_input), complete (entree et sortie connues).

    # * Ancien import Claude et reponse de l'outil Agent : `input_tokens` = entree brute, hors cache ; cles
    #   `cache_read_tokens` / `cache_creation_tokens`. Codex et contrat C1 : `input_tokens` comprend le cache ;
    #   `cached_input_tokens`, `cache_write_input_tokens`. Une entree inferieure a lecture + ecriture ne peut pas les
    #   comprendre : elle est lue comme une entree brute.
    """
    if not isinstance(u, dict):
        return None
    if isinstance(u.get("totals"), dict):
        u = u["totals"]
    old = "cached_input_tokens" not in u and ("cache_read_tokens" in u or "cache_creation_tokens" in u)
    inp, out = as_int(u.get("input_tokens")), as_int(u.get("output_tokens"))
    if old:
        cached, write = as_int(u.get("cache_read_tokens")), as_int(u.get("cache_creation_tokens"))
        uncached = None if inp is None and write is None else (inp or 0) + (write or 0)
    else:
        cached, write = as_int(u.get("cached_input_tokens")), as_int(u.get("cache_write_input_tokens"))
        if inp is None:
            uncached = None
        elif inp < (cached or 0) + (write or 0):
            uncached = inp + (write or 0)
        else:
            uncached = inp - (cached or 0)
    w5, w1 = as_int(u.get("cache_write_5m")), as_int(u.get("cache_write_1h"))
    return {"uncached_input": uncached, "cached_input": cached, "cache_write": write,
            "cache_write_5m": w5, "cache_write_1h": w1, "output": out,
            "reasoning": as_int(u.get("reasoning_output_tokens")),
            "prompt": None if uncached is None else uncached + (cached or 0),
            "complete": uncached is not None and out is not None}
