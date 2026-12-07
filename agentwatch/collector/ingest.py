"""Chemin chaud : recevoir un evenement de hook, l'extraire, le proteger, l'ecrire, sortir.

# ! Regles absolues :
#   - jamais d'ecriture sur stdout (un JSON sur stdout serait interprete par le client) ;
#   - toujours sortir avec le code 0 (un code 2 bloquerait l'appel chez les deux clients) ;
#   - aucune analyse, recherche web ou appel reseau ici ;
#   - imports minimaux (pas de pathlib/typing/hashlib au chargement).
"""

from __future__ import annotations

import os
import sys
import time

from agentwatch import CLIENT_CLAUDE_CODE, SUPPORTED_CLIENTS
from agentwatch.config import home_str, load_config
from agentwatch.core import schema as S

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any


def parse_args(argv: list[str]) -> dict[str, Any]:
    """Analyse minimale des arguments (pas d'argparse : cout de demarrage)."""
    opts: dict[str, Any] = {"client": None, "home": None, "source": S.SOURCE_HOOK}
    it = iter(argv)
    for arg in it:
        if arg == "--client":
            opts["client"] = next(it, None)
        elif arg == "--home":
            opts["home"] = next(it, None)
        elif arg == "--source":
            opts["source"] = next(it, None) or S.SOURCE_HOOK
    return opts


_TAIL_BYTES = 65536   # * fin du flux gardee au-dela de la limite : identifiants places apres une grosse valeur


def read_stdin_bounded(limit: int) -> tuple[bytes, bool]:
    """Lit stdin en binaire jusqu'a `limit` octets. Retourne (donnees, tronque?)."""
    head, truncated, _tail, _total = read_stdin_capped(limit)
    return head, truncated


def read_stdin_capped(limit: int, tail_limit: int = _TAIL_BYTES) -> tuple[bytes, bool, bytes, int]:
    """Lit stdin jusqu'a `limit` octets, draine le reste en gardant ses `tail_limit` derniers octets.

    Retourne (debut, tronque?, fin au-dela de la limite, taille totale du flux).
    """
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        return b"", False, b"", 0
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = stream.read(min(65536, limit - total + 1))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    data = b"".join(chunks)
    if total <= limit:
        return data, False, b"", total
    # * On draine le reste pour ne pas bloquer le client sur un tube plein, en gardant la fin du flux.
    tail = bytearray(data[limit:])
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        tail += chunk
        if len(tail) > 2 * tail_limit:
            del tail[:-tail_limit]
    return data[:limit], True, bytes(tail[-tail_limit:]), total


def sanitize_event(ev: dict[str, Any], key: bytes, cfg: dict[str, Any]) -> dict[str, Any]:
    """Applique la confidentialite : masquage, bornage, dossier utilisateur."""
    from agentwatch.collector import privacy as P
    from agentwatch.core.normalize import make_error_signature

    home = os.path.expanduser("~") if cfg.get("mask_home_dir", True) else None
    max_cmd = int(cfg.get("max_command_chars", 2000))
    max_err = int(cfg.get("max_error_chars", 400))
    for field in ("cwd", "project_dir"):
        if isinstance(ev.get(field), str):
            ev[field] = P.mask_home(P.mask_secrets(ev[field], key), home)
    meta = ev.get("session_meta")
    paths: dict[str, Any] = {}
    agent_paths: dict[str, str] = {}
    if isinstance(meta, dict):
        # * Chemins de transcript : masques comme les autres chemins, bornes comme une commande (un nom de dossier
        #   de projet depasse souvent les 200 caracteres des autres valeurs de session_meta). Aussi le transcript de
        #   chaque sous-agent du total de session (`agents[*].transcript`, contrat C3) : 265 sur 847 depassent 200.
        for k in _META_PATH_KEYS:
            if isinstance(meta.get(k), str):
                paths[k] = P.mask_home(P.sanitize_text(meta.pop(k), key, max_cmd)[0], home)
        agents = meta.get("agents")
        for aid, entry in (agents.items() if isinstance(agents, dict) else ()):
            if isinstance(entry, dict) and isinstance(entry.get("transcript"), str):
                agent_paths[str(aid)] = P.mask_home(P.sanitize_text(entry.pop("transcript"), key, max_cmd)[0], home)
    if isinstance(ev.get("target"), str):
        masked, trunc = P.sanitize_text(ev["target"], key, max_cmd)
        ev["target"] = P.mask_home(masked, home) if ev.get("target_kind") == "path" else masked
        if trunc:
            ev["warnings"].append("target truncated")
    ev["params"] = P.scrub_tree(ev.get("params") or {}, key, max_cmd, home)
    if isinstance(ev["params"].get("shell_paths"), list):
        ev["params"]["shell_paths"] = [P.mask_home(p, home) for p in ev["params"]["shell_paths"]]
    if isinstance(ev["params"].get("patch_paths"), list):
        ev["params"]["patch_paths"] = [P.mask_home(p, home) for p in ev["params"]["patch_paths"]]
    if ev.get("error_summary") is not None:
        masked, _ = P.sanitize_text(ev["error_summary"], key, max_err)
        ev["error_summary"] = P.mask_home(masked, home)
        ev["error_signature"] = make_error_signature(masked)
    if isinstance(ev.get("result_paths"), list):
        ev["result_paths"] = [P.mask_home(P.mask_secrets(p, key), home) for p in ev["result_paths"]]
    ev["evidence"] = P.scrub_tree(ev.get("evidence") or {}, key, 512, home)
    ev["session_meta"] = P.scrub_tree(ev.get("session_meta"), key, 200) if ev.get("session_meta") else ev.get("session_meta")
    if paths:
        ev["session_meta"].update(paths)
    for aid, path in agent_paths.items():
        ev["session_meta"]["agents"][aid]["transcript"] = path
    return ev


_META_PATH_KEYS = ("transcript_path", "agent_transcript_path")
_TOOL_PHASES = {"PreToolUse": S.PHASE_START, "PostToolUse": S.PHASE_END, "PostToolUseFailure": S.PHASE_FAILURE}


def minimal_event(payload: dict[str, Any], client: str) -> dict[str, Any]:
    """Evenement reduit aux identifiants, sans aucun contenu : l'appel reste comptable a l'analyse."""
    ev = S.empty_event()
    ev["client"] = client
    name = payload.get("hook_event_name") if isinstance(payload.get("hook_event_name"), str) else None
    ev["hook_event_name"] = name
    ev["phase"] = _TOOL_PHASES.get(name or "", S.PHASE_UNKNOWN)
    for src, dst in (("session_id", "session_id"), ("tool_use_id", "call_id"), ("tool_name", "tool_name"),
                     ("agent_id", "agent_id"), ("agent_type", "agent_type"), ("turn_id", "turn_id"),
                     ("prompt_id", "turn_id"), ("cwd", "cwd")):
        v = payload.get(src)
        if isinstance(v, str) and v and ev[dst] is None:
            ev[dst] = v
    ev["project_dir"] = ev["cwd"]
    if ev["tool_name"]:
        from agentwatch.core.normalize import categorize_tool
        ev["tool_category"], ev["mcp_server"], ev["mcp_tool"] = categorize_tool(client, ev["tool_name"])
    ev["status"] = S.STATUS_UNKNOWN if ev["phase"] in (S.PHASE_END, S.PHASE_FAILURE) else None
    ev["target_kind"] = "unknown"
    return ev


def oversized_event(salvaged: dict[str, Any], client: str) -> dict[str, Any]:
    """Evenement reduit d'un payload coupe par max_stdin_bytes : identifiants, duree client, tailles."""
    payload = salvaged["payload"]
    ev = minimal_event(payload, client)
    dur = payload.get("duration_ms")
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        ev["duration_ms"], ev["duration_source"] = int(dur), "client"
    if ev["phase"] == S.PHASE_FAILURE:
        ev["status"] = S.STATUS_INTERRUPTED if payload.get("is_interrupt") is True else S.STATUS_ERROR
    elif ev["phase"] == S.PHASE_END and client == CLIENT_CLAUDE_CODE:
        ev["status"] = S.STATUS_SUCCESS
        ev["evidence"]["status_basis"] = "PostToolUse implies success (documented); response not read (payload over max_stdin_bytes)"
    if salvaged["cut_key"] == "tool_response" and salvaged["cut_key_bytes"] is not None:
        ev["output_size_bytes"] = salvaged["cut_key_bytes"]
        ev["output_size_source"] = "stdin_span_of_tool_response (payload over max_stdin_bytes)"
    ev["evidence"].update({"stdin_limit": salvaged["stdin_limit"], "stdin_cut_key": salvaged["cut_key"],
                           "stdin_cut_key_bytes": salvaged["cut_key_bytes"],
                           "payload_keys": sorted(str(k) for k in list(payload)[:40])})
    ev["warnings"].append("payload over max_stdin_bytes: reduced event (identifiers and sizes) from its readable start and end")
    return ev


def ingest_payload(payload: Any, client: str, home: str | os.PathLike[str], cfg: dict[str, Any] | None = None,
                   source: str = S.SOURCE_HOOK, started_ns: int | None = None,
                   stdin_bytes: int | None = None, stdin_truncated: bool = False,
                   salvaged: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
    """Transforme et persiste un payload deja decode. Retourne (chemin ecrit, incident).

    `salvaged` (resultat de salvage.salvage) : payload coupe par max_stdin_bytes ; un evenement reduit est ecrit.
    """
    from agentwatch.adapters import AdapterContext, get_adapter
    from agentwatch.collector import privacy as P
    from agentwatch.collector.store import EventStore, StoreError, reduce_event

    home_s = os.fspath(home)
    cfg = cfg or load_config(home_s)
    store = EventStore(home_s, cfg)
    if not isinstance(payload, dict):
        store.write_diagnostic("malformed", {"client": client, "reason": "payload is not a JSON object",
                                             "stdin_bytes": stdin_bytes})
        return None, "malformed"
    try:
        key = P.ensure_key(home_s)
    except OSError as exc:
        store.write_diagnostic("key_error", {"client": client, "error": type(exc).__name__})
        return None, "key_error"
    ctx = AdapterContext(cfg, lambda s: P.fingerprint(key, s), os.environ.get("CLAUDE_PROJECT_DIR") or None)
    try:
        ev = oversized_event(salvaged, client) if salvaged else get_adapter(client).parse_hook_payload(payload, ctx)
    except Exception as exc:  # noqa: BLE001 - ! un payload inattendu ne doit pas perdre l'evenement
        # * Repli minimal : on conserve les identifiants (sans aucun contenu) pour que l'appel
        #   reste comptable a l'analyse, avec l'erreur en avertissement. Vecu en direct : une
        #   edition en deux temps du code du hook a provoque un NameError pendant 2 appels.
        ev = minimal_event(payload, client)
        ev["warnings"].append(f"adapter error: {type(exc).__name__}: {str(exc)[:120]}")
    ev["source"] = source
    if source == S.SOURCE_REPLAY:
        # * Rejeu : identifiant derive du contenu -> un import repete du meme payload est
        #   reconnu comme doublon a l'analyse (les hooks reels gardent un identifiant aleatoire).
        from agentwatch.core.normalize import canonical_json
        ev["event_id"] = P.sha256_hex(f"{client}|{canonical_json(payload)}".encode("utf-8"))[:32]
    if started_ns is not None:
        ev["received_time_ns"] = started_ns
        ev["received_time"] = S.now_iso(started_ns / 1e9)
    ev["evidence"]["stdin_bytes"] = stdin_bytes
    if stdin_truncated:
        ev["warnings"].append("stdin truncated by max_stdin_bytes")
        ev["output_truncated"] = True
        if salvaged:
            store.write_diagnostic("oversized", {"client": client, "stdin_bytes": stdin_bytes, "limit": salvaged["stdin_limit"],
                                                 "cut_key": salvaged["cut_key"], "hook_event_name": ev.get("hook_event_name"),
                                                 "session_id": ev.get("session_id")})
    for w in cfg.get("_config_warnings", []):
        ev["warnings"].append(w)
    ev = sanitize_event(ev, key, cfg)
    if started_ns is not None:
        ev["evidence"]["hook_ms"] = round((time.time_ns() - started_ns) / 1e6, 1)
    try:
        return store.write_event(ev), None
    except StoreError as exc:
        # ? Quota ou taille : on tente une version reduite avant d'abandonner.
        if "quota" in str(exc):
            store.write_diagnostic("drop", {"client": client, "reason": str(exc)[:200],
                                            "session_id": ev.get("session_id"), "phase": ev.get("phase")})
            return None, "drop"
        # * Trop gros : la reduction des imports (parametres, chemins, erreur, puis preuves et metadonnees).
        if reduce_event(ev, int(cfg.get("max_event_bytes", 0) or 0) or sys.maxsize) is None:
            store.write_diagnostic("drop", {"client": client, "reason": str(exc)[:200],
                                            "session_id": ev.get("session_id"), "phase": ev.get("phase")})
            return None, "drop"
        try:
            return store.write_event(ev), None
        except StoreError as exc2:
            store.write_diagnostic("drop", {"client": client, "reason": str(exc2)[:200],
                                            "session_id": ev.get("session_id"), "phase": ev.get("phase")})
            return None, "drop"
    except OSError as exc:
        store.write_diagnostic("write_error", {"client": client, "error": type(exc).__name__,
                                               "session_id": ev.get("session_id")})
        return None, "write_error"


def run_hook(argv: list[str], started_ns: int | None = None) -> int:
    """Corps du hook. Retourne toujours 0."""
    started_ns = started_ns or time.time_ns()
    opts = parse_args(argv)
    client = opts["client"]
    home = home_str(opts["home"])
    try:
        cfg = load_config(home)
    except Exception:  # noqa: BLE001
        cfg = {}
    if client not in SUPPORTED_CLIENTS:
        _diag(home, cfg, "bad_client", {"client": client})
        return 0
    limit = int(cfg.get("max_stdin_bytes", 8 * 1024 * 1024))
    try:
        raw, truncated, tail, total = read_stdin_capped(limit)
    except OSError:
        raw, truncated, tail, total = b"", False, b"", 0
    if not raw.strip():
        _diag(home, cfg, "empty_stdin", {"client": client})
        return 0
    salvaged = None
    try:
        import json
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError) as exc:
        # ! RecursionError n'herite pas de ValueError : un JSON imbrique au-dela de la limite de
        #   l'interpreteur (3000 niveaux sous Python 3.12) serait sinon perdu sans incident compte.
        salvaged = _salvage(raw, tail, total, limit) if truncated else None
        if salvaged is None:
            _diag(home, cfg, "malformed", {"client": client, "stdin_bytes": total,
                                           "truncated": truncated, "error": type(exc).__name__})
            return 0
        payload = salvaged["payload"]
    try:
        ingest_payload(payload, client, home, cfg, opts["source"], started_ns, total, truncated, salvaged)
    except Exception as exc:  # noqa: BLE001 - dernier filet
        _diag(home, cfg, "ingest_error", {"client": client, "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
    return 0


def _salvage(head: bytes, tail: bytes, total: int, limit: int) -> dict[str, Any] | None:
    """Payload coupe : membres lisibles au debut et a la fin, ou None s'ils n'identifient pas l'evenement."""
    try:
        from agentwatch.collector.salvage import salvage
        res = salvage(head, tail, total, limit)
    except Exception:  # noqa: BLE001 - ! le repli ne doit jamais faire echouer le hook
        return None
    payload = res["payload"]
    return res if isinstance(payload.get("hook_event_name"), str) and isinstance(payload.get("session_id"), str) else None


def _diag(home: str, cfg: dict[str, Any], kind: str, detail: dict[str, Any]) -> None:
    try:
        from agentwatch.collector.store import EventStore
        EventStore(home, cfg).write_diagnostic(kind, detail)
    except Exception:  # noqa: BLE001
        pass
