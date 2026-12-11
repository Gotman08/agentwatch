"""API JSON de la console : liste et detail des sessions, appels, Gantt, signalements et brouillons de propositions.

# * Lectures SQL indexees sur les resultats publies par l'analyse de fond (worker.py) : aucune requete ne relit les
#   observations ni ne decompresse le rapport complet d'une session.
# * Horodatages en nanosecondes dans l'API (colonnes *_ns) ; les appels gardent at_ms/end_ms de la table.
# * Pagination par curseur (cle de tri + identifiant) : stable quand des sessions ou des appels arrivent.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from .aggregates import UNIT, Aggregates, parse_scope, period_start_ms, scope_key
from .analysis import SESSION_FIELDS, filters, session_row
from .storage import ConsoleDB, identity, unpack
from .worker import optional

NS = 1_000_000
MAX_IDS = 200
DRAFT = ("agentwatch.reports.proposals", "draft")
# * Champs d'un appel pour le tableau de l'interface (fields=lite) : quelques centaines d'octets au lieu de l'export
#   complet (parametres, preuves), relu a la demande par /api/sessions/<id>/calls/<appel>.
CALL_LITE = ("id", "key", "seq", "agent_id", "agent_type", "tool_name", "category", "mcp_server", "mcp_tool", "label",
             "target", "status", "exit_code", "duration_ms", "duration_source", "duration_reliable",
             "timeline_reliable", "start_ns", "end_ns", "output_size_bytes", "output_truncated", "tokens", "model",
             "model_observed")
LITE_TEXT = 300
FACETS = (("agents", "agent_id"), ("tools", "tool"), ("mcp", "mcp"), ("models", "model"), ("statuses", "status"))
CONFIDENCE_ORDER = "CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 3 END"


class Unavailable(Exception):
    """Fonction d'analyse absente de cette version : la demande ne peut pas aboutir (HTTP 503)."""


def _int(query: dict[str, str], key: str, default: int | None = None, low: int | None = None,
         high: int | None = None) -> int | None:
    raw = query.get(key)
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"Parametre {key} : entier attendu.") from None
    if low is not None:
        value = max(low, value)
    return min(high, value) if high is not None else value


def _flag(query: dict[str, str], key: str) -> bool | None:
    raw = (query.get(key) or "").strip().lower()
    if not raw:
        return None
    if raw in ("1", "true", "oui", "yes"):
        return True
    if raw in ("0", "false", "non", "no"):
        return False
    raise ValueError(f"Parametre {key} : 1 ou 0 attendu.")


def _like(text: str) -> str:
    return "%" + text[:200].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _cursor(raw: str | None) -> tuple[int, str] | None:
    if not raw:
        return None
    head, sep, tail = raw.partition(":")
    if not sep:
        raise ValueError("Curseur invalide.")
    try:
        return int(head), tail
    except ValueError:
        raise ValueError("Curseur invalide.") from None


# ---------------------------------------------------------------------- sessions
def session_item(row: Any, live_window_ns: int, now_ns: int) -> dict[str, Any]:
    data = session_row(row)
    data["live"] = bool(data["last_ns"]) and now_ns - data["last_ns"] <= live_window_ns
    measured = data["uncached_input"] is not None or data["output_tokens"] is not None
    data["tokens"] = (data["uncached_input"] or 0) + (data["output_tokens"] or 0) if measured else None
    return data


def sessions_page(db: ConsoleDB, query: dict[str, str], live_window_s: float = 600) -> dict[str, Any]:
    """Sessions, la plus recente d'abord. Filtres : project, client, text, period, live ; curseur `cursor`."""
    now = time.time_ns()
    window = int(live_window_s * 1e9)
    clauses, args = [], []
    for field in ("project", "client"):
        if query.get(field):
            clauses.append(f"{field}=?")
            args.append(query[field])
    since = period_start_ms(query.get("period") or "all")
    if since is not None:
        clauses.append("last_ns>=?")
        args.append(since * NS)
    live = _flag(query, "live")
    if live is not None:
        clauses.append("last_ns>=?" if live else "(last_ns IS NULL OR last_ns<?)")
        args.append(now - window)
    ids = [i for i in (query.get("ids") or "").split(",") if i][:MAX_IDS]
    if ids:
        # * Mise a jour en direct de l'interface : seulement les sessions annoncees par le flux, filtres compris.
        clauses.append(f"id IN ({','.join('?' * len(ids))})")
        args += ids
    if query.get("text"):
        pattern = _like(query["text"])
        clauses.append("(id=? OR " + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in
                                                ("label", "project_name", "project_path", "native_id", "models", "client"))
                       + ")")
        args += [query["text"], *[pattern] * 6]
    where = " AND ".join(clauses) or "1=1"
    limit = _int(query, "limit", 50, 1, 200)
    cursor = _cursor(query.get("cursor"))
    page_where, page_args = where, list(args)
    if cursor:
        page_where += " AND (COALESCE(last_ns,0)<? OR (COALESCE(last_ns,0)=? AND id<?))"
        page_args += [cursor[0], cursor[0], cursor[1]]
    with db.connect() as conn:
        rows = conn.execute(f"SELECT {SESSION_FIELDS} FROM sessions WHERE {page_where} "
                            "ORDER BY COALESCE(last_ns,0) DESC,id DESC LIMIT ?", [*page_args, limit + 1]).fetchall()
        total = conn.execute(f"SELECT COUNT(*) FROM sessions WHERE {where}", args).fetchone()[0]
    more = len(rows) > limit
    items = [session_item(r, window, now) for r in rows[:limit]]
    return {"items": items, "total": total, "unit": UNIT,
            "cursor": f"{items[-1]['last_ns'] or 0}:{items[-1]['id']}" if more else None}


def _session(conn: Any, sid: str) -> Any:
    row = conn.execute(f"SELECT {SESSION_FIELDS} FROM sessions WHERE id=?", (sid,)).fetchone()
    if not row:
        raise KeyError("Session inconnue.")
    return row


def _tree(agents: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Arbre d'agents reconstruit depuis la table agents (quand agent_tree, contrat A1, est absent)."""
    if not agents:
        return None
    nodes = {a["agent_id"]: {"id": a["agent_id"], "label": a["label"], "agent_type": a["agent_type"],
                             "model": a["model"], "calls": a["calls"], "first_ns": (a["first_ms"] or 0) * NS or None,
                             "last_ns": (a["last_ms"] or 0) * NS or None, "children": []} for a in agents}
    roots = []
    for a in agents:
        parent = nodes.get(a["parent_id"]) if a["parent_id"] != a["agent_id"] else None
        (parent["children"] if parent else roots).append(nodes[a["agent_id"]])
    if len(roots) == 1:
        return {**roots[0], "source": "console"}
    return {"id": "session", "label": "Session", "children": roots, "source": "console"}


def session_detail(db: ConsoleDB, sid: str, live_window_s: float = 600) -> dict[str, Any]:
    """Page d'une session : resume, tokens, timing, arbre d'agents et signalements avec leur gain estime."""
    with db.connect() as conn:
        row = _session(conn, sid)
        # * Sections absentes (session jamais analysee, ou publiee avant cette table : la nouvelle signature
        #   d'analyse la remet alors en file) : la page affiche l'analyse en attente, sans relire le rapport.
        sections = {r[0]: unpack(r[1]) for r in conn.execute("SELECT name,data FROM session_sections WHERE session=?",
                                                              (sid,))}
        agents = [dict(r) for r in conn.execute("SELECT agent_id,parent_id,label,agent_type,model,calls,first_ms,last_ms "
                                                "FROM agents WHERE session=? ORDER BY first_ms,agent_id", (sid,))]
        findings = [{**json.loads(r["data"] or "{}"), "id": r["id"], "rule_id": r["rule_id"],
                     "savings_low": r["savings_low"], "savings_high": r["savings_high"]}
                    for r in conn.execute("SELECT id,rule_id,savings_low,savings_high,data FROM findings WHERE session=? "
                                          f"ORDER BY savings_high IS NULL,savings_high DESC,{CONFIDENCE_ORDER},id",
                                          (sid,))]
    scope = sections.get("scope") or {}
    tree = sections.get("agent_tree")
    return {"session": session_item(row, int(live_window_s * 1e9), time.time_ns()), "unit": UNIT,
            "tokens": sections.get("tokens"), "timing": sections.get("timing"),
            "agent_tree": tree if tree is not None else _tree(agents), "agents": agents, "findings": findings,
            "sections": scope.get("sections") or session_row(row)["sections"], "scope": scope.get("scope"),
            "coverage": scope.get("coverage"),
            "savings_note": "Gains estimes (fourchette basse-haute, tokens non caches + sortie) ; un signalement "
                            "marque faux positif n'entre pas dans le potentiel de la session."}


def session_brief(db: ConsoleDB, sid: str) -> dict[str, Any]:
    """Resume d'une session pour un contexte de chat : chiffres et classements, sans listes longues."""
    d = session_detail(db, sid)
    tokens, timing = d["tokens"] or {}, d["timing"] or {}
    cache = tokens.get("cache") or {}
    return {"session": {k: d["session"].get(k) for k in (
                "id", "label", "client", "project_name", "start_ms", "end_ms", "models", "calls", "agents", "errors",
                "requests", "uncached_input", "cached_input", "output_tokens", "cost_usd", "savings_low",
                "savings_high", "live", "pending")},
            "unit": d["unit"],
            "tokens": {"totals": tokens.get("totals"), "by_model": tokens.get("by_model"),
                       "by_family": (tokens.get("by_family") or [])[:15],
                       "by_mcp_server": (tokens.get("by_mcp_server") or [])[:10],
                       "top_outputs": (tokens.get("top_outputs") or [])[:10],
                       "cache": {k: cache.get(k) for k in ("hit_ratio", "rebuilds_total", "rebuild_write_tokens")},
                       "provenance": tokens.get("provenance")} if tokens else None,
            "timing": {k: timing.get(k) for k in ("span_ms", "budget", "max_concurrency", "longest_calls", "idle_gaps")}
            if timing else None,
            "agent_tree": d["agent_tree"],
            "findings": [{k: f.get(k) for k in ("finding_id", "rule_id", "kind", "title", "confidence", "explanation",
                                                "savings")} for f in d["findings"][:30]],
            "sections": d["sections"], "savings_note": d["savings_note"]}


def finding_detail(db: ConsoleDB, sid: str, fid: str) -> dict[str, Any]:
    """Signalement complet (scenarios de remplacement inclus), lu a la demande."""
    with db.connect() as conn:
        _session(conn, sid)
        row = conn.execute("SELECT data FROM finding_details WHERE session=? AND id=?", (sid, fid)).fetchone()
        if row:
            return unpack(row[0])
        row = conn.execute("SELECT data FROM findings WHERE session=? AND id=?", (sid, fid)).fetchone()
    if not row:
        raise KeyError("Signalement inconnu dans cette session.")
    return json.loads(row[0] or "{}")


# ---------------------------------------------------------------------- appels et Gantt
def lite_call(data: dict[str, Any], at_ms: int, cid: str) -> dict[str, Any]:
    """Appel reduit aux champs du tableau ; textes longs coupes, `at_ms` garde pour construire un curseur."""
    out = {k: data.get(k) for k in CALL_LITE}
    for key in ("label", "target"):
        if isinstance(out[key], str) and len(out[key]) > LITE_TEXT:
            out[key] = out[key][:LITE_TEXT] + "..."
    error = data.get("error_summary")
    out["error_summary"] = error[:LITE_TEXT] if isinstance(error, str) else None
    out.update(id=cid, at_ms=at_ms)
    return out


def call_facets(conn: Any, sid: str) -> dict[str, list[list[Any]]]:
    """Valeurs presentes dans les appels d'une session (avec leur nombre), pour les filtres du tableau."""
    return {name: [[r[0], r[1]] for r in conn.execute(
        f"SELECT {column},COUNT(*) FROM calls WHERE session=? AND {column} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC,1 "
        "LIMIT 200", (sid,))] for name, column in FACETS}


def session_calls(db: ConsoleDB, sid: str, query: dict[str, str]) -> dict[str, Any]:
    """Appels d'une session, dans l'ordre chronologique (order=desc pour l'inverse).

    Filtres : agent, tool, mcp, status (failure = tous les echecs), model, text, since_ns/until_ns (appels qui
    chevauchent la fenetre), ids (identifiants separes par des virgules, MAX_IDS au plus : relecture des appels
    encore ouverts d'une page deja chargee). Curseur `cursor`. fields=lite : champs du tableau seulement ;
    facets=1 : valeurs presentes pour chaque filtre.
    """
    selection = {"session": sid, "overlap": "1"}
    for key in ("agent", "tool", "mcp", "status", "model"):
        if query.get(key):
            selection[key] = query[key]
    if query.get("text"):
        selection["search"] = query["text"]
    for key, target in (("since_ns", "since"), ("until_ns", "until")):
        value = _int(query, key)
        if value is not None:
            selection[target] = str(value)
    where, args = filters(selection)
    ids = [i for i in (query.get("ids") or "").split(",") if i][:MAX_IDS]
    if ids:
        where += f" AND id IN ({','.join('?' * len(ids))})"
        args = [*args, *ids]
    limit = _int(query, "limit", 100, 1, 500)
    descending = query.get("order") == "desc"
    op, direction = ("<", "DESC") if descending else (">", "ASC")
    cursor = _cursor(query.get("cursor"))
    page_where, page_args = where, list(args)
    if cursor:
        page_where += f" AND (at_ms{op}? OR (at_ms=? AND id{op}?))"
        page_args += [cursor[0], cursor[0], cursor[1]]
    with db.connect() as conn:
        _session(conn, sid)
        rows = conn.execute(f"SELECT id,at_ms,data FROM calls WHERE {page_where} "
                            f"ORDER BY at_ms {direction},id {direction} LIMIT ?", [*page_args, limit + 1]).fetchall()
        total = conn.execute(f"SELECT COUNT(*) FROM calls WHERE {where}", args).fetchone()[0]
        facets = call_facets(conn, sid) if _flag(query, "facets") else None
    more = len(rows) > limit
    rows = rows[:limit]
    lite = query.get("fields") == "lite"
    items = [lite_call(json.loads(r["data"]), r["at_ms"], r["id"]) if lite else json.loads(r["data"]) for r in rows]
    result = {"items": items, "total": total, "cursor": f"{rows[-1]['at_ms']}:{rows[-1]['id']}" if more else None}
    if facets is not None:
        result["facets"] = facets
    return result


def call_detail(db: ConsoleDB, sid: str, ref: str) -> dict[str, Any]:
    """Appel complet d'une session (export, observations sources, sortie deja conservee), par identifiant ou par cle
    d'appel (les intervalles du Gantt ne portent que la cle)."""
    from .sources import saved
    with db.connect() as conn:
        row = _session(conn, sid)
        cid = next((c for c in (ref, identity(f"{sid}\0{ref}"))
                    if conn.execute("SELECT 1 FROM calls WHERE id=? AND session=?", (c, sid)).fetchone()), None)
    if cid is None:
        raise KeyError("Appel inconnu dans cette session.")
    project = db.project(row["project"])
    call, events = project.call(cid)
    return {"call": call, "events": events, "output": saved(project, cid), "project": row["project"],
            "output_note": "La taille et la duree sont observees. Les sorties brutes ne sont pas stockees dans les "
                           "observations normalisees ; elles peuvent etre relues dans le journal natif, masquees."}


def session_lanes(db: ConsoleDB, sid: str, query: dict[str, str]) -> dict[str, Any]:
    """Intervalles du Gantt (appels et requetes) qui chevauchent [since_ns, until_ns], tries par debut."""
    since = _int(query, "since_ns")
    until = _int(query, "until_ns")
    limit = _int(query, "limit", 2000, 1, 20000)
    clauses, args = ["session=?"], [sid]
    if until is not None:
        clauses.append("start_ns<=?")
        args.append(until)
    if since is not None:
        clauses.append("COALESCE(end_ns,start_ns)>=?")
        args.append(since)
    cursor = _cursor(query.get("cursor"))
    if cursor:
        clauses.append("(start_ns>? OR (start_ns=? AND id>?))")
        args += [cursor[0], cursor[0], cursor[1]]
    with db.connect() as conn:
        row = _session(conn, sid)
        rows = conn.execute(f"SELECT id,start_ns,data FROM lanes WHERE {' AND '.join(clauses)} "
                            "ORDER BY start_ns,id LIMIT ?", [*args, limit + 1]).fetchall()
        bounds = conn.execute("SELECT MIN(start_ns),MAX(COALESCE(end_ns,start_ns)),COUNT(*) FROM lanes WHERE session=?",
                              (sid,)).fetchone()
        timing = conn.execute("SELECT data FROM session_sections WHERE session=? AND name='timing'", (sid,)).fetchone()
        agents = [dict(r) for r in conn.execute("SELECT agent_id,parent_id,label,agent_type,model,calls,first_ms,last_ms "
                                                "FROM agents WHERE session=? ORDER BY first_ms,agent_id", (sid,))]
    more = len(rows) > limit
    rows = rows[:limit]
    timing = unpack(timing[0]) if timing else None
    lanes = timing.get("lanes") if isinstance(timing, dict) and isinstance(timing.get("lanes"), list) else agents
    sections = session_row(row)["sections"] or {}
    # * `id` : cle stable de l'intervalle (table lanes), pour fusionner une relecture partielle (since_ns) en direct.
    return {"items": [{**json.loads(r["data"]), "id": r["id"]} for r in rows], "truncated": more,
            "cursor": f"{rows[-1]['start_ns']}:{rows[-1]['id']}" if more else None,
            "lanes": lanes, "bounds": [bounds[0], bounds[1]], "intervals": bounds[2],
            "source": sections.get("lanes"), "since_ns": since, "until_ns": until}


# ---------------------------------------------------------------------- vues multi-sessions
def aggregate(aggs: Aggregates, name: str, query: dict[str, str]) -> dict[str, Any]:
    """Agregat en cache pour la portee demandee (period, project). Projet inconnu : KeyError (404), sans creer de
    ligne de cache ni de calcul pour une portee qui ne correspond a rien."""
    project = query.get("project") or None
    if project is not None:
        aggs.db.project(project)
    return aggs.get(name, scope_key(project, query.get("period") or "all"))


def proposals_dir(home: Path, key: str) -> Path:
    """Dossier d'un brouillon : nom lisible et court, rendu unique par une empreinte de la cle."""
    readable = re.sub(r"[^A-Za-z0-9._-]+", "-", key).strip("-.")[:60] or "motif"
    return home / "exports" / "proposals" / f"{readable}-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:10]}"


def _drafted(home: Path, key: str, limit: int = 40) -> list[str]:
    """Brouillons deja ecrits pour un motif : draft() ecrit dans un sous-dossier neuf a chaque demande."""
    folder = proposals_dir(home, key)
    try:
        return sorted(str(p) for p in folder.rglob("*") if p.is_file())[:limit]
    except OSError:
        return []


def repetitions(aggs: Aggregates, home: Path, query: dict[str, str]) -> dict[str, Any]:
    """Taches repetees entre sessions (mine_patterns) ; chaque motif dit si un brouillon existe deja."""
    result = aggregate(aggs, "patterns", query)
    data = result.get("data") or {}
    for pattern in data.get("patterns") or []:
        if isinstance(pattern, dict) and pattern.get("key") is not None:
            pattern["drafts"] = _drafted(home, str(pattern["key"]))
    return result


def find_pattern(db: ConsoleDB, key: str, scope: str | None = None) -> dict[str, Any]:
    """Motif d'une liste deja calculee (la portee demandee d'abord, puis toutes les autres)."""
    with db.connect() as conn:
        rows = conn.execute("SELECT scope,data FROM aggregates WHERE name='patterns' AND data IS NOT NULL "
                            "ORDER BY scope=? DESC,computed_ns DESC", (scope or "",)).fetchall()
    for row in rows:
        for pattern in (unpack(row["data"]) or {}).get("patterns") or []:
            if isinstance(pattern, dict) and str(pattern.get("key")) == key:
                return pattern
    raise KeyError("Motif inconnu : rechargez la liste des taches repetees.")


def draft_pattern(db: ConsoleDB, home: Path, key: str, body: dict[str, Any]) -> dict[str, Any]:
    """Ecrit les brouillons d'un motif (SKILL.md, contrat d'outil MCP, extrait CLAUDE.md/AGENTS.md) sous
    <home>/exports/proposals/ et retourne leurs chemins. Rien n'est installe ni ecrit ailleurs."""
    draft = optional(*DRAFT)
    if draft is None:
        raise Unavailable(f"{DRAFT[0]}.{DRAFT[1]} absent de cette version : brouillons indisponibles.")
    scope = scope_key(str(body.get("project") or "") or None, str(body.get("period") or "all"))
    pattern = find_pattern(db, key, scope)
    folder = proposals_dir(home, key)
    folder.mkdir(parents=True, exist_ok=True)
    written = [str(p) for p in draft(pattern, folder) or []]
    root = folder.resolve()
    outside = [p for p in written if not Path(p).resolve().is_relative_to(root)]
    if outside:
        raise ValueError("Brouillon ecrit hors du dossier des propositions : " + ", ".join(outside[:3]))
    return {"key": key, "dir": str(folder), "paths": written, "scope": parse_scope(scope),
            "note": "Brouillons a relire avant usage ; rien n'est installe ni active."}
