"""Configuration locale d'AgentWatch.

# * Un seul fichier JSON : <AGENTWATCH_HOME>/config.json. Les valeurs absentes
#   prennent les valeurs par defaut ci-dessous. Aucune valeur n'est lue depuis
#   l'environnement en dehors de AGENTWATCH_HOME (choix de confidentialite).
# * Module du chemin chaud : pas de pathlib ni de typing a l'import (cout de demarrage).
"""

from __future__ import annotations

import json
import os

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

DEFAULT_HOME_DIRNAME = ".agentwatch"
CONFIG_FILENAME = "config.json"

# * Valeurs par defaut, documentees dans docs/installation.md.
DEFAULTS: dict[str, Any] = {
    # --- collecte ---
    "max_stdin_bytes": 8 * 1024 * 1024,      # lecture bornee du payload de hook
    "max_event_bytes": 256 * 1024,           # taille max d'un evenement sanitise
    "max_command_chars": 2000,               # commande shell conservee (masquee)
    "max_error_chars": 400,                  # resume d'erreur conserve (masque)
    # * lignes de compte rendu ajoutees en fin de sortie par un post-traitement : retirees avant de prendre le diagnostic
    #   (None = motifs par defaut de `core.normalize.REPORT_TRAILER_PATTERNS`)
    "error_trailer_patterns": None,
    "max_result_paths": 200,                 # chemins retenus d'un resultat de recherche/listage
    "max_session_events": 20000,             # quota par session (verifie par echantillonnage)
    "max_diagnostics_files": 1000,           # borne du journal d'incidents
    "retention_days": 30,                    # applique par `agentwatch prune`
    "auto_compact_threshold": 200,           # a la lecture : fusion du spool en segment au-dela de N fichiers
    "mask_home_dir": True,                   # remplace le prefixe du dossier utilisateur par ~
    "store_tool_descriptions": False,        # description libre des appels : desactive par defaut
    "detailed_excerpts": False,              # extraits bornes de sortie : desactive par defaut
    "detailed_excerpt_chars": 240,
    # --- normalisation ---
    "case_insensitive_paths": os.name == "nt",
    # --- parametres MCP conserves en clair (les autres : cle + empreinte) ---
    "mcp_param_allowlist": [
        "path", "file_path", "filePath", "file", "files", "paths", "directory", "dir",
        "cwd", "pattern", "glob", "name", "id", "limit", "offset", "page", "cursor",
        "projectPath", "query",
    ],
    "mcp_param_value_max_chars": 300,
    # --- detecteurs (seuils configurables, voir docs/detectors.md) ---
    "detectors": {
        "redundant_reads": {"enabled": True, "window_calls": 60, "window_seconds": 900, "batch_min": 3},
        "error_loops": {"enabled": True, "min_failures": 3, "window_calls": 40, "window_seconds": 1800},
        "batchable": {"enabled": True, "min_group": 3, "max_gap_calls": 0, "same_response_gap_ms": 2000},
        "automation_candidates": {"enabled": True, "min_occurrences": 3, "min_pattern_len": 2,
                                  "max_pattern_len": 6, "max_calls": 2000},
        "tool_gap": {"enabled": True, "min_calls": 3, "strong_calls": 6},
        "repeated_guidance": {"enabled": True, "min_user_messages": 2, "min_instructions": 3, "min_chars": 80,
                              "max_findings": 10},
        # * G : politique choisie avant le rejeu, avec un budget fixe de retard.
        "repeated_calls": {"enabled": True, "min_calls": 3, "episode_gap_s": 1200, "min_avoidable_calls": 3,
                           "cooldowns_s": [10, 30, 60, 120, 300, 600], "min_tolerated_delay_s": 30,
                           "max_cooldown_s": 600, "rhythm_top": 15, "report_top": 15},
        # * H : usage des serveurs MCP (pagination en boucle, appels en serie, sorties trop grosses).
        "mcp_usage": {"enabled": True, "warn_tokens": 10000, "high_tokens": 25000, "min_pages": 3, "min_series": 3,
                      "min_serial_calls": 3, "min_serial_ms": 3000, "serial_ratio": 0.8, "overlap_tolerance_ms": 50},
    },
    # * Couche de rapport uniquement. Catalogue explicite local, aucune decouverte reseau.
    "replacements": {"enabled": True, "capabilities": [], "reaction_deadline_s": None,
                     "reaction_deadline_kind": "result_received", "response_latency_bound_s": None,
                     "scheduling_jitter_bound_s": None, "response_bound_includes_retries": None},
    # * `context` : section « Contexte » du rapport (debut de fenetre = N premieres reponses apres une compaction).
    # * `ranking` : ordre des signalements (recoverable = gain estime, confidence = solidite de la preuve).
    "report": {"max_top_findings": 3, "max_listed_per_rule": 15, "ranking": "recoverable",
               "context": {"recovery_responses": 8, "top_outputs": 10, "top_families": 12, "top_resources": 15},
               # * `exchanges` : section « Entre agents » (livraison lente = delai envoi -> entree chez le destinataire).
               "exchanges": {"top_routes": 12, "top_resources": 10, "top_chains": 3, "slow_delivery_seconds": 60,
                             "retained_min_correlation": 0.95, "retained_min_windows": 5},
               "tokens": {"top_outputs": 15, "max_rebuilds": 50},
               "mcp": {"slow_p95_ms": 30000, "slow_min_calls": 5, "min_errors": 3, "min_error_share": 0.1,
                       "heavy_definition_tokens": 2000, "max_used_share": 0.25, "max_advice": 50, "top_tools": 25},
               "timing": {"idle_gap_s": 60, "max_idle_gaps": 20, "longest_calls": 10, "top_tools": 10}},
    # --- vue multi-sessions (`agentwatch trends`) ---
    "trends": {"days": 7, "min_sessions": 2, "max_top": 5, "max_examples": 8},
    # --- taches repetitives a outiller (`agentwatch proposals`, page Repetitions) ---
    "proposals": {"min_sessions": 3, "max_len": 4, "max_sequences": 80, "max_chains": 40, "max_commands": 30,
                  "max_paragraphs": 30, "max_delegations": 20, "min_command_chars": 80, "guidance_min_chars": 80,
                  "long_text_chars": 4000, "similarity": 0.6, "dominance": 0.8, "max_patterns": 50, "top": 10},
    # --- sante de la collecte (panne silencieuse) : heure des evenements comparee a l'activite des clients ---
    "health": {"enabled": True, "silence_minutes": 30, "codex_sessions_dir": None, "codex_days": 30},
    # --- transcripts Claude Code : lecture passive et incrementale (collecteur, ou rattrapage avant les commandes) ---
    # * `days` : un transcript jamais vu n'est lu par le rattrapage des commandes que s'il a change dans ces N jours ;
    #   le collecteur (`agentwatch start`) lit tout l'historique.
    "transcripts": {"auto_import": True, "days": 7, "claude_projects_dir": None, "max_line_bytes": 64 * 1024 * 1024,
                    "request_idle_s": 600, "max_segments": 30, "index_save_s": 10, "hook_grace_s": 30,
                    "session_usage_s": 60},
    # --- rollouts Codex : lecture seule, incrementale, priorite d'arriere-plan ; jamais par le hook ---
    "rollouts": {"auto_import": True, "days": 7, "background_priority": True, "max_segments": 30, "max_bytes_per_run": 0},
    # --- collecteur continu (`agentwatch start`, `agentwatch collect`) ---
    "collector": {"sources": ["codex", "claude", "spool"], "idle_interval_s": 10, "pass_budget_s": 0.75,
                  "chunk_bytes": 16 * 1024 * 1024, "spool_idle_s": 300, "spool_max_files": 2000, "spool_check_s": 60,
                  "background_priority": True},
    # --- console (`agentwatch start`) : etat sous <home>/console, rien n'est ecrit dans les projets ---
    "console": {"live_window_s": 600, "settle_s": 2.0, "intervals_s": [2, 10, 30], "size_thresholds": [2000, 10000],
                "retry_base_s": 5, "retry_max_s": 600, "focus_s": 60, "analysis_event_limit": 50000},
}


def home_str(explicit: str | os.PathLike[str] | None = None) -> str:
    """Dossier de donnees en chaine (explicite > AGENTWATCH_HOME > ~/.agentwatch)."""
    if explicit:
        return os.path.expanduser(os.fspath(explicit))
    env = os.environ.get("AGENTWATCH_HOME")
    if env:
        return os.path.expanduser(env)
    return os.path.join(os.path.expanduser("~"), DEFAULT_HOME_DIRNAME)


def home_dir(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Meme chose sous forme de Path (cote analyse / CLI)."""
    from pathlib import Path as _Path
    return _Path(home_str(explicit))


# * Commandes conseillees a l'utilisateur (« lancer `agentwatch start` ») : copiees telles quelles, elles doivent viser
#   le MEME dossier de donnees que la commande en cours. `--home` donne a la ligne de commande est donc repris ;
#   AGENTWATCH_HOME, lui, vaut aussi pour la commande copiee.
_HINT: dict[str, str | None] = {"home": None}
_UNSAFE_WIN = ('"', "$", "`", "%", "!")


def set_hint_home(home: str | os.PathLike[str] | None) -> None:
    """Dossier donne par `--home` (None : dossier par defaut), repris dans les commandes conseillees."""
    _HINT["home"] = os.fspath(home) if home else None


def quote_arg(value: str) -> str | None:
    """Argument pret a copier dans le terminal de cette plateforme ; None si aucune ecriture ne convient a la fois a
    cmd, PowerShell et Git Bash (`$`, `%`, accent grave, guillemet, point d'exclamation dans le chemin)."""
    if os.name != "nt":
        import shlex
        return shlex.quote(value)
    if any(c in value for c in _UNSAFE_WIN):
        return None
    if value.endswith("\\"):
        value += "\\"           # * `"C:\"` : la barre finale echapperait le guillemet
    return f'"{value}"'


def command(rest: str) -> str:
    """Commande AgentWatch a conseiller : `agentwatch [--home <dossier>] <rest>` (`python -m agentwatch` quand la commande
    en cours a ete lancee ainsi, sans installation)."""
    import sys
    argv0 = (sys.argv[0] if sys.argv else "") or ""
    head, tail = os.path.split(os.path.abspath(argv0)) if argv0 else ("", "")
    prog = "python -m agentwatch" if tail == "__main__.py" and os.path.basename(head) == "agentwatch" else "agentwatch"
    home = _HINT["home"]
    if not home:
        return f"{prog} {rest}"
    quoted = quote_arg(home)
    if quoted is None:
        return f"{prog} --home <dossier> {rest} (dossier : {home}, a citer selon votre terminal)"
    return f"{prog} --home {quoted} {rest}"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(home: str | os.PathLike[str]) -> dict[str, Any]:
    """Charge config.json fusionne avec DEFAULTS. Un fichier invalide est ignore
    (avec un avertissement dans la config retournee) pour ne jamais bloquer un hook."""
    path = os.path.join(os.fspath(home), CONFIG_FILENAME)
    cfg = json.loads(json.dumps(DEFAULTS))  # copie profonde sans dependance
    cfg["_config_path"] = path
    cfg["_config_warnings"] = []
    if not os.path.isfile(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            raise ValueError("config.json doit contenir un objet JSON")
        cfg = _deep_merge(cfg, raw)
        # * Ancienne cle de premier niveau : reprise tant que la nouvelle (console.analysis_event_limit) n'est pas
        #   ecrite dans le fichier ; sinon la valeur par defaut de `console` la masquerait.
        legacy = raw.get("console_analysis_event_limit")
        user_console = raw.get("console") if isinstance(raw.get("console"), dict) else {}
        if legacy is not None and "analysis_event_limit" not in user_console and isinstance(cfg.get("console"), dict):
            cfg["console"]["analysis_event_limit"] = legacy
    except (OSError, ValueError) as exc:  # ! Ne jamais lever depuis un hook
        cfg["_config_warnings"].append(f"config.json ignore : {type(exc).__name__}: {exc}")
    cfg["_config_warnings"] = config_warnings(cfg)
    return cfg


def config_warnings(cfg: dict[str, Any]) -> list[str]:
    """Avertissements aussi pour les configurations fournies directement aux rapports."""
    warnings = list(cfg.get("_config_warnings") or [])
    detectors = cfg.get("detectors")
    d = detectors.get("repeated_calls") if isinstance(detectors, dict) else None
    d = d if isinstance(d, dict) else {}
    if "tolerated_delay_ratio" in d:
        message = ("detectors.repeated_calls.tolerated_delay_ratio est ignore : "
                   f"budget fixe applique = {fixed_delay_budget(d):g} s (min_tolerated_delay_s) ; "
                   "politique fixed_configuration_before_replay, independante de l'issue de la trace. "
                   "Ce budget concerne le lancement des consultations, pas la reception du resultat.")
        if message not in warnings:
            warnings.append(message)
    return warnings


def fixed_delay_budget(d: dict[str, Any]) -> float:
    """Budget de lancement fixe de G, utilisable sans importer l'analyseur dans un hook."""
    import math

    budget = d.get("min_tolerated_delay_s", 30)
    return float(budget) if type(budget) in (int, float) and math.isfinite(budget) and budget >= 0 else 30.0


def write_default_config(home: str | os.PathLike[str]) -> str:
    """Ecrit un config.json par defaut s'il n'existe pas et retourne son chemin."""
    home_s = os.fspath(home)
    path = os.path.join(home_s, CONFIG_FILENAME)
    if not os.path.exists(path):
        os.makedirs(home_s, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(DEFAULTS, indent=2, ensure_ascii=False) + "\n")
    return path
