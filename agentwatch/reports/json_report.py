"""Export JSON detaille d'une session analysee."""

from __future__ import annotations

from dataclasses import asdict, fields
from typing import Any

from agentwatch import SCHEMA_VERSION, __version__
from agentwatch.config import config_warnings
from agentwatch.core.correlate import SessionView
from agentwatch.detectors.base import RANKING_CRITERIA, RANKINGS, Finding, finding_cost_union, rank_findings
from agentwatch.reports.agents_tree import agent_tree
from agentwatch.reports.labels import agent_labels, provenance
from agentwatch.reports.mcp_report import mcp_section
from agentwatch.reports.savings import attach_savings, estimate_union
from agentwatch.reports.timing import session_timing
from agentwatch.reports.tokens import token_breakdown

# * 1.2 ajoute les sections `timing` (ou part le temps) et `agent_tree` (agents imbriques) ; rien n'est retire.
REPORT_VERSION = "1.2"


def ranking_of(cfg: dict[str, Any]) -> str:
    """Classement des signalements (`report.ranking`) : `recoverable` (defaut, gain estime d'abord) ou `confidence`."""
    value = (cfg.get("report") or {}).get("ranking", "recoverable")
    return value if value in RANKINGS else "recoverable"


def build_report(view: SessionView, stats: dict[str, Any], coverage: list[dict[str, Any]],
                 findings: list[Finding], cfg: dict[str, Any], feedback: dict[str, dict[str, Any]],
                 install_meta: dict[str, Any] | None, *, copy_findings: bool = True) -> dict[str, Any]:
    """Rapport classique. copy_findings=False emprunte les conteneurs seulement
    pour un encodage partage immediat ; le rapport retourne ne doit pas etre mute.
    """
    # * Gain estime de chaque signalement (contrat A1), calcule avant le classement qui peut s'en servir.
    attach_savings(view, findings, cfg)
    ranking = ranking_of(cfg)
    ranked = rank_findings(findings, by=ranking)
    from agentwatch.reports.replacements import attach_replacements
    graph = attach_replacements(view, ranked, cfg)
    for f in ranked:
        f.feedback = feedback.get(f.finding_id)
    active = [f for f in ranked if not (f.feedback and f.feedback.get("mark") == "false-positive")]
    max_top = int(cfg.get("report", {}).get("max_top_findings", 3))
    # * Seuls les signalements de confiance moyenne ou haute peuvent etre des "opportunites" :
    #   on ne remplit pas la tete du rapport avec des candidats a faible confiance.
    top = [f for f in ranked if f.confidence_rank >= 2 and not (f.feedback and f.feedback.get("mark") == "false-positive")][:max_top]
    low_only = bool(ranked) and not top
    collection = view.collection
    agents = [asdict(a) for a in view.agent_infos]
    observed_version = next((m.meta.get("cli_version") for m in view.markers
                             if m.phase in ("session_start", "subagent_start") and m.meta.get("cli_version")), None)
    if collection == "transcript":
        observed_version = observed_version or view.client_version_seen
    if view.model and collection == "rollout":
        model_source = "rollout Codex : turn_context / thread_settings du fil principal"
    elif view.model and collection == "transcript":
        model_source = "transcript Claude Code : modele des reponses du fil principal"
    elif view.model:
        model_source = "hook input (SessionStart / events)"
    elif collection == "rollout":
        model_source = "non observe : aucun turn_context avec modele dans les rollouts lus"
    elif collection == "transcript":
        model_source = "non observe : aucune reponse avec modele dans les transcripts lus"
    elif not any(m.phase == "session_start" for m in view.markers):
        model_source = "non observe : aucun SessionStart enregistre, hooks installes apres le debut de la session"
    else:
        model_source = "non observe : le client ne transmet pas le modele du fil principal aux hooks"
    return {
        "report_version": REPORT_VERSION,
        "agentwatch_version": __version__,
        "schema_version": SCHEMA_VERSION,
        "config_warnings": config_warnings(cfg),
        "session": {
            "client": view.client, "session_id": view.session_id, "model": view.model,
            "model_source": model_source,
            "provenance": provenance(collection, view.origins, view.client),
            "project_dir": view.project_dir, "first_time": view.first_time, "last_time": view.last_time,
            "turns": view.turns, "context_epochs": view.epochs, "agents": view.agents,
            "schema_versions_seen": view.schema_versions,
            "client_version_at_configure": (install_meta or {}).get("client_version"),
            "client_version_observed": observed_version,
            "warnings": view.warnings,
        },
        "ranking": ranking,
        "ranking_criteria": RANKING_CRITERIA[ranking],
        "agent_labels": agent_labels(view.agents, agents),
        "top_findings": [f.finding_id for f in top],
        "max_listed_per_rule": int(cfg.get("report", {}).get("max_listed_per_rule", 15)),
        "repetitions_top": int(cfg.get("detectors", {}).get("repeated_calls", {}).get("report_top", 15)),
        "findings": [f.to_dict() if copy_findings else {field.name: getattr(f, field.name) for field in fields(f)} for f in ranked],
        "finding_cost_union": finding_cost_union(view.calls, active, savings_estimate=estimate_union(view, active, cfg)),
        "observed_dependency_graph": graph,
        "no_issue_statement": (None if top else
                               (f"Aucune opportunite demontree : {len(ranked)} signalement(s) a faible confiance seulement, listes ci-dessous."
                                if low_only else "Aucun probleme demontre dans les donnees couvertes.")),
        "stats": stats,
        "coverage": coverage,
        "agents": agents,
        # * Tokens de la session (contrat A1) : mesure, part calculee et estimations, chacune dite comme telle.
        "tokens": token_breakdown(view, cfg),
        # * Ou part le temps (contrat A1) : budget exclusif par couloir, concurrence, appels longs, latence du modele.
        "timing": session_timing(view, cfg),
        # * Agent principal et sous-agents imbriques, avec tokens, duree, appels, modele et base du lien.
        "agent_tree": agent_tree(view, cfg),
        # * Serveurs MCP de la session (contrat A1) : lignes fusionnables, classement, conseils et gains estimes.
        "mcp": mcp_section(view, cfg),
        "calls": [c.summary() | {"key": c.key, "warnings": c.warnings, "context_epoch": c.context_epoch,
                                  "target_key": c.target_key, "params": c.params, "usage": c.usage,
                                  "start_ns": c.start_ns, "end_ns": c.end_ns, "model_observed": c.model_observed}
                  for c in view.calls],
        "markers": [{"phase": m.phase, "time": m.time, "ns": m.ns, "agent_id": m.agent_id, "model": m.model, "meta": m.meta}
                    for m in view.markers],
    }
