"""Huit detecteurs deterministes, independants et configurables.

Chaque module expose `detect(view, cfg) -> list[Finding]` et les constantes RULE_ID / RULE_VERSION.
"""

from __future__ import annotations

from typing import Any

from agentwatch.core.correlate import SessionView
from agentwatch.detectors.base import Finding
from agentwatch.detectors.repeated_calls import POLLING_KINDS

_REGISTRY = ("redundant_reads", "error_loops", "batchable", "automation_candidates", "tool_gap", "repeated_guidance",
             "repeated_calls", "mcp_usage")


def run_detectors(view: SessionView, cfg: dict[str, Any], only: list[str] | None = None) -> list[Finding]:
    import importlib

    findings: list[Finding] = []
    dcfg = cfg.get("detectors", {})
    for name in _REGISTRY:
        if only and name not in only:
            continue
        if not dcfg.get(name, {}).get("enabled", True):
            continue
        module = importlib.import_module(f"agentwatch.detectors.{name}")
        findings.extend(module.detect(view, cfg))
    return merge_polled_reads(findings)


# * Relectures (A) et sondage (G) d'une meme cible : G decrit le sondage entier (cadence, attente bloquante), A le
#   decoupe en paires ou grappes de relectures. Un signalement A dont TOUS les appels appartiennent a un sondage signale
#   par G est fusionne dans celui-ci (trace dans `evidence.merged_findings`) : un seul constat, pas plusieurs.
#   Sortes de sondage : `repeated_calls.POLLING_KINDS` (une seule definition, partagee avec le rapport MCP).
# * `repeated_run` : un script d'etat relance a l'identique (`python check.py`) est aussi un sondage.
_READ_KINDS = {"repeated_read", "repeated_read_cross_tool", "repeated_read_batch", "repeated_run"}


def merge_polled_reads(findings: list[Finding]) -> list[Finding]:
    polls = [f for f in findings if f.rule_id == "G.repeated_calls" and f.kind in POLLING_KINDS]
    if not polls:
        return findings
    members = [(g, set(g.calls)) for g in polls]
    out: list[Finding] = []
    for f in findings:
        host = None
        if f.rule_id == "A.redundant_reads" and f.kind in _READ_KINDS and f.calls:
            keys = set(f.calls)
            host = next((g for g, calls in members if keys <= calls), None)
        if host is None:
            out.append(f)
            continue
        host.evidence.setdefault("merged_findings", []).append(
            {"finding_id": f.finding_id, "rule_id": f.rule_id, "kind": f.kind, "calls": len(f.calls)})
    for g in polls:
        merged = g.evidence.get("merged_findings") or []
        note = (f" {len(merged)} signalement(s) de relecture (A) portant sur ces memes appels sont fusionnes ici : "
                "c'est le meme sondage.")
        if merged and note not in g.explanation:
            g.explanation += note
    return out
