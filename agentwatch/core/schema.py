"""Schema versionne de l'evenement commun.

# * Ce module est importe par le chemin chaud (hook) : uniquement des constantes
#   et des fonctions legeres, pas de dataclass ni de validation lourde.
# * Toute donnee absente reste None ("unknown"), jamais 0 ni "success" implicite.
"""

from __future__ import annotations

import os
import time
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

from agentwatch import SCHEMA_VERSION

# --- Phases d'un evenement (cycle de vie d'un appel ou d'une session) ---
PHASE_START = "start"                  # debut d'appel d'outil
PHASE_END = "end"                      # fin d'appel (le statut vient du contenu)
PHASE_FAILURE = "failure"              # echec signale par le client
PHASE_INTERRUPT = "interrupt"          # interruption (humaine ou client)
PHASE_OBSERVATION = "observation"      # mesure complementaire (telemetrie, import)
PHASE_USAGE = "usage"                  # usage en tokens de la session (import : transcript, JSONL) ; jamais un appel
PHASE_MESSAGE = "message"              # message ou contexte injecte (import de rollout) : role, longueur, empreintes ; jamais le texte
PHASE_ACTIVITY = "activity"            # fait de session sans appel ni message (import de rollout) : reglages, raisonnement
#                                        (tailles), activite d'un sous-agent, element temps reel ; type, identifiants, tailles
PHASE_SESSION_START = "session_start"
PHASE_SESSION_END = "session_end"
PHASE_TURN_START = "turn_start"
PHASE_TURN_END = "turn_end"
PHASE_COMPACT_START = "compact_start"
PHASE_COMPACT_END = "compact_end"
PHASE_SUBAGENT_START = "subagent_start"
PHASE_SUBAGENT_STOP = "subagent_stop"
PHASE_UNKNOWN = "unknown"
# * Inventaire du contexte importe des journaux natifs (definitions d'outils MCP, instructions de serveurs) :
#   un marqueur, jamais un appel ; le detail est dans session_meta["inventory"].
PHASE_CONTEXT_INVENTORY = "context_inventory"

# --- Statuts d'un appel ---
STATUS_SUCCESS = "success"
STATUS_ERROR = "error"
STATUS_DENIED = "denied"
STATUS_INTERRUPTED = "interrupted"
STATUS_TIMEOUT = "timeout"
STATUS_UNKNOWN = "unknown"

# --- Categories normalisees d'outils ---
CAT_READ = "read"
CAT_SEARCH = "search"
CAT_LIST = "list"
CAT_EDIT = "edit"
CAT_WRITE = "write"
CAT_SHELL = "shell"
CAT_MCP = "mcp"
CAT_AGENT = "agent"
CAT_WEB = "web"
CAT_OTHER = "other"
CAT_UNKNOWN = "unknown"

# --- Sources d'evenement ---
SOURCE_HOOK = "hook"
SOURCE_REPLAY = "replay"
SOURCE_IMPORT = "import"

FINGERPRINT_METHOD_HMAC = "hmac-sha256"
# * 1.1 ajoute `content_fingerprint` (empreinte du contenu principal, normalise). Les
#   evenements 1.0 restent lisibles : le champ vaut simplement None.
COMPATIBLE_SCHEMA_VERSIONS = ("1.0", "1.1")

# * Ordre des cles du document : lisible en JSON, stable pour les tests.
EVENT_FIELDS: tuple[str, ...] = (
    "schema_version", "event_id", "source", "client", "client_version", "model",
    "session_id", "turn_id", "agent_id", "agent_type", "call_id",
    "phase", "hook_event_name", "event_time", "received_time", "received_time_ns",
    "tool_name", "tool_category", "mcp_server", "mcp_tool",
    "project_dir", "cwd", "target", "target_kind", "params",
    "input_fingerprint", "result_fingerprint", "content_fingerprint",
    "status", "exit_code", "error_signature", "error_summary",
    "output_size_bytes", "output_size_source", "output_truncated",
    "duration_ms", "duration_source",
    "resource_state", "result_paths", "usage",
    "session_meta", "warnings", "evidence",
)


def dates_activity(phase: Any, meta: Any, usage: Any = None) -> bool:
    """Le marqueur date-t-il une activite de la session (debut, fin, fenetre de jours, couloirs) ?
    `meta` : `session_meta` d'un evenement ou meta d'un marqueur ; `usage` : celui de l'evenement (a defaut, `meta`).

    # * Non pour les reglages de fil appliques par le client (Codex `thread_settings_applied`, marqueur `activity` de
    #   sorte `settings`) : constate le 2026-12-11, 25 rollouts sur 251 finissent par une telle ligne ecrite plus d'une
    #   heure apres leur derniere ligne reelle (jusqu'a 1 226 h ; 5 fils la meme minute du 2026-11-26), sans tour, appel
    #   ni releve de tokens. Le marqueur reste dans la vue, a son heure (reglages, modele, export) ; il ne deplace
    #   simplement ni le debut ni la fin. Dans un tour, d'autres evenements l'entourent : rien ne change.
    # * Non plus pour le total d'un fil Codex (usage de portee `thread`) : un bilan du fichier, date de la derniere ligne
    #   lue, pas une action. Un store construit avant ce correctif l'a date de la ligne de reglages tardive (fichier
    #   inchange depuis : jamais relu) ; ailleurs, les evenements de cette derniere ligne datent deja la fin (ecart
    #   mesure : 1 ms sur 11 sessions, l'heure de la ligne contre celle de l'action qu'elle rapporte).
    """
    if phase == PHASE_ACTIVITY:
        return not (isinstance(meta, dict) and meta.get("kind") == "settings")
    if phase == PHASE_USAGE:
        u = usage if usage is not None else (meta.get("usage") if isinstance(meta, dict) else None)
        return not (isinstance(u, dict) and u.get("scope") == "thread" and u.get("source") == "codex:rollout")
    return True


def new_event_id() -> str:
    """Identifiant aleatoire (32 hex). Pas d'import uuid pour limiter le cout de demarrage."""
    return os.urandom(16).hex()


# * Texte des dernieres secondes formatees (strftime + gmtime : 9 us, l'essentiel du cout d'un horodatage). Borne.
_SECOND_TEXT: dict[int, str] = {}


def iso_ns(ns: int) -> str:
    """Horodatage UTC ISO 8601 a la milliseconde (tronquee) d'une heure en nanosecondes, calcule en entiers.
    # ! Jamais par ns / 1e9 : le flottant arrondi faisait ecrire la milliseconde precedente une fois sur deux
    #   (constate : .736Z dans `sessions` pour .737Z dans le transcript)."""
    secs, rem = divmod(int(ns), 1_000_000_000)
    text = _SECOND_TEXT.get(secs)
    if text is None:
        if len(_SECOND_TEXT) >= 64:
            _SECOND_TEXT.clear()
        text = _SECOND_TEXT[secs] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(secs))
    return f"{text}.{rem // 1_000_000:03d}Z"


def now_iso(t: float | None = None) -> str:
    """Horodatage UTC ISO 8601 a la milliseconde : maintenant, ou `t` en secondes (time.time()). Une heure connue en
    nanosecondes passe par `iso_ns`. `t` est ramene a la microseconde la plus proche (la precision d'un flottant
    aujourd'hui), puis formate en entiers : 1764000000.737 donne .737, jamais .736."""
    if t is None:
        return iso_ns(time.time_ns())
    return iso_ns(round(t * 1_000_000) * 1000)


def empty_event() -> dict[str, Any]:
    """Evenement vide : toutes les valeurs a None/vides, jamais de defaut trompeur."""
    ev: dict[str, Any] = {k: None for k in EVENT_FIELDS}
    ev["schema_version"] = SCHEMA_VERSION
    ev["event_id"] = new_event_id()
    ev["source"] = SOURCE_HOOK
    ns = time.time_ns()                 # * une seule lecture de l'horloge : received_time et received_time_ns d'accord
    ev["received_time"] = iso_ns(ns)
    ev["received_time_ns"] = ns
    ev["params"] = {}
    ev["warnings"] = []
    ev["evidence"] = {}
    return ev


def validate_event(ev: Any) -> list[str]:
    """Validation structurelle minimale (cote analyse). Retourne la liste des problemes."""
    problems: list[str] = []
    if not isinstance(ev, dict):
        return ["event is not an object"]
    for key in ("schema_version", "event_id", "client", "phase", "received_time"):
        if not ev.get(key):
            problems.append(f"missing {key}")
    if ev.get("schema_version") not in COMPATIBLE_SCHEMA_VERSIONS:
        problems.append(f"schema_version {ev.get('schema_version')!r} not in {COMPATIBLE_SCHEMA_VERSIONS}")
    if ev.get("params") is not None and not isinstance(ev.get("params"), dict):
        problems.append("params must be an object")
    return problems
