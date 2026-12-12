"""Vue multi-sessions : gaspillages recurrents par motif, projet, client et session.

# * Un signalement isole dans une session ne justifie rien : ce qui justifie un script, une
#   skill, un outil MCP ou une regle dans CLAUDE.md / AGENTS.md, c'est un MOTIF qui revient
#   dans plusieurs sessions. Ce module reanalyse chaque session de la fenetre avec les
#   detecteurs, regroupe les signalements par une cle de motif stable (independante de la
#   session, des identifiants d'appel et du client), puis compte les sessions, projets et
#   clients ou chaque motif apparait, et les tokens mesures quand les transcripts sont importes.
# * Rien de nouveau n'est detecte ici : ce sont les signalements par session, agreges. Les
#   contre-indications de chaque signalement restent valables ; `report --session` donne
#   la preuve.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import time
from collections import Counter
from typing import Any, Callable

from agentwatch import __version__
from agentwatch.collector.store import EventStore
from agentwatch.config import config_warnings
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call
from agentwatch.core.session import load_session
from agentwatch.detectors import run_detectors
from agentwatch.detectors.base import Finding, cost_tokens, finding_cost_union, observed_cost
from agentwatch.reports.proposals import _shape_label, mine_patterns, pattern_lines, session_shapes, stable_shapes
from agentwatch.reports.proposals import settings as proposal_settings
from agentwatch.reports.savings import attach_savings, estimate_union, range_text, sum_estimates, token_range
from agentwatch.reports.tokens import session_totals
from agentwatch.detectors.tool_gap import mcp_servers_of, related_servers

TRENDS_VERSION = "1.2"
RULE_LETTERS = ("A", "B", "C", "D", "E", "F", "G", "H")
UNKNOWN_PROJECT = "(inconnu)"
_ERRORS = (S.STATUS_ERROR, S.STATUS_TIMEOUT, S.STATUS_DENIED)
_CONF_RANK = {"high": 3, "medium": 2, "low": 1}
_FP_SUFFIX = re.compile(r" \[[0-9a-f]{6}\]$")
Importer = Callable[[str, str], Any]


def _section(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    v = cfg.get(name)
    return v if isinstance(v, dict) else {}


# ---------------------------------------------------------------------------- cle de motif
def pattern_key(f: Finding) -> tuple[str, str]:
    """(cle stable, libelle) d'un signalement, independants de la session.

    # * A : operation + cible normalisee (chemin relatif au projet quand il est dessous : le
    #   meme fichier relu dans plusieurs projets est un seul motif, le compte de projets le dit).
    # * B : type de boucle + outil + signature d'erreur, pas la cible : la meme erreur sur des
    #   cibles differentes est le meme probleme.
    # * C : outil seulement, le motif etant l'habitude de lire en serie.
    # * D : la sequence de formes d'appels (la recette candidate).
    # * E : famille de service + cible (hote, URL, service) : l'outil qui manque ou qui n'a pas servi.
    """
    ev = f.evidence or {}
    letter = f.rule_id.split(".", 1)[0]
    if letter == "A":
        op, target = ev.get("operation") or "?", ev.get("target")
        if f.kind == "repeated_run":
            return f"A|repeated_run|{op}|{target}", f"{op} relance sans changement : {target!r}"
        if f.kind == "repeated_read_batch":
            tool = ev.get("tool") or "?"
            return f"A|repeated_read_batch|{op}|{tool}", f"lot de lectures {op} refait via {tool}"
        return f"A|repeated_read|{op}|{target}", f"{op} de {target!r} refait"
    if letter == "B":
        kind = f.kind.removesuffix("_probable")
        tool = (f.call_refs[0].get("tool") if f.call_refs else None) or "?"
        sig = ev.get("error_signature") or "(sans signature)"
        suffix = "" if kind == "persistent" else f" ({kind})"
        return f"B|{kind}|{tool}|{sig}", f"{tool} en echec `{sig}`{suffix}"
    if letter == "C":
        tool = ev.get("tool") or "?"
        return f"C|{tool}", f"appels {tool} en serie sur des cibles differentes"
    if letter == "D":
        pattern = [str(p) for p in (ev.get("pattern") or [])]
        recipe = f.proposal.get("recipe") if isinstance(f.proposal, dict) else None
        name = recipe.get("name") if isinstance(recipe, dict) else None
        # * Libelle tire de la cle : operation et classe de cible de chaque etape (`read *.md -> edit *.md`). Le nom de
        #   la recette (outils seuls, `Read -> Edit`) donnait le meme libelle a des motifs differents.
        steps = " -> ".join(_shape_label(p)[0] for p in pattern)
        return "D|" + "\x1f".join(pattern), f"sequence {steps or name or '?'}"
    if letter == "E":
        family, target = ev.get("family") or "?", ev.get("target") or "?"
        return f"E|{family}|{target}", f"commandes {family} vers {target!r} faites a la main"
    if letter == "F":
        # * F : la consigne elle-meme (empreinte de son premier paragraphe, cle locale) : redonnee dans plusieurs sessions.
        fps = ev.get("paragraph_fingerprints") or ["?"]
        return f"F|{ev.get('role')}|{fps[0]}", f"consigne redonnee ({ev.get('role')}, {ev.get('paragraph_chars')} caracteres, empreinte {str(fps[0])[:8]})"
    if letter == "G":
        # * G : l'outil et la nature de la repetition (sondage, attente relancee...), pas la cible : sonder un autre job
        #   avec le meme outil est la meme habitude.
        tool = ev.get("tool") or "?"
        return f"G|{f.kind}|{tool}", f"{tool} : {f.title.split(' (')[0].lower()}"
    if letter == "H":
        # * H : l'outil MCP (ou la suite d'outils enchaines) et la nature du probleme, pas la cible ni les tailles.
        tools = ev.get("tools") or [f"{ev.get('server') or '?'}/{ev.get('tool') or '?'}"]
        label = ", ".join(str(t) for t in tools)
        text = {"pagination_loop": "lu page par page", "serial_in_response": "appels d'une reponse enchaines",
                "oversized_output": "sorties trop grosses pour le contexte"}.get(f.kind, f.kind)
        return f"H|{f.kind}|" + "\x1f".join(str(t) for t in tools), f"{label} : {text}"
    return f"{f.rule_id}|{f.kind}|{f.title}", f.title


def _project_key(project_dir: str | None, case_insensitive: bool) -> str:
    if not project_dir:
        return UNKNOWN_PROJECT
    p = project_dir.replace("\\", "/").rstrip("/") or "/"
    return p.lower() if case_insensitive else p


def _rule_letter(f: Finding) -> str:
    return f.rule_id.split(".", 1)[0]


def _empty_by_rule() -> dict[str, int]:
    return {letter: 0 for letter in RULE_LETTERS}


# ---------------------------------------------------------------------------- collecte
def _false_positive(f: Finding, feedback: dict[str, dict[str, Any]]) -> bool:
    return (feedback.get(f.finding_id) or {}).get("mark") == "false-positive"


def _fields(obj: Any) -> dict[str, Any]:
    """Champs d'un signalement ou d'un appel, sans copie (memes objets) : `_restore` le refait a l'identique."""
    return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}


def _restore(cls: Any, values: dict[str, Any]) -> Any:
    names = dataclasses.fields(cls)
    obj = cls(**{f.name: values[f.name] for f in names if f.init and f.name in values})
    for f in names:
        if not f.init and f.name in values:
            setattr(obj, f.name, values[f.name])
    return obj


def _session_part(view: Any, cfg: dict[str, Any], feedback: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Ce que les tendances gardent d'une session : signalements complets, appels qu'ils citent, union des gains des
    signalements actifs (et les faux positifs qui l'ont fixee), tokens, serveurs MCP. Objets JSON simples quand les
    signalements le sont : partie gardee par session (reports/derived_cache.py)."""
    findings = run_detectors(view, cfg)
    from agentwatch.reports.replacements import attach_replacements
    attach_replacements(view, findings, cfg)
    # * Gains estimes tant que la vue est la : par signalement, et union des signalements actifs de la session.
    attach_savings(view, findings, cfg)
    active = [f for f in findings if not _false_positive(f, feedback)]
    savings_union = estimate_union(view, active, cfg)
    # * Tokens de la session, sous-agents compris, selon la ventilation des tokens (source la plus complete de chaque
    #   agent) : meme perimetre pour Claude et Codex, et une tranche n'en a jamais plus que la session entiere.
    session_usage = session_totals(view)
    # * Seuls les appels cites par un signalement sont relus ensuite (couts des motifs et de l'union) : garder tous
    #   les appels de toutes les sessions de la fenetre coutait ~2,5 Ko par appel jusqu'a la fin (+80 Mo sur 30 jours).
    referenced = {key for f in findings for key in f.calls}
    return {
        "session_id": view.session_id, "project_dir": view.project_dir, "first_time": view.first_time,
        "last_time": view.last_time, "last_ns": view.last_ns or 0,
        "calls": len(view.calls), "errors": sum(1 for x in view.calls if x.status in _ERRORS),
        "findings": [_fields(f) for f in findings],
        "cited_calls": [_fields(c) for c in view.calls if c.key in referenced],
        "mcp_servers": {name: sorted(tools) for name, tools in mcp_servers_of(view.calls).items()},
        "savings_union": savings_union,
        "false_positives": sorted(f.finding_id for f in findings if _false_positive(f, feedback)),
        "tokens": session_usage["all_tokens"] if session_usage else None,
    }


def _false_positive_ids(findings: list[dict[str, Any]], feedback: dict[str, dict[str, Any]]) -> list[str]:
    return sorted(str(d.get("finding_id")) for d in findings
                  if (feedback.get(d.get("finding_id")) or {}).get("mark") == "false-positive")


def _part_ok(part: Any, feedback: dict[str, dict[str, Any]]) -> bool:
    """Partie relue utilisable : complete, et union des gains calculee avec les memes faux positifs qu'aujourd'hui."""
    keys = ("session_id", "project_dir", "first_time", "last_time", "last_ns", "calls", "errors", "findings",
            "cited_calls", "mcp_servers", "savings_union", "false_positives", "tokens")
    if not isinstance(part, dict) or any(k not in part for k in keys):
        return False
    findings, calls = part["findings"], part["cited_calls"]
    if not isinstance(findings, list) or not isinstance(calls, list) or not isinstance(part["mcp_servers"], dict):
        return False
    need_f = {f.name for f in dataclasses.fields(Finding) if f.init and f.default is dataclasses.MISSING
              and f.default_factory is dataclasses.MISSING}
    need_c = {f.name for f in dataclasses.fields(Call) if f.init and f.default is dataclasses.MISSING
              and f.default_factory is dataclasses.MISSING}
    if not all(isinstance(d, dict) and need_f <= d.keys() for d in findings):
        return False
    if not all(isinstance(d, dict) and need_c <= d.keys() for d in calls):
        return False
    return _false_positive_ids(findings, feedback) == part["false_positives"]


def _internal_failure(estimate: Any) -> bool:
    """Gain rendu vide par un echec interne (savings._empty : MemoryError...) ?"""
    return isinstance(estimate, dict) and str(estimate.get("method") or "").startswith("non chiffrable : erreur interne")


def _stable_part(name: str, part: Any) -> bool:
    """Partie a garder sous `<home>/index/derived` : sans echec interne (formes en erreur, gain d'un signalement ou de
    leur union non chiffre par erreur interne). Un echec peut-etre passager est recalcule a l'appel suivant."""
    if name != "trends":
        return stable_shapes(name, part)
    if not isinstance(part, dict) or _internal_failure(part.get("savings_union")):
        return False
    return not any(isinstance(f, dict) and _internal_failure(f.get("savings")) for f in part.get("findings") or ())


def _row(client: str, skey: str, part: dict[str, Any], shapes: dict[str, Any], case_insensitive: bool) -> dict[str, Any]:
    findings = [_restore(Finding, d) for d in part["findings"]]
    return {
        "client": client, "session_key": skey, "session_id": part["session_id"] or skey,
        "project_dir": part["project_dir"], "project_key": _project_key(part["project_dir"], case_insensitive),
        "first_time": part["first_time"], "last_time": part["last_time"], "last_ns": part["last_ns"],
        "calls": part["calls"], "errors": part["errors"],
        # * Cle de motif calculee UNE fois par signalement : l'agregation, les groupes et le tableau par session la relisent.
        "findings": findings, "pattern_keys": [pattern_key(f) for f in findings], "shapes": shapes,
        "mcp_servers": {name: set(tools) for name, tools in part["mcp_servers"].items()},
        "call_index": {d["key"]: _restore(Call, d) for d in part["cited_calls"]},
        "savings_union": part["savings_union"], "tokens": part["tokens"],
    }


def _collect_sessions(store: EventStore, cfg: dict[str, Any], client: str | None, project: str | None,
                      since_ns: int | None, importer: Importer | None,
                      feedback: dict[str, dict[str, Any]] | None = None,
                      cache: bool = True) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Ligne de chaque session retenue. Fenetre sur le DERNIER evenement : une session longue encore active reste
    visible. Parties gardees par session (reports/derived_cache.py) : une session inchangee n'est pas rechargee, sauf
    avec `importer` (import d'usage des transcripts des sessions retenues, puis relecture)."""
    from agentwatch.reports import derived_cache as DC
    case_insensitive = bool(cfg.get("case_insensitive_paths", False))
    fb = feedback or {}
    skipped = {"client_filter": 0, "empty": 0, "out_of_window": 0, "project_filter": 0}

    def build(view: Any, parts: tuple[str, ...], c: str, skey: str) -> dict[str, Any]:
        if importer is not None:
            # * Import d'usage (transcripts) seulement pour les sessions retenues, puis relecture.
            importer(c, skey)
            view = load_session(store, c, skey, cfg)
        out: dict[str, Any] = {}
        if "trends" in parts:
            out["trends"] = _session_part(view, cfg, fb)
        if "shapes" in parts:
            out["shapes"] = session_shapes(view, cfg)
        return out

    rows = [_row(c, skey, values["trends"], values["shapes"], case_insensitive) for c, skey, _base, values in
            DC.collect(store, cfg, ("trends", "shapes"), build, client=client, project=project, since_ns=since_ns,
                       skipped=skipped, accept=lambda name, part: name != "trends" or _part_ok(part, fb),
                       keep=_stable_part, cache=cache and importer is None)]
    rows.sort(key=lambda r: r["last_ns"], reverse=True)
    return rows, skipped


# ---------------------------------------------------------------------------- agregation
def _aggregate_patterns(rows: list[dict[str, Any]], feedback: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    patterns: dict[str, dict[str, Any]] = {}
    for row in rows:
        for f, (key, label) in zip(row["findings"], row["pattern_keys"]):
            f.feedback = feedback.get(f.finding_id)
            p = patterns.setdefault(key, {
                "pattern_key": key, "label": label, "rule_id": f.rule_id, "kinds": set(),
                "sessions": {}, "examples": [],
                "active_findings": [], "rows": {}, "marks": [],
            })
            p["kinds"].add(f.kind)
            false_positive = bool(f.feedback and f.feedback.get("mark") == "false-positive")
            identity = (row["client"], row["session_key"])
            p["rows"][identity] = row
            if f.feedback:
                p["marks"].append((identity, f.feedback.get("mark")))
            sess = p["sessions"].setdefault(identity, {
                "session_id": row["session_id"], "client": row["client"], "project_dir": row["project_dir"],
                "project_key": row["project_key"], "last_time": row["last_time"], "findings": 0, "active": False})
            sess["findings"] += 1
            p["examples"].append({"session_id": row["session_id"], "session_key": row["session_key"], "client": row["client"],
                                  "project_dir": row["project_dir"], "last_time": row["last_time"], "finding_id": f.finding_id,
                                  "confidence": f.confidence, "title": f.title, "false_positive": false_positive,
                                  "replacement_status_counts": (f.replacement_analysis or {}).get("status_counts", {})})
            if false_positive:
                continue   # * un faux positif marque reste compte, mais ne porte ni confiance ni session active
            sess["active"] = True
            p["active_findings"].append((row["client"], row["session_key"], f))
    return patterns


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:6]


def _distinct_labels(patterns: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Deux motifs differents (cles distinctes) au meme libelle : empreinte courte de la cle ajoutee a chacun, pour
    qu'aucun tableau ne montre deux lignes qu'on ne peut pas distinguer. Rend {cle: suffixe ajoute}."""
    count = Counter(p["label"] for p in patterns.values())
    added: dict[str, str] = {}
    for key, p in patterns.items():
        if count[p["label"]] > 1:
            added[key] = f" [{_fingerprint(key)}]"
            p["label"] += added[key]
    return added


def _confidence_max(p: dict[str, Any]) -> str | None:
    counts = p["confidence_counts"]
    return max(counts, key=lambda c: _CONF_RANK.get(c, 0)) if counts else None


def _active_sessions(p: dict[str, Any], *, project_key: str | None = None, client: str | None = None) -> list[dict[str, Any]]:
    out = []
    for s in p["sessions"].values():
        if not s["active"]:
            continue
        if project_key is not None and s["project_key"] != project_key:
            continue
        if client is not None and s["client"] != client:
            continue
        out.append(s)
    return out


def _rank_key(p: dict[str, Any], sessions: int) -> tuple[int, int, int, int, int, int]:
    return (sessions, _CONF_RANK.get(_confidence_max(p) or "", 0), p["occurrences"], p["tokens_sum"] or 0, p["calls"], p["output_bytes_sum"] or 0)


def _pattern_row(p: dict[str, Any], sessions: list[dict[str, Any]], max_examples: int,
                 servers: dict[str, set[str]], *, project_key: str | None = None,
                 client: str | None = None) -> dict[str, Any]:
    local_rows = {key: r for key, r in p["rows"].items()
                  if (project_key is None or r["project_key"] == project_key) and (client is None or r["client"] == client)}
    entries = [(c, skey, f) for c, skey, f in p["active_findings"] if (c, skey) in local_rows]
    local_findings = [f for _, _, f in entries]
    # Les identifiants d'appel ne sont uniques qu'a l'interieur d'une session/client.
    unique = {(c, skey, key): local_rows[(c, skey)]["call_index"][key]
              for c, skey, f in entries for key in f.calls if key in local_rows[(c, skey)]["call_index"]}
    cost = observed_cost(unique.values())
    counts = Counter(f.confidence for f in local_findings)
    best: Finding | None = max(local_findings, key=lambda f: f.confidence_rank, default=None)
    proposal = best.proposal.get("text") if best and isinstance(best.proposal, dict) else None
    examples = sorted((e for e in p["examples"] if (e["client"], e["session_key"]) in local_rows),
                      key=lambda e: e["last_time"] or "", reverse=True)
    # ! Retours lus dans le motif (notes a l'agregation), plus en recalculant la cle de chaque signalement de chaque
    #   session pour chaque motif : c'etait quadratique (motifs x signalements), et repete pour chaque projet et client.
    feedback = Counter(mark for identity, mark in p["marks"] if identity in local_rows)
    row = {
        "pattern_key": p["pattern_key"], "label": p["label"], "rule_id": p["rule_id"], "kinds": sorted(p["kinds"]),
        "sessions": len(sessions), "projects": len({s["project_key"] for s in sessions}),
        "project_dirs": sorted({s["project_dir"] or UNKNOWN_PROJECT for s in sessions}),
        "clients": sorted({s["client"] for s in sessions}),
        "occurrences": len(examples), "calls": len(unique),
        "output_bytes_sum": cost["output_bytes_sum"], "output_bytes_known_for": cost["output_bytes_known_for"],
        "tokens_sum": cost_tokens(cost),
        "tokens_known_for": cost["tokens"].get("known_for", 0) if isinstance(cost["tokens"], dict) else 0,
        "cost_basis": "union_of_active_calls_scoped_by_client_session_and_pattern",
        "call_references": sum(len(f.calls) for f in local_findings),
        "cost_note": "Appels distincts dans ce motif ; les couts de motifs differents ne s'additionnent pas.",
        "confidence_max": _confidence_max({"confidence_counts": counts}), "confidence_counts": dict(counts),
        "feedback": dict(feedback), "proposal": proposal,
        "replacement_analysis_example": best.replacement_analysis if best else None,
        # * Somme des gains estimes des signalements actifs du motif (appels disjoints d'une session a l'autre).
        "savings": sum_estimates((f.savings for f in local_findings), "signalements actifs du motif"),
        "replacement_note": "Exemple lie a sa session ; preconditions non transferees aux autres sessions ; gains non additionnes.",
        "examples": examples[:max_examples], "examples_total": len(examples),
    }
    if p["pattern_key"].startswith("E|") and best is not None:
        # * Un serveur apparente observe ne prouve pas une capacite equivalente.
        ev = best.evidence or {}
        row["mcp_available_in_window"] = related_servers(str(ev.get("family") or ""), str(ev.get("target") or ""), servers)
    return row


def _group_rows(rows: list[dict[str, Any]], patterns: dict[str, dict[str, Any]], min_sessions: int, max_examples: int,
                by: str, servers: dict[str, set[str]]) -> list[dict[str, Any]]:
    """Resume par projet (`by="project_key"`) ou par client (`by="client"`), avec les motifs
    recurrents A L'INTERIEUR du groupe (seuil `min_sessions` applique au groupe)."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(r[by], []).append(r)
    out: list[dict[str, Any]] = []
    for gkey, members in groups.items():
        by_rule = _empty_by_rule()
        for r in members:
            for f in r["findings"]:
                by_rule[_rule_letter(f)] = by_rule.get(_rule_letter(f), 0) + 1
        recurring, single = [], 0
        for p in patterns.values():
            sessions = _active_sessions(p, **({"project_key": gkey} if by == "project_key" else {"client": gkey}))
            if not sessions:
                continue
            if len(sessions) >= min_sessions:
                scoped = _pattern_row(p, sessions, max_examples, servers,
                                      **({"project_key": gkey} if by == "project_key" else {"client": gkey}))
                recurring.append((_rank_key(scoped, len(sessions)), scoped))
            else:
                single += 1
        recurring.sort(key=lambda t: t[0], reverse=True)
        label = (members[0]["project_dir"] or UNKNOWN_PROJECT) if by == "project_key" else gkey
        tokens = [r["tokens"] for r in members if isinstance(r["tokens"], int)]
        out.append({
            ("project" if by == "project_key" else "client"): label,
            **({"project_key": gkey} if by == "project_key" else {}),
            "sessions": len(members), "clients": sorted({r["client"] for r in members}),
            "projects": len({r["project_key"] for r in members}),
            "calls": sum(r["calls"] for r in members), "errors": sum(r["errors"] for r in members),
            "tokens": sum(tokens) if tokens else None, "tokens_sessions": len(tokens),
            "findings": sum(len(r["findings"]) for r in members), "findings_by_rule": by_rule,
            "recurring": [row for _, row in recurring], "single_session_patterns": single,
            "last_time": max((r["last_time"] or "" for r in members), default=""),
        })
    out.sort(key=lambda g: (g["sessions"], g["calls"]), reverse=True)
    return out


def build_trends(store: EventStore, cfg: dict[str, Any], feedback: dict[str, dict[str, Any]], *, days: int = 7,
                 client: str | None = None, project: str | None = None, min_sessions: int = 2,
                 now_ns: int | None = None, importer: Importer | None = None) -> dict[str, Any]:
    """Analyse toutes les sessions de la fenetre et agrege leurs signalements par motif.

    `days <= 0` = toutes les sessions enregistrees. `min_sessions` = nombre de sessions
    distinctes (hors faux positifs) a partir duquel un motif est dit recurrent. `importer`
    (client, cle de session) est appele avant l'analyse de chaque session retenue (usage).
    """
    tcfg = _section(cfg, "trends")
    max_top = int(tcfg.get("max_top", 5))
    max_examples = int(tcfg.get("max_examples", 8))
    min_sessions = max(1, int(min_sessions))
    now_ns = now_ns if now_ns is not None else time.time_ns()
    since_ns = now_ns - int(days) * 86_400 * 1_000_000_000 if days > 0 else None
    rows, skipped = _collect_sessions(store, cfg, client, project, since_ns, importer, feedback)
    patterns = _aggregate_patterns(rows, feedback)
    suffixes = _distinct_labels(patterns)
    servers: dict[str, set[str]] = {}
    for r in rows:
        for name, tools in r["mcp_servers"].items():
            servers.setdefault(name, set()).update(tools)

    ranked: list[tuple[tuple[int, ...], dict[str, Any]]] = []
    single = false_only = 0
    for p in patterns.values():
        sessions = _active_sessions(p)
        if not sessions:
            false_only += 1
        elif len(sessions) >= min_sessions:
            scoped = _pattern_row(p, sessions, max_examples, servers)
            ranked.append((_rank_key(scoped, len(sessions)), scoped))
        else:
            single += 1
    ranked.sort(key=lambda t: t[0], reverse=True)
    recurring = [row for _, row in ranked]
    recurring_keys = {row["pattern_key"] for row in recurring}

    by_rule_total = _empty_by_rule()
    by_session: list[dict[str, Any]] = []
    for r in rows:
        by_rule = _empty_by_rule()
        shared: dict[str, str] = {}
        for f, (key, label) in zip(r["findings"], r["pattern_keys"]):
            letter = _rule_letter(f)
            by_rule[letter] = by_rule.get(letter, 0) + 1
            by_rule_total[letter] = by_rule_total.get(letter, 0) + 1
            if key in recurring_keys and not (f.feedback and f.feedback.get("mark") == "false-positive"):
                shared[key] = label + suffixes.get(key, "")
        by_session.append({
            "session_id": r["session_id"], "session_key": r["session_key"], "client": r["client"],
            "project_dir": r["project_dir"], "first_time": r["first_time"], "last_time": r["last_time"],
            "calls": r["calls"], "errors": r["errors"], "tokens": r["tokens"],
            "findings": len(r["findings"]), "findings_by_rule": by_rule,
            "recurring_patterns": len(shared), "recurring_labels": list(shared.values())[:3],
        })
    tokens_rows = [r["tokens"] for r in rows if isinstance(r["tokens"], int)]
    unions = [{"client": r["client"], "session_key": r["session_key"],
               **finding_cost_union(r["call_index"].values(), [f for f in r["findings"]
                                    if not (f.feedback and f.feedback.get("mark") == "false-positive")],
                                    savings_estimate=r["savings_union"])} for r in rows]
    active_calls = []
    for r in rows:
        keys = {key for f in r["findings"] if not (f.feedback and f.feedback.get("mark") == "false-positive") for key in f.calls}
        active_calls.extend(c for key, c in r["call_index"].items() if key in keys)
    # * Taches repetitives a outiller : motifs extraits des formes de session (reports/proposals.py), avec leur propre
    #   seuil de sessions (`proposals.min_sessions`, 3 par defaut).
    pcfg = proposal_settings(cfg)
    mined_min = max(1, int(pcfg["min_sessions"]))
    mined = mine_patterns((r["shapes"] for r in rows), mined_min, cfg)

    return {
        "trends_version": TRENDS_VERSION, "agentwatch_version": __version__,
        "config_warnings": config_warnings(cfg),
        "finding_cost_union": {"observed_cost": observed_cost(active_calls), "by_session": unions,
                               "savings_estimate": sum_estimates((r["savings_union"] for r in rows),
                                                                 "union par session, sessions disjointes"),
                               "basis": "union_of_active_calls_scoped_by_client_and_session",
                               "note": "Chaque appel est compte une fois ; couts des motifs et scenarios alternatifs non additionnables."},
        "window": {"days": days, "since": S.now_iso(since_ns / 1e9) if since_ns is not None else None,
                   "until": S.now_iso(now_ns / 1e9), "client": client, "project": project, "min_sessions": min_sessions},
        "sessions_analysed": len(rows), "sessions_skipped": skipped,
        "sessions_by_client": dict(Counter(r["client"] for r in rows)),
        "projects": len({r["project_key"] for r in rows}),
        "calls": sum(r["calls"] for r in rows), "errors": sum(r["errors"] for r in rows),
        "tokens": sum(tokens_rows) if tokens_rows else None, "tokens_sessions": len(tokens_rows),
        "findings": sum(len(r["findings"]) for r in rows), "findings_by_rule": by_rule_total,
        "mcp_servers_seen": {name: sorted(t for t in tools if t) for name, tools in sorted(servers.items())},
        "ranking_criteria": ["sessions distinctes", "confiance maximale (high > medium > low)", "occurrences",
                             "tokens mesures (transcripts ou rollouts importes)", "appels concernes", "octets de sortie observes"],
        "max_top": max_top,
        "recurring": recurring,
        "single_session_patterns": single, "false_positive_only_patterns": false_only,
        "by_project": _group_rows(rows, patterns, min_sessions, max_examples, "project_key", servers),
        "by_client": _group_rows(rows, patterns, min_sessions, max_examples, "client", servers),
        "by_session": by_session,
        "mined_patterns": mined,
        "mined": {"min_sessions": mined_min, "patterns": len(mined), "top": int(pcfg["top"]),
                  "sessions_with_errors": sum(1 for r in rows if r["shapes"].get("error"))},
    }


# ---------------------------------------------------------------------------- rendu
def _n(v: Any) -> str:
    return "inconnu" if v is None else str(v)


def _day(t: str | None) -> str:
    return (t or "?")[:10]


def _middle(s: str, limit: int) -> str:
    """Texte coupe au milieu : le debut et la fin restent."""
    if len(s) <= limit:
        return s
    tail = max(1, (limit - 3) // 3)
    return s[: max(1, limit - 3 - tail)] + "..." + s[-tail:]


def _cell(text: Any, limit: int = 90) -> str:
    """Cellule coupee a `limit` caracteres ; l'empreinte finale d'un libelle (` [a1b2c3]`) reste toujours visible."""
    s = str(text).replace("|", "\\|").replace("\n", " ")
    if len(s) <= limit:
        return s
    fp = _FP_SUFFIX.search(s)
    if fp is None:
        return s[:limit] + "..."
    return s[: max(1, limit - len(fp.group(0)))] + "..." + fp.group(0)


def _label_cells(rows: list[dict[str, Any]], limit: int = 90) -> list[str]:
    """Libelles des lignes d'un tableau de motifs ; deux motifs differents que la coupe rendrait identiques recoivent
    l'empreinte courte de leur cle."""
    cells = [_cell(r["label"], limit) for r in rows]
    keys: dict[str, set[str]] = {}
    for r, c in zip(rows, cells):
        keys.setdefault(c, set()).add(r["pattern_key"])
    return [c if len(keys[c]) == 1 or _FP_SUFFIX.search(c)
            else _cell(f"{r['label']} [{_fingerprint(r['pattern_key'])}]", limit) for r, c in zip(rows, cells)]


def _short_path(path: str, limit: int, partial: bool = False) -> str:
    """Chemin raccourci au milieu, par dossiers entiers : les premiers dossiers (au plus un tiers de la place) et les
    derniers, qui distinguent deux projets voisins (`C:\\Users\\nicol\\AppData\\...\\scratch-2026-12-02-efd48e`).
    `partial` : la place qui reste prend aussi la fin du dossier coupe (`...4b6c9f2f\\workspace`)."""
    if len(path) <= limit:
        return path
    sep = "\\" if path.count("\\") > path.count("/") else "/"
    parts = path.split(sep)
    head = parts[0]
    i = 1
    while i < len(parts) - 1 and len(head) + 1 + len(parts[i]) <= limit // 3:
        head += sep + parts[i]
        i += 1
    room = limit - len(head) - len(sep) * 2 - 3
    tail: list[str] = []
    for part in reversed(parts[i:]):
        if len(sep.join([part, *tail])) > room:
            break
        tail.insert(0, part)
    if not tail:
        return _middle(path, limit)
    kept = sep.join(tail)
    cut = parts[i:len(parts) - len(tail)]
    spare = room - len(kept)
    if partial and cut and spare >= 4:
        return f"{head}{sep}...{cut[-1][-spare:]}{sep}{kept}"
    return f"{head}{sep}...{sep}{kept}"


def _path_cells(paths: Any, limit: int) -> dict[str, str]:
    """{chemin: cellule} : chemin raccourci au milieu ; deux chemins differents qui donneraient la meme cellule prennent
    aussi la fin du dossier coupe, puis, s'ils se confondent encore, une empreinte courte du chemin."""
    full = sorted({str(p) for p in paths})
    cells = {p: _short_path(p.replace("\n", " "), limit) for p in full}
    for step in (1, 2):
        count = Counter(cells.values())
        for p in full:
            if count[cells[p]] > 1:
                cells[p] = (_short_path(p.replace("\n", " "), limit, partial=True) if step == 1
                            else f"{cells[p]} [{_fingerprint(p)}]")
    return {p: c.replace("|", "\\|") for p, c in cells.items()}


def _conf_cell(row: dict[str, Any]) -> str:
    if not row["confidence_max"]:
        return "-"
    detail = ", ".join(f"{n} {c}" for c, n in sorted(row["confidence_counts"].items(), key=lambda kv: -_CONF_RANK.get(kv[0], 0)))
    return f"{row['confidence_max']} ({detail})"


def _feedback_cell(fb: dict[str, int]) -> str:
    parts = []
    if fb.get("relevant"):
        parts.append(f"{fb['relevant']} pertinent(s)")
    if fb.get("false-positive"):
        parts.append(f"{fb['false-positive']} faux positif(s)")
    return ", ".join(parts) or "-"


def _savings_cell(est: dict[str, Any] | None) -> str:
    """Fourchette du gain estime en entree non mise en cache + sortie, ou "-" si rien n'est chiffre."""
    return token_range(est) or "-"


def _pattern_table(rows: list[dict[str, Any]], with_projects: bool = True) -> list[str]:
    head = ("| # | Motif | Regle | Sessions |" + (" Projets |" if with_projects else "")
            + " Clients | Occurrences | Appels | Tokens repartis par calcul | Gain estime (tokens, estimation) | Sortie (octets) | "
              "Confiance max | Retours |")
    sep = "|---|---|---|---|" + ("---|" if with_projects else "") + "---|---|---|---|---|---|---|---|"
    out = [head, sep]
    for i, (r, label) in enumerate(zip(rows, _label_cells(rows)), 1):
        out.append(f"| {i} | {label} | `{r['rule_id']}` | {r['sessions']} |" + (f" {r['projects']} |" if with_projects else "")
                   + f" {', '.join(r['clients'])} | {r['occurrences']} | {r['calls']} | {_n(r['tokens_sum'])} | "
                   f"{_savings_cell(r.get('savings'))} | {_n(r['output_bytes_sum'])} | "
                   f"{_conf_cell(r)} | {_feedback_cell(r['feedback'])} |")
    return out


def _mined_section(report: dict[str, Any]) -> list[str]:
    """Taches repetitives a outiller : motifs extraits entre sessions (suites d'appels, chaines MCP, commandes,
    consignes, delegations), classes par gain estime."""
    mined = report.get("mined") or {}
    patterns = report.get("mined_patterns") or []
    lines = ["## Taches repetitives a outiller (motifs extraits)", "",
             f"Motifs presents dans au moins {mined.get('min_sessions', '?')} sessions distinctes, classes par gain estime "
             "(milieu de la fourchette, entree non mise en cache + sortie), puis temps, sessions et occurrences. Estimations ; "
             "motifs non additionnables.", ""]
    return lines + pattern_lines(patterns[: int(mined.get("top") or 10)], int(report.get("max_top") or 5))


def render_trends_markdown(report: dict[str, Any]) -> str:
    w = report["window"]
    fb_rule = report["findings_by_rule"]
    by_client = ", ".join(f"{c} {n}" for c, n in sorted(report["sessions_by_client"].items())) or "aucune"
    window_txt = f"{w['days']} dernier(s) jour(s), depuis {w['since']}" if w["since"] else "toutes les sessions enregistrees"
    filters = f"client = {w['client'] or 'tous'} ; projet = {w['project'] or 'tous'}"
    rules_txt = ", ".join(f"{k} {fb_rule.get(k, 0)}" for k in RULE_LETTERS)
    tokens_txt = (f"{report['tokens']} tokens mesures sur {report['tokens_sessions']} session(s) (transcripts ou rollouts ; "
                  "sous-agents et entree lue en cache compris)"
                  if report.get("tokens") is not None else "tokens non mesures (agentwatch import-transcripts ou import-rollouts)")
    lines = ["# AgentWatch - gaspillages recurrents", "",
             f"- Fenetre : {window_txt} (jusqu'a {w['until']}) ; filtres : {filters}",
             f"- Sessions analysees : {report['sessions_analysed']} ({by_client}) sur {report['projects']} projet(s) ; "
             f"{report['calls']} appels ; {report['errors']} en erreur ; {tokens_txt} ; {report['findings']} signalement(s) ({rules_txt})",
             f"- Motif recurrent = meme motif signale dans au moins {w['min_sessions']} session(s) distincte(s) ; "
             f"{len(report['recurring'])} recurrent(s), {report['single_session_patterns']} vu(s) dans une seule session (non listes), "
             f"{report['false_positive_only_patterns']} marque(s) faux positif(s) partout",
             f"- Serveurs MCP observes dans la fenetre : {', '.join(report['mcp_servers_seen']) or 'aucun'}",
             f"- AgentWatch {report['agentwatch_version']} ; sessions ignorees : {report['sessions_skipped']}",
             ""]
    for warning in report.get("config_warnings", []):
        lines.extend(["Avertissement de configuration : " + warning, ""])
    union = report.get("finding_cost_union")
    if union:
        cost = union["observed_cost"]
        lines.extend([f"- Perimetre unique des signalements actifs : {cost['calls']} appels ; "
                      f"{_n(cost['output_bytes_sum'])} octets ({cost['output_bytes_known_for']} appels renseignes) ; "
                      f"{_n(cost_tokens(cost))} tokens repartis par calcul. {union['note']}"])
        if isinstance(union.get("savings_estimate"), dict) and union["savings_estimate"].get("estimates"):
            lines.append(f"- {range_text(union['savings_estimate'])} ; union des signalements actifs par session, "
                         "sessions additionnees")
        lines.append("")
    if report.get("collection_health"):
        lines.append("Sante de la collecte : " + " ; ".join(f"{h['client']} : {h['message']}" for h in report["collection_health"]))
        lines.append("")
    if report["sessions_analysed"] == 0:
        lines += ["Aucune session dans la fenetre : elargir avec `--days N` (0 = toutes) ou retirer les filtres.", ""]
        return "\n".join(lines)

    lines += ["## Top des gaspillages recurrents", "",
              "Classement : " + " > ".join(report["ranking_criteria"]) + ". Aucun score global ; un motif recurrent est un "
              "candidat, les contre-indications de chaque signalement restent valables.", ""]
    recurring = report["recurring"]
    if not recurring:
        lines += [f"Aucun motif ne revient dans {w['min_sessions']} sessions ou plus : rien ne justifie encore un script, une "
                  "skill, un outil MCP ou une regle de projet. Les signalements isoles restent visibles avec `agentwatch report --session <id>`.", ""]
    else:
        lines += _pattern_table(recurring)
        lines.append("")
        for i, r in enumerate(recurring[: report["max_top"]], 1):
            lines += [f"### {i}. {r['label']}", "",
                      f"- Regle `{r['rule_id']}` ({', '.join(r['kinds'])}) ; {r['sessions']} session(s) sur {report['sessions_analysed']} ; "
                      f"{r['projects']} projet(s) : " + ", ".join(f"`{p}`" for p in r["project_dirs"]) + f" ; client(s) : {', '.join(r['clients'])}"]
            if r["tokens_sum"] is not None:
                lines.append(f"- Cout attribue : {r['tokens_sum']} tokens sur {r['tokens_known_for']} appel(s) (transcripts ou rollouts) ; "
                             "parts calculees du cout observe, pas une economie demontrable")
            if (r.get("savings") or {}).get("estimates"):
                lines.append(f"- {range_text(r['savings'])} ; somme sur {r['savings']['estimates']} signalement(s), "
                             f"{r['savings']['known_for']} chiffre(s)")
            ex = [e for e in r["examples"] if not e["false_positive"]]
            if ex:
                lines.append("- Sessions les plus recentes : " + ", ".join(
                    f"`{e['session_id'][:12]}` ({_day(e['last_time'])}, {e['client']}, {e['confidence']})" for e in ex[:6])
                    + (f" ... ({r['examples_total']} signalements au total)" if r["examples_total"] > len(ex[:6]) else ""))
            if r.get("mcp_available_in_window"):
                lines.append("- Serveur(s) MCP apparente(s), equivalence a verifier : " + ", ".join(
                    f"`{m['server']}` ({m['basis']})" for m in r["mcp_available_in_window"]) + " observe(s) dans la fenetre")
            if r["proposal"]:
                lines.append(f"- Proposition (du signalement le plus sur) : {r['proposal']}")
            if r.get("replacement_analysis_example"):
                from agentwatch.reports.replacements import summary_lines
                lines.extend(summary_lines(r["replacement_analysis_example"]))
                lines.append(r["replacement_note"])
            lines.append("- Signalements a marquer (`agentwatch feedback --finding <id> --mark relevant|false-positive`) : "
                         + ", ".join(f"`{e['finding_id']}`" for e in r["examples"][:6]))
            lines.append("")

    lines += _mined_section(report)
    lines += ["## Par projet", "",
              "| Projet | Sessions | Clients | Appels | Erreurs | Tokens mesures | Signalements (" + "/".join(RULE_LETTERS) + ") | Motifs recurrents dans le projet | Derniere activite |",
              "|---|---|---|---|---|---|---|---|---|"]
    project_cells = _path_cells((g["project"] for g in report["by_project"]), 70)
    for g in report["by_project"]:
        br = g["findings_by_rule"]
        lines.append(f"| `{project_cells[str(g['project'])]}` | {g['sessions']} | {', '.join(g['clients'])} | {g['calls']} | {g['errors']} | {_n(g['tokens'])} | "
                     f"{g['findings']} ({'/'.join(str(br.get(k, 0)) for k in RULE_LETTERS)}) | {len(g['recurring'])} | {_day(g['last_time'])} |")
    lines.append("")
    for g in report["by_project"]:
        lines.append(f"### Projet `{g['project']}`")
        lines.append("")
        if g["sessions"] < w["min_sessions"]:
            lines.append(f"- {g['sessions']} session(s) dans la fenetre : la recurrence n'est pas mesurable (seuil {w['min_sessions']}) ; "
                         f"{g['single_session_patterns']} motif(s) vu(s) une fois, voir `agentwatch report`.")
        elif not g["recurring"]:
            lines.append(f"- Aucun motif recurrent dans ce projet ({g['single_session_patterns']} motif(s) vu(s) dans une seule session).")
        else:
            lines += _pattern_table(g["recurring"], with_projects=False)
        lines.append("")

    lines += ["## Par client", "",
              "| Client | Sessions | Projets | Appels | Erreurs | Tokens mesures | Signalements (" + "/".join(RULE_LETTERS) + ") | Motifs recurrents chez ce client |",
              "|---|---|---|---|---|---|---|---|"]
    for g in report["by_client"]:
        br = g["findings_by_rule"]
        lines.append(f"| {g['client']} | {g['sessions']} | {g['projects']} | {g['calls']} | {g['errors']} | {_n(g['tokens'])} | "
                     f"{g['findings']} ({'/'.join(str(br.get(k, 0)) for k in RULE_LETTERS)}) | {len(g['recurring'])} |")
    lines.append("")
    for g in report["by_client"]:
        if g["recurring"]:
            lines += [f"### Client {g['client']}", ""] + _pattern_table(g["recurring"]) + [""]

    lines += ["## Par session", "",
              "| Debut | Client | Projet | Session | Appels | Erreurs | Tokens | " + " | ".join(RULE_LETTERS) + " | Motifs recurrents |",
              "|" + "---|" * (8 + len(RULE_LETTERS))]
    session_cells = _path_cells((s["project_dir"] or UNKNOWN_PROJECT for s in report["by_session"]), 50)
    for s in report["by_session"]:
        br = s["findings_by_rule"]
        labels = " ; ".join(_cell(x, 50) for x in s["recurring_labels"])
        shared = f"{s['recurring_patterns']}" + (f" ({labels})" if labels else "")
        lines.append(f"| {_day(s['first_time'])} | {s['client']} | `{session_cells[str(s['project_dir'] or UNKNOWN_PROJECT)]}` | `{s['session_id'][:12]}` | "
                     f"{s['calls']} | {s['errors']} | {_n(s['tokens'])} | " + " | ".join(str(br.get(k, 0)) for k in RULE_LETTERS) + f" | {shared} |")
    lines += ["", "La colonne 'Motifs recurrents' compte les motifs de cette session qui reviennent ailleurs dans la fenetre ; "
              "le detail de chaque session : `agentwatch report --session <id>`.", ""]
    return "\n".join(lines)
