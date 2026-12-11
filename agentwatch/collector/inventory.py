"""Inventaire du contexte : definitions d'outils presentes dans le contexte du modele, par serveur MCP (contrat C6).

# * Ce que coutent les definitions : chaque requete du modele les relit. On en garde la TAILLE (octets du JSON compact,
#   UTF-8) et le NOMBRE d'outils par serveur, plus une empreinte des noms (un changement se voit) ; jamais le texte.
# * Codex (rollouts) : ligne `response_item` de type `additional_tools`, une liste d'espaces de noms (`functions`,
#   `clock`, `collaboration`, `mcp__<serveur>`), chacun avec ses outils. En mode code, l'outil
#   `exec` decrit dans sa description les outils appelables depuis le script, une section `### \\`nom\\`` par outil
#   (`mcp__<serveur>__<outil>` pour un outil MCP) : ces sections sont rattachees a leur serveur, le reste a `builtin`.
#   Constate le 2026-12-07 (117 lignes dans 98 rollouts sur 251) : 74 Ko de description d'`exec`, dont les 47 outils
#   du serveur codex_app.
# * Une ligne ulterieure MET A JOUR des outils par leur nom : `functions` redeclare avec le seul `exec` (decrit
#   autrement) laisse `wait` et les autres disponibles, comme le montre la compaction suivante, dont l'historique de
#   remplacement garde la liste complete a jour (204 compactions sur 204 dans un fil qui en avait). Les entrees se
#   fusionnent donc par espace de noms et par outil (`codex_entries`), et une compaction remplace l'ensemble.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

_MCP_PREFIX = "mcp__"
_SECTION_RE = re.compile(r"^(#{2,3}) (.*)$", re.M)
_TOOL_HEAD_RE = re.compile(r"^`([^`]+)`")
_NOT_IN_TOOL_NAME = re.compile(r"[^A-Za-z0-9_-]")
BUILTIN = ""            # * proprietaire des definitions qui ne viennent d'aucun serveur MCP


def mcp_server_of(name: Any) -> str | None:
    """`mcp__serveur` ou `mcp__serveur__outil` -> `serveur` ; None pour un outil ou espace de noms integre."""
    if not isinstance(name, str) or not name.startswith(_MCP_PREFIX):
        return None
    return name[len(_MCP_PREFIX):].split("__", 1)[0] or None


def tool_prefix_of(server: str) -> str:
    """Nom affiche d'un serveur MCP (`claude.ai Google Drive`, cle des instructions Claude Code) -> le nom qu'il porte
    dans ses outils (`mcp__claude_ai_Google_Drive__...`) : tout caractere hors [A-Za-z0-9_-] devient `_`. Idempotent :
    un nom deja sous cette forme (Codex, serveurs locaux) ne change pas. Verifie le 2026-12-11 sur de vrais transcripts :
    les 9 serveurs a instructions y retrouvent tous leurs outils."""
    return _NOT_IN_TOOL_NAME.sub("_", server)


def json_bytes(value: Any) -> int:
    """Taille du JSON compact (UTF-8) : le poids d'une definition telle que transmise."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _text_bytes(text: str) -> int:
    return json_bytes(text) - 2          # * chaine JSON sans ses guillemets


class Tally:
    """Definitions par proprietaire (serveur MCP ou BUILTIN) : outils, octets, noms des outils MCP."""

    def __init__(self) -> None:
        self.owners: dict[str, list[Any]] = {}

    def add(self, owner: str | None, nbytes: int, tool: str | None = None) -> None:
        row = self.owners.setdefault(owner or BUILTIN, [0, 0, []])
        row[1] += max(0, int(nbytes))
        if tool:
            row[0] += 1
            if owner:
                row[2].append(tool)

    def as_state(self) -> dict[str, list[Any]]:
        return {k: [v[0], v[1], sorted(v[2])] for k, v in self.owners.items()}


def _exec_sections(desc: str, tally: Tally) -> int:
    """Sections `### \\`outil\\`` et `## mcp__serveur` de la description d'`exec` rattachees a leur serveur MCP ;
    rend les octets ainsi attribues (le reste de la definition va a BUILTIN)."""
    attributed = 0
    heads = list(_SECTION_RE.finditer(desc))
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(desc)
        title = m.group(2).strip()
        tool_m = _TOOL_HEAD_RE.match(title) if m.group(1) == "###" else None
        owner = mcp_server_of(tool_m.group(1)) if tool_m else (mcp_server_of(title) if m.group(1) == "##" else None)
        if owner is None:
            continue
        size = _text_bytes(desc[m.start():end])
        tally.add(owner, size, tool_m.group(1) if tool_m else None)
        attributed += size
    return attributed


def _tool_tally(tool: dict[str, Any], server: str | None) -> dict[str, list[Any]]:
    """Une definition d'outil -> par proprietaire [outils, octets, noms des outils MCP]."""
    tally = Tally()
    tname = str(tool.get("name") or "?")[:200]
    owner = server or mcp_server_of(tname)
    size = json_bytes(tool)
    if owner is None and isinstance(tool.get("description"), str) and "### `" in tool["description"]:
        size -= _exec_sections(tool["description"], tally)       # * mode code : outils decrits dans `exec`
    tally.add(owner, size, tname)
    return tally.as_state()


def codex_entries(namespaces: Any) -> dict[str, dict[str, list[Any]]]:
    """Definitions d'une ligne Codex `additional_tools` (ou `tool_search_output`), une entree par en-tete d'espace de
    noms (cle `<espace>`) et par outil (cle `<espace>/<outil>`) : par proprietaire [outils, octets, noms des outils
    MCP]. Une entree de meme cle venue plus tard remplace la precedente (mise a jour par nom)."""
    out: dict[str, dict[str, list[Any]]] = {}
    for ns in namespaces if isinstance(namespaces, list) else []:
        if not isinstance(ns, dict):
            continue
        name = str(ns.get("name") or "?")[:120]
        server = mcp_server_of(name)
        head = Tally()
        head.add(server, json_bytes({k: v for k, v in ns.items() if k != "tools"}))
        out[name] = head.as_state()
        for t in ns.get("tools") if isinstance(ns.get("tools"), list) else []:
            if isinstance(t, dict):
                out[f"{name}/{str(t.get('name') or '?')[:200]}"] = _tool_tally(t, server)
    return out


def claude_tool_entries(tools: Any) -> dict[str, dict[str, list[Any]]]:
    """Definitions d'un instantane de prompt Claude Code (`prompt_snapshot.tools`, liste de {name, description,
    schema}) : une entree par outil, par proprietaire [outils, octets, noms des outils MCP]."""
    out: dict[str, dict[str, list[Any]]] = {}
    for t in tools if isinstance(tools, list) else []:
        if isinstance(t, dict):
            out[str(t.get("name") or "?")[:200]] = _tool_tally(t, None)
    return out


def summarize(kind: str, source: str, groups: Iterable[dict[str, list[Any]]]) -> dict[str, Any]:
    """Inventaire au format du contrat C6 a partir de groupes {proprietaire: [outils, octets, noms MCP]}."""
    servers: dict[str, list[Any]] = {}
    builtin = [0, 0]
    for group in groups:
        for owner, (tools, nbytes, names) in group.items():
            if owner == BUILTIN:
                builtin[0] += int(tools)
                builtin[1] += int(nbytes)
                continue
            row = servers.setdefault(owner, [0, 0, set()])
            row[0] += int(tools)
            row[1] += int(nbytes)
            row[2].update(names)
    by_server = {s: {"tools": v[0], "bytes": v[1],
                     "tool_names_sha": hashlib.sha256("\n".join(sorted(v[2])).encode("utf-8")).hexdigest()[:16]}
                 for s, v in sorted(servers.items())}
    total = builtin[1] + sum(v["bytes"] for v in by_server.values())
    return {"kind": kind, "source": source, "by_server": by_server, "total_bytes": total,
            "builtin": {"tools": builtin[0], "bytes": builtin[1]}}


def fingerprint(inventory: dict[str, Any]) -> str:
    """Empreinte d'un inventaire : un marqueur n'est emis que si elle change."""
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode("utf-8")).hexdigest()[:16]
