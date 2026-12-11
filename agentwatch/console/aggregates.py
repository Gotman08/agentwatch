"""Agregats multi-sessions de la console, recalcules en arriere-plan (debounce) et mis en cache.

# * overview : totaux, par client, projet et modele, sessions et signalements les plus couteux (SQL sur les
#   resultats deja publies par session : jamais de relecture des observations).
# * tokens : ventilation multi-sessions (familles d'outils, serveurs MCP, outils, modeles, agents, sorties relues).
# * mcp : classement des serveurs et outils MCP (merge_mcp_stats, contrat A1) sur les lignes mcp_session_stats, et
#   mesures exactes des appels MCP observes (toujours disponibles).
# * patterns : taches repetees entre sessions (mine_patterns, contrat A1) sur les formes de session.
# * Une API absente de cette version donne une section "indisponible", jamais une erreur.
# * Portee = projet (ou "*") et periode (today, 7d, 30d, all). "*" sur toute la periode : recalculee en
#   arriere-plan ; une autre portee est calculee a sa premiere demande, puis rafraichie en arriere-plan tant
#   qu'elle est consultee (la valeur en cache est servie, marquee `stale`).
# ? Periode : sessions actives pendant la periode (derniere observation apres son debut), comptees en entier ; la
#   serie par jour et le classement par modele de secours utilisent l'horodatage de chaque requete.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from .mcp import METHOD as MCP_METHOD, measure as measure_mcp
from .storage import ConsoleDB, pack, unpack
from .worker import UNAVAILABLE, optional

ALL = "*"
INTERVALS_S = {"overview": 5.0, "tokens": 10.0, "mcp": 15.0, "patterns": 60.0}
UNIT = "uncached_input+output"
PERIODS = ("today", "7d", "30d", "all")
DAY_MS = 86_400_000
# * Une fenetre glissante (today, 7d, 30d) se deplace meme sans nouvelle analyse : recalculee au moins a ce rythme.
PERIOD_MAX_AGE_S = 300.0
# * Portee consultee : gardee a jour en arriere-plan pendant ce delai apres la derniere demande.
WANTED_TTL_S = 600.0
# * Portee (projet, periode) plus consultee : sa ligne de cache et son verrou sont retires apres ce delai. Une
#   nouvelle visite la recalcule a la demande (calcul indexe sur un seul projet).
SCOPE_KEEP_S = 6 * 3600.0


def period_start_ms(period: str | None, now_ms: int | None = None) -> int | None:
    """Debut de la periode en ms (None pour all). today = minuit local."""
    period = period or "all"
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    if period == "all":
        return None
    if period == "today":
        local = time.localtime(now_ms / 1000)
        return int(time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1)) * 1000)
    if period in ("7d", "30d"):
        return now_ms - int(period[:-1]) * DAY_MS
    raise ValueError("Periode inconnue : today, 7d, 30d ou all.")


def scope_key(project: str | None = None, period: str | None = None) -> str:
    """Cle de cache : projet (ou "*"), suivi de "|periode" hors periode complete."""
    period = period or "all"
    if period not in PERIODS:
        raise ValueError("Periode inconnue : today, 7d, 30d ou all.")
    base = project or ALL
    return base if period == "all" else f"{base}|{period}"


def parse_scope(scope: str) -> tuple[str | None, str]:
    base, _, period = scope.partition("|")
    return (None if base == ALL else base), (period or "all")


def _scope(project: str | None, alias: str = "", since_ms: int | None = None) -> tuple[str, list[Any]]:
    prefix = alias + "." if alias else ""
    clauses, args = [], []
    if project:
        clauses.append(f"{prefix}project=?")
        args.append(project)
    if since_ms is not None:
        clauses.append(f"{prefix}last_ns>=?")
        args.append(since_ms * 1_000_000)
    return " AND ".join(clauses) or "1=1", args


def overview(db: ConsoleDB, project: str | None = None, since_ms: int | None = None) -> dict[str, Any]:
    """Vue d'ensemble en tokens non caches + sortie (unite des gains), avec totaux et classements."""
    where, args = _scope(project, since_ms=since_ms)
    swhere, sargs = _scope(project, "s", since_ms)
    cost = "COALESCE(uncached_input,0)+COALESCE(output_tokens,0)"
    with db.connect() as conn:
        totals = dict(conn.execute(
            "SELECT COUNT(*) sessions,COALESCE(SUM(calls),0) calls,COALESCE(SUM(errors),0) errors,"
            "COALESCE(SUM(requests),0) requests,SUM(uncached_input) uncached_input,SUM(cached_input) cached_input,"
            "SUM(cache_write) cache_write,SUM(output_tokens) output_tokens,SUM(total_tokens) total_tokens,"
            "SUM(cost_usd) cost_usd,COALESCE(SUM(cost_usd IS NOT NULL),0) priced_sessions,"
            "SUM(savings_low) savings_low,SUM(savings_high) savings_high,"
            "COALESCE(SUM(revision!=analysed_revision),0) pending,COALESCE(SUM(error IS NOT NULL),0) failed,"
            "SUM(uncached_input IS NOT NULL) measured_sessions,MIN(first_ns) first_ns,MAX(last_ns) last_ns "
            f"FROM sessions WHERE {where}", args).fetchone())
        by_client = [dict(r) for r in conn.execute(
            f"SELECT client,COUNT(*) sessions,COALESCE(SUM(calls),0) calls,SUM({cost}) tokens,"
            f"SUM(total_tokens) total_tokens FROM sessions WHERE {where} GROUP BY client ORDER BY tokens DESC", args)]
        by_project = [dict(r) for r in conn.execute(
            f"SELECT project id,MAX(project_name) name,MAX(project_path) path,COUNT(*) sessions,"
            f"COALESCE(SUM(calls),0) calls,SUM({cost}) tokens,SUM(savings_high) savings_high,MAX(last_ns) last_ns "
            f"FROM sessions WHERE {where} GROUP BY project ORDER BY tokens DESC,last_ns DESC LIMIT 50", args)]
        by_model = [dict(r) for r in conn.execute(
            "SELECT COALESCE(r.model,'inconnu') model,COUNT(*) requests,"
            "SUM(COALESCE(r.input_tokens,0)-COALESCE(r.cached_input,0)) uncached_input,"
            "SUM(r.cached_input) cached_input,SUM(r.cache_write) cache_write,SUM(r.output_tokens) output_tokens,"
            "COUNT(DISTINCT r.session) sessions FROM requests r JOIN sessions s ON s.id=r.session "
            f"WHERE {swhere} GROUP BY 1 ORDER BY SUM(COALESCE(r.input_tokens,0)-COALESCE(r.cached_input,0)"
            "+COALESCE(r.output_tokens,0)) DESC", sargs)]
        top_sessions = [dict(r) for r in conn.execute(
            f"SELECT id,label,client,project,project_name,start_ms,end_ms,calls,errors,uncached_input,output_tokens,"
            f"total_tokens,savings_low,savings_high,{cost} tokens FROM sessions WHERE {where} AND uncached_input IS NOT NULL "
            "ORDER BY tokens DESC LIMIT 20", args)]
        top_findings = [dict(r) for r in conn.execute(
            "SELECT f.session,f.id,f.rule_id,f.kind,f.confidence,f.title,f.savings_low,f.savings_high,"
            "s.label,s.project_name FROM findings f JOIN sessions s ON s.id=f.session "
            f"WHERE {swhere} AND COALESCE(json_extract(f.data,'$.feedback.mark'),'')!='false-positive' "
            "ORDER BY f.savings_high IS NULL,f.savings_high DESC,f.confidence='high' DESC LIMIT 20", sargs)]
        since = max(int(time.time() * 1000) - 30 * DAY_MS, since_ms or 0)
        daily = [dict(r) for r in conn.execute(
            "SELECT r.at_ms/86400000*86400000 day_ms,COUNT(*) requests,"
            "SUM(COALESCE(r.input_tokens,0)-COALESCE(r.cached_input,0)+COALESCE(r.output_tokens,0)) tokens "
            f"FROM requests r JOIN sessions s ON s.id=r.session WHERE {swhere} AND r.at_ms>=? "
            "GROUP BY 1 ORDER BY 1", [*sargs, since])]
    return {"unit": UNIT, "project": project, "since_ms": since_ms, "totals": totals, "by_client": by_client, "by_project": by_project,
            "by_model": by_model, "top_sessions": top_sessions, "top_findings": top_findings, "daily": daily,
            "method": {"tokens": "Tokens mesures par session (releves du client), non caches + sortie.",
                       "savings": "Potentiel estime : somme des estimations des signalements, plafonnee par session.",
                       "by_model": "Releves par requete seulement ; les sessions sans releve par requete n'y figurent pas."}}


def mcp_ranking(db: ConsoleDB, project: str | None = None, since_ms: int | None = None) -> dict[str, Any]:
    """Classement fusionne (merge_mcp_stats, avec conseils) ; a defaut, mesures exactes des appels MCP observes.

    # * Les mesures observees relisent chaque appel MCP (1,5 s pour 40 000 appels) : calculees seulement quand la
    #   fusion A1 manque, qui travaille sur les lignes deja resumees par session (quelques dizaines de ms).
    """
    where, args = _scope(project, "s", since_ms)
    merge = optional("agentwatch.reports.mcp_report", "merge_mcp_stats")
    with db.connect() as conn:
        if merge is None:
            call_where, call_args = ["mcp IS NOT NULL"], []
            if project:
                call_where.append("project=?")
                call_args.append(project)
            if since_ms is not None:
                call_where.append("at_ms>=?")
                call_args.append(since_ms)
            total, servers, tools = measure_mcp(conn, " AND ".join(call_where), call_args)
            return {**_unavailable("agentwatch.reports.mcp_report.merge_mcp_stats"), "project": project,
                    "since_ms": since_ms,
                    "observed": {"total": total, "servers": servers, "tools": tools, "method": MCP_METHOD}}
        rows = conn.execute("SELECT m.data FROM mcp_stats m JOIN sessions s ON s.id=m.session "
                            f"WHERE {where}", args)
        result = merge(json.loads(r[0]) for r in rows)
    return {"available": True, "project": project, "since_ms": since_ms,
            **(result if isinstance(result, dict) else {"result": result})}


def patterns(db: ConsoleDB, project: str | None = None, since_ms: int | None = None,
             min_sessions: int = 3) -> dict[str, Any]:
    mine = optional("agentwatch.reports.proposals", "mine_patterns")
    if mine is None:
        return {**_unavailable("agentwatch.reports.proposals.mine_patterns"), "project": project, "since_ms": since_ms}
    where, args = _scope(project, "s", since_ms)
    with db.connect() as conn:
        rows = conn.execute("SELECT h.data FROM shapes h JOIN sessions s ON s.id=h.session "
                            f"WHERE {where} ORDER BY s.first_ns", args)
        found = mine((json.loads(r[0]) for r in rows), min_sessions=min_sessions)
    return {"available": True, "project": project, "since_ms": since_ms, "min_sessions": min_sessions,
            "patterns": found}


TOKEN_DIMS = ("family", "mcp_server", "tool", "model", "agent")


def tokens(db: ConsoleDB, project: str | None = None, since_ms: int | None = None) -> dict[str, Any]:
    """Ou partent les tokens sur plusieurs sessions : sommes des ventilations token_breakdown publiees par session."""
    where, args = _scope(project, "s", since_ms)
    with db.connect() as conn:
        totals = dict(conn.execute(
            "SELECT COUNT(*) sessions,COALESCE(SUM(s.uncached_input IS NOT NULL),0) measured_sessions,"
            "SUM(s.uncached_input) uncached_input,SUM(s.cached_input) cached_input,SUM(s.cache_write) cache_write,"
            "SUM(s.output_tokens) output_tokens,SUM(s.total_tokens) total_tokens,SUM(s.cost_usd) cost_usd,"
            "COALESCE(SUM(s.cost_usd IS NOT NULL),0) priced_sessions,COALESCE(SUM(s.requests),0) requests,"
            "COALESCE(SUM(s.tokens_source='token_breakdown'),0) breakdown_sessions "
            f"FROM sessions s WHERE {where}", args).fetchone())
        known = (totals["uncached_input"] or 0) + (totals["cached_input"] or 0)
        totals["unit_tokens"] = (None if totals["uncached_input"] is None and totals["output_tokens"] is None
                                 else (totals["uncached_input"] or 0) + (totals["output_tokens"] or 0))
        totals["cache_hit_ratio"] = round((totals["cached_input"] or 0) / known, 4) if known else None
        dims = {dim: _token_dim(conn, dim, where, args) for dim in TOKEN_DIMS}
        if not dims["model"]:
            dims["model"] = [dict(r) for r in conn.execute(
                "SELECT COALESCE(r.model,'inconnu') key,COUNT(*) requests,COUNT(DISTINCT r.session) sessions,"
                "SUM(COALESCE(r.input_tokens,0)-COALESCE(r.cached_input,0)) uncached_input,"
                "SUM(r.cached_input) cached_input,SUM(r.cache_write) cache_write,SUM(r.output_tokens) output "
                f"FROM requests r JOIN sessions s ON s.id=r.session WHERE {where} GROUP BY 1 "
                "ORDER BY SUM(COALESCE(r.input_tokens,0)-COALESCE(r.cached_input,0)+COALESCE(r.output_tokens,0)) DESC",
                args)]
        outputs = [{**json.loads(r["data"] or "{}"), "session": r["session"], "key": r["key"], "label": r["label"],
                    "session_label": r["session_label"], "tokens_added": r["tokens_added"],
                    "tokens_reread": r["tokens_reread"]} for r in conn.execute(
            "SELECT t.session,t.key,t.tokens_added,t.tokens_reread,t.data,json_extract(t.data,'$.label') label,"
            "s.label session_label FROM token_rows t JOIN sessions s ON s.id=t.session "
            f"WHERE t.dim='output' AND {where} ORDER BY t.tokens_reread DESC LIMIT 30", args)]
        top_sessions = [dict(r) for r in conn.execute(
            "SELECT s.id,s.label,s.client,s.project,s.project_name,s.start_ms,s.end_ms,s.calls,s.uncached_input,"
            "s.cached_input,s.output_tokens,s.cost_usd,s.savings_high,"
            "COALESCE(s.uncached_input,0)+COALESCE(s.output_tokens,0) tokens "
            f"FROM sessions s WHERE {where} AND s.uncached_input IS NOT NULL ORDER BY tokens DESC LIMIT 20", args)]
        cache = cache_summary(conn, where, args, totals["cache_hit_ratio"])
    return {"unit": UNIT, "project": project, "since_ms": since_ms, "totals": totals, "cache": cache,
            "by_family": dims["family"], "by_mcp_server": dims["mcp_server"], "by_tool": dims["tool"],
            "by_model": dims["model"], "by_agent": dims["agent"], "top_outputs": outputs, "top_sessions": top_sessions,
            "method": {"unit": "Entree non mise en cache + sortie ; l'entree lue en cache est donnee a part.",
                       "families": "Sommes des ventilations token_breakdown des sessions mesurees : tokens ajoutes au "
                                   "contexte par les sorties d'outils et relus par les requetes suivantes.",
                       "cost": "Cout estime (tarifs publics) ; aucune donnee de facturation lue.",
                       "period": "Sessions actives pendant la periode, comptees en entier."}}


def cache_summary(conn: Any, where: str, args: list[Any], hit_ratio: float | None) -> dict[str, Any]:
    """Cache sur plusieurs sessions : taux de lecture, reconstructions (lignes `cache` de token_rows) et sessions qui
    en ont le plus."""
    join = f"FROM token_rows t JOIN sessions s ON s.id=t.session WHERE t.dim='cache' AND {where}"
    summary = dict(conn.execute(
        "SELECT COUNT(*) sessions,COALESCE(SUM(t.calls),0) rebuilds,COALESCE(SUM(t.cache_write),0) rebuild_write_tokens,"
        f"SUM(t.cost_usd) rebuild_extra_cost_usd_est,COALESCE(SUM(t.requests),0) requests {join}", args).fetchone())
    summary["top_sessions"] = [dict(r) for r in conn.execute(
        "SELECT s.id,s.label,s.project_name,t.calls rebuilds,t.cache_write rebuild_write_tokens,"
        f"t.cost_usd rebuild_extra_cost_usd_est,json_extract(t.data,'$.hit_ratio') hit_ratio {join} AND t.calls>0 "
        "ORDER BY t.cache_write DESC LIMIT 10", args)]
    return {"hit_ratio": hit_ratio, **summary,
            "method": "Reconstruction : requete (hors premiere de sa fenetre) dont l'ecriture en cache depasse la moitie "
                      "de l'entree ; surcout estime au tarif d'ecriture moins le tarif de lecture."}


def _token_dim(conn: Any, dim: str, where: str, args: list[Any]) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.key,COUNT(DISTINCT t.session) sessions,SUM(t.calls) calls,SUM(t.requests) requests,"
        "SUM(t.tokens_added) tokens_added,SUM(t.tokens_reread) tokens_reread,SUM(t.uncached_input) uncached_input,"
        "SUM(t.cached_input) cached_input,SUM(t.cache_write) cache_write,SUM(t.output) output,"
        "SUM(t.cost_usd) cost_usd,SUM(json_extract(t.data,'$.definitions.tokens_reread_est')) definitions_reread_est,"
        "MAX(json_extract(t.data,'$.kind')) kind FROM token_rows t JOIN sessions s ON s.id=t.session "
        f"WHERE t.dim=? AND {where} GROUP BY t.key "
        "ORDER BY COALESCE(SUM(t.tokens_added),0)+COALESCE(SUM(t.tokens_reread),0)"
        "+COALESCE(SUM(t.uncached_input),0)+COALESCE(SUM(t.output),0) DESC LIMIT 200", [dim, *args])
    return [{k: v for k, v in dict(r).items() if v is not None} for r in rows]


def _unavailable(name: str) -> dict[str, Any]:
    return {"available": False, "status": UNAVAILABLE,
            "detail": f"{name} absent de cette version : section indisponible."}


COMPUTE: dict[str, Callable[..., dict[str, Any]]] = {
    "overview": overview, "tokens": tokens, "mcp": mcp_ranking, "patterns": patterns}


class Aggregates:
    def __init__(self, db: ConsoleDB, intervals_s: dict[str, float] | None = None):
        self.db = db
        self.intervals = {**INTERVALS_S, **(intervals_s or {})}
        self.lock = threading.RLock()
        self.locks: dict[tuple[str, str], threading.Lock] = {}
        self.wanted: dict[tuple[str, str], float] = {}

    def _cached(self, name: str, scope: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM aggregates WHERE name=? AND scope=?", (name, scope)).fetchone()
        return dict(row) if row else None

    def _lock(self, name: str, scope: str) -> threading.Lock:
        with self.lock:
            return self.locks.setdefault((name, scope), threading.Lock())

    def compute(self, name: str, scope: str = ALL) -> dict[str, Any]:
        """Recalcule et met en cache. Une erreur est gardee avec l'agregat precedent, jamais propagee."""
        if name not in COMPUTE:
            raise KeyError("Agregat inconnu.")
        project, period = parse_scope(scope)
        with self._lock(name, scope):
            generation = self.db.generation()
            started = time.monotonic()
            data, error = None, None
            try:
                data = COMPUTE[name](self.db, project, since_ms=period_start_ms(period))
                if isinstance(data, dict):
                    data["period"] = period
            except Exception as exc:  # noqa: BLE001 - un agregat en echec ne bloque ni la console ni les autres
                error = f"{type(exc).__name__}: {exc}"[:500]
            duration = round((time.monotonic() - started) * 1000)
            with self.db.connect() as conn:
                if data is None:
                    conn.execute("INSERT INTO aggregates(name,scope,generation,computed_ns,duration_ms,error) "
                                 "VALUES(?,?,?,?,?,?) ON CONFLICT(name,scope) DO UPDATE SET generation=excluded.generation,"
                                 "computed_ns=excluded.computed_ns,duration_ms=excluded.duration_ms,error=excluded.error",
                                 (name, scope, generation, time.time_ns(), duration, error))
                else:
                    conn.execute("INSERT OR REPLACE INTO aggregates VALUES(?,?,?,?,?,?,NULL)",
                                 (name, scope, generation, time.time_ns(), duration, pack(data)))
        return self._cached(name, scope) or {}

    def stale(self, row: dict[str, Any] | None, name: str, generation: int, now_ns: int, scope: str = ALL) -> bool:
        """A recalculer : absent, en retard sur les analyses publiees et plus vieux que son intervalle, ou fenetre
        glissante plus vieille que PERIOD_MAX_AGE_S."""
        if row is None:
            return True
        age = now_ns - (row["computed_ns"] or 0)
        if parse_scope(scope)[1] != "all" and age >= PERIOD_MAX_AGE_S * 1e9:
            return True
        return row["generation"] != generation and age >= self.intervals[name] * 1e9

    def _want(self, name: str, scope: str) -> None:
        with self.lock:
            self.wanted[(name, scope)] = time.monotonic()

    def step(self, now_ns: int | None = None) -> list[str]:
        """Recalcul de fond des agregats en retard : globaux, puis portees consultees recemment. Retourne les noms
        recalcules ("nom" pour la portee globale, "nom:portee" sinon)."""
        now = now_ns or time.time_ns()
        generation = self.db.generation()
        with self.lock:
            clock = time.monotonic()
            self.wanted = {k: v for k, v in self.wanted.items() if clock - v < WANTED_TTL_S}
            scopes = [(name, ALL) for name in COMPUTE] + [k for k in self.wanted if k[1] != ALL]
        # * Dates et generations seules, en une requete : au repos, ce tour (chaque seconde) ne relit aucune donnee.
        with self.db.connect() as conn:
            known = {(r["name"], r["scope"]): dict(r)
                     for r in conn.execute("SELECT name,scope,generation,computed_ns FROM aggregates")}
        self._prune(known, set(scopes), now)
        done = []
        for name, scope in scopes:
            if self.stale(known.get((name, scope)), name, generation, now, scope):
                self.compute(name, scope)
                done.append(name if scope == ALL else f"{name}:{scope}")
        return done

    def _prune(self, known: dict[tuple[str, str], dict[str, Any]], wanted: set[tuple[str, str]], now_ns: int) -> None:
        """Portees plus consultees depuis SCOPE_KEEP_S : lignes de cache et verrous retires (sinon une ligne par
        projet, periode et agregat jamais revus, et un verrou par portee demandee, pour toujours)."""
        old = [key for key, row in known.items() if key[1] != ALL and key not in wanted
               and now_ns - (row["computed_ns"] or 0) >= SCOPE_KEEP_S * 1e9]
        if old:
            with self.db.connect() as conn:
                conn.executemany("DELETE FROM aggregates WHERE name=? AND scope=?", old)
        with self.lock:
            for key in [k for k, lock in self.locks.items() if k[1] != ALL and k not in wanted and not lock.locked()]:
                del self.locks[key]

    def get(self, name: str, scope: str = ALL) -> dict[str, Any]:
        """Agregat en cache, calcule ici a sa premiere demande. Une valeur en retard est servie (`stale`) et
        recalculee en arriere-plan : une page ne paie jamais un recalcul complet."""
        if name not in COMPUTE:
            raise KeyError("Agregat inconnu.")
        row = self._cached(name, scope)
        if scope != ALL:
            self._want(name, scope)
        if row is None:
            row = self.compute(name, scope)
        generation = self.db.generation()
        late = row.get("generation") != generation or (
            parse_scope(scope)[1] != "all" and time.time_ns() - (row.get("computed_ns") or 0) >= PERIOD_MAX_AGE_S * 1e9)
        return {"name": name, "scope": scope, "data": unpack(row.get("data")), "error": row.get("error"),
                "generation": row.get("generation"), "computed_ns": row.get("computed_ns"),
                "duration_ms": row.get("duration_ms"), "stale": late}
