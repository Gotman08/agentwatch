"""Installation des hooks AgentWatch dans les settings de Claude Code.

Format verifie (docs officielles, voir docs/compatibility.md) : settings.json ->
"hooks" -> <Event> -> [ { "matcher": "*", "hooks": [ {type: command, command, args, timeout} ] } ].
# * Forme "exec" (command + args) : aucun shell, chaque argument est passe tel quel,
#   donc espaces et accents dans les chemins sont sans risque.
# * Idempotent : les groupes AgentWatch existants sont remplaces ; le reste est intact.
# * Hooks en arriere-plan (`"async": true`, documente, relu le 2026-12-07) : Claude Code lance le processus au moment
#   de l'evenement, lui passe le meme JSON sur stdin et continue sans l'attendre. L'heure relevee par le hook reste
#   donc celle de l'evenement (a la duree de demarrage de l'interpreteur pres, comme en mode bloquant), et chaque appel
#   d'outil ne paie plus deux hooks (~0,1 a 0,4 s selon la charge). La duree d'un appel vient de toute facon du client
#   (`duration_ms` de PostToolUse / PostToolUseFailure, hors attente de permission).
# ! Restent bloquants les evenements qui terminent une execution (BLOCKING_EVENTS) : en mode non interactif (`-p`),
#   Claude Code tue a la fermeture les hooks d'arriere-plan encore actifs (documente). Le delai `timeout` n'est pas
#   applique aux hooks d'arriere-plan : hook_entry.py arme son propre chien de garde.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from agentwatch.installer import common as C

EVENTS: tuple[str, ...] = (
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "SessionStart", "SessionEnd",
    "UserPromptSubmit", "Stop", "PreCompact", "PostCompact", "SubagentStart", "SubagentStop",
    # * Attentes : debut exact d'une demande de permission (PermissionRequest, sans tool_use_id), notifications
    #   (permission en attente depuis ~6 s, inactivite de 60 s, formulaire MCP), refus du classifieur du mode auto
    #   (PermissionDenied : ferme l'appel, que PostToolUseFailure ne signale pas).
    "Notification", "PermissionRequest", "PermissionDenied",
)
BLOCKING_EVENTS: tuple[str, ...] = ("Stop", "SessionEnd")
# * Ajoutes en v1 : une installation anterieure qui ne les a pas reste complete pour la collecte des appels, mais
#   depassee (status()["outdated"]).
ADDED_EVENTS: tuple[str, ...] = ("Notification", "PermissionRequest", "PermissionDenied")
# * Evenements recents : une version plus ancienne, connue, ne les recoit pas (cle inconnue dans settings.json).
MIN_VERSIONS: dict[str, tuple[int, int, int]] = {"PermissionDenied": (2, 1, 88)}
HOOK_TIMEOUT_SECONDS = 10
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def settings_path(scope: str, project_dir: Path | None = None) -> Path:
    if scope == "user":
        return Path.home() / ".claude" / "settings.json"
    base = project_dir or Path.cwd()
    if scope == "project":
        return base / ".claude" / "settings.json"
    if scope == "local":
        return base / ".claude" / "settings.local.json"
    raise ValueError(f"scope inconnu : {scope!r} (user|project|local)")


def hook_spec(python: str, entry: Path, home: Path, run_async: bool = False) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "type": "command",
        "command": python,
        "args": ["-I", str(entry), "ingest", "--client", "claude-code", "--home", str(home)],
        "timeout": HOOK_TIMEOUT_SECONDS,
    }
    if run_async:
        spec["async"] = True
    return spec


def events_for(client_version: str | None = None) -> tuple[str, ...]:
    """Evenements a installer : tous, sauf ceux qu'une version connue et plus ancienne ne connait pas."""
    m = _VERSION_RE.search(client_version or "")
    if not m:
        return EVENTS
    version = tuple(int(x) for x in m.groups())
    return tuple(e for e in EVENTS if version >= MIN_VERSIONS.get(e, (0, 0, 0)))


def _strip_ours(obj: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Retire les groupes AgentWatch. Retourne (objet, nombre de groupes retires)."""
    removed = 0
    hooks = obj.get("hooks")
    if not isinstance(hooks, dict):
        return obj, 0
    for event in list(hooks):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept = []
        for g in groups:
            inner = g.get("hooks") if isinstance(g, dict) else None
            if isinstance(inner, list) and inner and all(C.is_our_hook(h) for h in inner):
                removed += 1
                continue
            if isinstance(inner, list) and any(C.is_our_hook(h) for h in inner):
                # ? Groupe mixte (edite a la main) : on ne retire que nos entrees.
                g = dict(g, hooks=[h for h in inner if not C.is_our_hook(h)])
                removed += 1
            kept.append(g)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    return obj, removed


def plan_install(current: dict[str, Any], python: str, entry: Path, home: Path, async_hooks: bool = True,
                 client_version: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Retourne (objet propose, resume). `async_hooks` : hooks en arriere-plan sauf BLOCKING_EVENTS."""
    import copy
    obj = copy.deepcopy(current)
    obj, replaced = _strip_ours(obj)
    hooks = obj.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("la cle 'hooks' existante n'est pas un objet : intervention manuelle requise")
    foreign = 0
    events = events_for(client_version)
    for event in events:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{event} n'est pas une liste : intervention manuelle requise")
        foreign += len(groups)
        run_async = async_hooks and event not in BLOCKING_EVENTS
        groups.append({"matcher": "*", "hooks": [hook_spec(python, entry, home, run_async)]})
    async_events = [e for e in events if async_hooks and e not in BLOCKING_EVENTS]
    return obj, {"events": list(events), "replaced_groups": replaced, "foreign_groups_preserved": foreign,
                 "async_events": async_events, "blocking_events": [e for e in events if e not in async_events]}


def plan_uninstall(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    import copy
    obj, removed = _strip_ours(copy.deepcopy(current))
    return obj, {"removed_groups": removed}


def status(current: dict[str, Any], client_version: str | None = None) -> dict[str, Any]:
    raw_hooks = current.get("hooks")
    hooks: dict[str, Any] = raw_hooks if isinstance(raw_hooks, dict) else {}
    ours: dict[str, int] = {}
    foreign: dict[str, int] = {}
    async_events: set[str] = set()
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for g in groups:
            inner = g.get("hooks") if isinstance(g, dict) else None
            if isinstance(inner, list) and any(C.is_our_hook(h) for h in inner):
                ours[event] = ours.get(event, 0) + 1
                if any(C.is_our_hook(h) and h.get("async") is True for h in inner):
                    async_events.add(event)
            else:
                foreign[event] = foreign.get(event, 0) + 1
    missing = [e for e in events_for(client_version) if e not in ours]
    core_missing = [e for e in missing if e not in ADDED_EVENTS]
    return {"installed_events": sorted(ours), "missing_events": missing, "foreign_groups": foreign,
            "complete": not missing, "disable_all_hooks": bool(current.get("disableAllHooks")),
            "async_events": sorted(async_events), "missing_core_events": core_missing,
            "outdated": bool(ours) and bool(missing) and not core_missing}
