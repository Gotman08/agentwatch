"""Payload de hook coupe par `max_stdin_bytes` : ce qui reste lisible au debut et a la fin du flux.

# * Le hook ne lit que les `max_stdin_bytes` premiers octets (defaut 8 Mo) et draine le reste en gardant la fin.
#   Le JSON coupe n'est plus decodable, mais ses membres de premier niveau complets le sont : au debut (session,
#   evenement, outil, entree) et a la fin (`tool_use_id`, `duration_ms`, qui suivent `tool_response` chez Claude Code).
#   Seuls des identifiants et des tailles en sont tires (voir ingest.ingest_payload, `salvage`).
# * Charge seulement sur ce chemin rare : le chemin chaud du hook n'importe pas ce module.
"""

from __future__ import annotations

import json
import re

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

_WS = re.compile(r"[ \t\n\r]*")
_MEMBER_START = re.compile(rb',[ \t\n\r]*"')
_MAX_SUFFIX_FAILURES = 50      # * candidats de fin rejetes d'affilee avant d'abandonner (borne le cout)
_MAX_SUFFIX_CANDIDATES = 2000


def head_members(text: str) -> tuple[dict[str, Any], str | None, int | None]:
    """Membres complets du debut d'un objet JSON coupe : (membres, cle coupee, position du debut de sa valeur)."""
    decoder = json.JSONDecoder()
    members: dict[str, Any] = {}
    i = _WS.match(text, 0).end()
    if text[i:i + 1] != "{":
        return members, None, None
    i += 1
    while True:
        i = _WS.match(text, i).end()
        if text[i:i + 1] != '"':
            return members, None, None
        try:
            key, i = json.decoder.scanstring(text, i + 1)
        except ValueError:
            return members, None, None
        i = _WS.match(text, i).end()
        if text[i:i + 1] != ":":
            return members, key, None
        start = _WS.match(text, i + 1).end()
        try:
            value, i = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            return members, key, start
        if i >= len(text):
            return members, key, start      # ! nombre coupe a la limite (`12` pour `123`) : valeur non fiable
        members[key] = value
        i = _WS.match(text, i).end()
        if text[i:i + 1] != ",":
            return members, None, None
        i += 1


def tail_members(tail: bytes) -> tuple[dict[str, Any], int | None]:
    """Membres de premier niveau qui terminent le flux (`, "cle": valeur ... }`) : (membres, octet de debut dans tail).

    # * Un candidat `, "cle":` pris a l'interieur d'une valeur imbriquee laisse des accolades fermantes en trop : son
    #   decodage echoue toujours. Le premier candidat decodable en partant de la fin, puis les suivants vers le debut,
    #   sont donc de premier niveau ; le plus ancien donne le plus long suffixe.
    """
    found: dict[str, Any] = {}
    found_at: int | None = None
    failures = 0
    positions = [m.start() for m in _MEMBER_START.finditer(tail)][-_MAX_SUFFIX_CANDIDATES:]
    for pos in reversed(positions):
        try:
            obj = json.loads(b"{" + tail[pos + 1:])
        except (ValueError, RecursionError):
            failures += 1
            if failures > _MAX_SUFFIX_FAILURES:
                break
            continue
        if isinstance(obj, dict):
            found, found_at, failures = obj, pos, 0
    return found, found_at


def salvage(head: bytes, tail: bytes, total: int, limit: int) -> dict[str, Any]:
    """{"payload": membres lisibles, "cut_key", "cut_key_bytes", "stdin_bytes", "stdin_limit"} d'un payload coupe.

    `cut_key_bytes` : taille approchee (JSON serialise) de la valeur coupee, entre son debut et le premier membre
    lisible de la fin (ou la fin du flux).
    """
    text = head.decode("utf-8", errors="replace")
    first, cut_key, value_start = head_members(text)
    last, last_at = tail_members(tail)
    cut_bytes = None
    if cut_key is not None and value_start is not None:
        start_bytes = len(text[:value_start].encode("utf-8", errors="replace"))
        end_bytes = total - len(tail) + last_at if last_at is not None else total - 1
        cut_bytes = max(0, end_bytes - start_bytes)
    payload = dict(first)
    for k, v in last.items():
        payload.setdefault(k, v)
    return {"payload": payload, "cut_key": cut_key, "cut_key_bytes": cut_bytes, "stdin_bytes": total, "stdin_limit": limit}
