"""Requetes de la console sur les resultats d'analyse publies, limitees au projet choisi.

# * Les analyses sont produites en arriere-plan par worker.py ; ici, uniquement des lectures SQL indexees.
# * Horodatages stockes en millisecondes ; l'API garde des nanosecondes (ms * 1e6) pour l'interface existante.
"""
from __future__ import annotations

import json
from typing import Any

from .storage import Project

NS = 1_000_000
FAILURE_SQL = "status IN ('error','timeout','denied','failure')"


def filters(query: dict[str, str], project: str | None = None) -> tuple[str, list[Any]]:
    """Clause WHERE sur la table calls. since/until sont en nanosecondes (contrat de l'interface)."""
    clauses, args = [], []
    if project is not None:
        clauses.append("project=?")
        args.append(project)
    for field, col in (("session", "session"), ("client", "client"), ("status", "status"), ("mcp", "mcp"),
                       ("tool", "tool"), ("agent", "agent_id"), ("model", "model")):
        if query.get(field):
            if field == "status" and query[field] == "failure":
                clauses.append(FAILURE_SQL)
                continue
            clauses.append(f"{col}=?")
            args.append(query[field])
    for field, op in (("since", ">="), ("until", "<=")):
        if query.get(field):
            value = int(query[field]) // NS
            if field == "since" and query.get("overlap") == "1":
                clauses.append("(end_ms IS NULL OR end_ms>=?)")
                args.append(value)
                continue
            clauses.append(f"at_ms{op}?")
            args.append(value)
    if query.get("search"):
        clauses.append("(tool LIKE ? ESCAPE '\\' OR data LIKE ? ESCAPE '\\')")
        pattern = "%" + query["search"][:200].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        args.extend([pattern, pattern])
    return " AND ".join(clauses) or "1=1", args


def calls_page(project: Project, query: dict[str, str]) -> dict[str, Any]:
    where, args = filters(query, project.id)
    limit = min(200, max(1, int(query.get("limit", 75))))
    cursor = query.get("cursor")
    page_where, page_args = where, list(args)
    if cursor:
        at, cid = cursor.split(":", 1)
        page_where += " AND (at_ms<? OR (at_ms=? AND id<?))"
        page_args += [int(at), int(at), cid]
    with project.db() as db:
        rows = db.execute(f"SELECT id,at_ms,data FROM calls WHERE {page_where} ORDER BY at_ms DESC,id DESC LIMIT ?",
                          page_args + [limit + 1]).fetchall()
        total = db.execute(f"SELECT COUNT(*) FROM calls WHERE {where}", args).fetchone()[0]
    more = len(rows) > limit
    rows = rows[:limit]
    return {"items": [json.loads(r["data"]) for r in rows], "total": total,
            "cursor": f"{rows[-1]['at_ms']}:{rows[-1]['id']}" if more else None}


SESSION_FIELDS = ("id,client,native_id,label,project,project_path,project_name,revision,analysed_revision,first_ns,"
                  "last_ns,event_count,error,start_ms,end_ms,models,calls,agents,errors,requests,uncached_input,"
                  "cached_input,cache_write,output_tokens,total_tokens,cost_usd,tokens_source,savings_low,savings_high,"
                  "sections,analysis_ms,analysed_ns")


def session_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    for key in ("models", "sections"):
        data[key] = json.loads(data[key]) if data.get(key) else None
    data["pending"] = data["revision"] != data["analysed_revision"]
    return data


def sessions(project: Project, limit: int = 500) -> list[dict[str, Any]]:
    with project.db() as db:
        rows = db.execute(f"SELECT {SESSION_FIELDS} FROM sessions WHERE project=? ORDER BY last_ns DESC LIMIT ?",
                          (project.id, limit)).fetchall()
    return [session_row(r) for r in rows]


def summary(project: Project) -> dict[str, Any]:
    """Resume d'un projet pour le contexte du chat : statuts des appels et derniers fichiers vus par la carte."""
    with project.db() as db:
        rows = db.execute("SELECT status,COUNT(*) n,COALESCE(SUM(CASE WHEN duration_reliable THEN duration_ms END),0) duration_ms,"
                          "SUM(duration_ms IS NULL OR duration_reliable=0) unknown FROM calls WHERE project=? "
                          "GROUP BY status", (project.id,)).fetchall()
        changes = db.execute("SELECT path,at_ns FROM changes WHERE project=? ORDER BY at_ns DESC LIMIT 10",
                             (project.id,)).fetchall()
    return {"project": project.info(), "statuses": [dict(r) for r in rows], "changes": [dict(r) for r in changes]}
