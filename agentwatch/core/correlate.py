"""Correlation des evenements en appels d'outil (cote analyse).

# * Un debut, une fin et une mesure complementaire portant le meme identifiant
#   d'appel decrivent UN appel. Deux appels au contenu identique mais aux
#   identifiants differents restent DEUX appels.
# * L'absence d'evenement final laisse le statut a "open" : ce n'est pas un echec.
# * Les evenements hors ordre sont tries par horodatage de reception ; les
#   doublons d'evenement (import repete) sont elimines par event_id.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentwatch.core import normalize as N
from agentwatch.core import schema as S
from agentwatch.core.usage import as_count

STATUS_OPEN = "open"
DURATION_RECONSTRUCTED = "reconstructed_between_hooks"
# * Appel lu dans un rollout Codex : debut et fin sont des horodatages ecrits par Codex, aucun hook n'intervient.
DURATION_RECONSTRUCTED_ROLLOUT = "reconstructed_between_rollout_timestamps"
RECONSTRUCTED_SOURCES = (DURATION_RECONSTRUCTED, DURATION_RECONSTRUCTED_ROLLOUT)
ORIGIN_HOOK = "hook"
ORIGIN_ROLLOUT = "codex:rollout"
ORIGIN_TRANSCRIPT = "claude:transcript"
# * Imports dont l'horodatage est celui de l'action (ligne du rollout ou du transcript), pas celui de l'import.
REAL_TIME_ORIGINS = (ORIGIN_ROLLOUT, ORIGIN_TRANSCRIPT)
MODEL_OBSERVED = "observed"
MODEL_AGENT = "agent"
MODEL_SESSION_FALLBACK = "session_fallback"

# * Parametres exclus de la cle de comparaison (volatils ou deja portes par la cible).
_VOLATILE_PARAMS = {"command", "shell_heads", "shell_kind", "shell_paths", "timeout", "timeout_ms",
                    "run_in_background", "description", "yield_time_ms", "max_output_tokens",
                    "old_chars", "new_chars", "content_chars", "patch_chars", "_input_type", "_dropped"}
_PHASE_ORDER = {S.PHASE_START: 0, S.PHASE_END: 1, S.PHASE_FAILURE: 1, S.PHASE_OBSERVATION: 2}


@dataclass
class Call:
    key: str
    client: str
    session_id: str | None
    seq: int = 0
    turn_id: str | None = None
    turn_index: int | None = None
    agent_id: str | None = None
    agent_type: str | None = None
    context_epoch: int = 0
    call_id: str | None = None
    tool_name: str | None = None
    category: str = S.CAT_UNKNOWN
    mcp_server: str | None = None
    mcp_tool: str | None = None
    target: str | None = None
    target_kind: str | None = None
    target_key: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    params_key: str = "{}"
    shell_kind: str | None = None
    input_fingerprint: str | None = None
    result_fingerprint: str | None = None
    resource_revision: str | None = None
    result_paths: list[str] | None = None
    status: str = STATUS_OPEN
    exit_code: int | None = None
    error_signature: str | None = None
    error_summary: str | None = None
    output_size_bytes: int | None = None
    output_size_source: str | None = None
    output_truncated: bool | None = None
    duration_ms: int | None = None
    duration_source: str | None = None
    start_ns: int | None = None
    end_ns: int | None = None
    start_time: str | None = None
    end_time: str | None = None
    cwd: str | None = None
    project_dir: str | None = None
    model: str | None = None
    event_ids: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] | None = None
    content_fingerprint: str | None = None
    # * Unite de travail (core/intent.py) : operation normalisee independante de l'outil.
    op: str = "unknown"
    op_target: str | None = None
    op_params: dict[str, Any] = field(default_factory=dict)
    op_key: str = ""
    op_source: str = "tool"
    ambiguous: bool = False
    has_start: bool = False
    has_end: bool = False
    # * D'ou viennent les evenements de l'appel : "hook", "codex:rollout" ou un autre import. Jamais suppose.
    origin: str | None = None
    # * Modele ecrit sur les evenements de l'appel ; `model` peut ensuite etre complete par celui de l'agent ou de la
    #   session : `model_basis` le dit (observed | agent | session_fallback | None).
    model_observed: str | None = None
    model_basis: str | None = None

    @property
    def order_ns(self) -> int:
        return self.start_ns if self.start_ns is not None else (self.end_ns or 0)

    @property
    def agent_key(self) -> str:
        return self.agent_id or "main"

    @property
    def is_write_like(self) -> bool:
        if self.category in (S.CAT_EDIT, S.CAT_WRITE):
            return True
        return self.category == S.CAT_SHELL and self.shell_kind == "write"

    @property
    def is_read_like(self) -> bool:
        if self.category in (S.CAT_READ, S.CAT_SEARCH, S.CAT_LIST):
            return True
        return self.category == S.CAT_SHELL and self.shell_kind == "read"

    @property
    def unknown_effect(self) -> bool:
        """Appel dont l'effet sur l'etat n'est pas connu (shell run/unknown, MCP, agent, autre)."""
        if self.category == S.CAT_SHELL:
            return self.shell_kind not in ("read", "write")
        return self.category in (S.CAT_MCP, S.CAT_AGENT, S.CAT_UNKNOWN, S.CAT_OTHER)

    @property
    def label(self) -> str | None:
        """Cible AFFICHEE. Un appel MCP a pour cible son outil (`mcp:linear/get_issue`) : sans ses parametres en
        clair, dix fiches differentes se lisent comme une seule ligne. Seuls les parametres deja gardes en clair a
        l'ingestion (liste `mcp_param_allowlist`) sont montres ; les valeurs en empreinte ne le sont jamais.

        # ! Affichage seulement : les regroupements comparent `params_key`, qui distinguait deja ces appels.
        """
        if self.target_kind != "mcp" or not isinstance(self.target, str):
            return self.target
        shown = [f"{k}={str(v)[:60]}" for k, v in self.params.items()
                 if not k.startswith("_") and isinstance(v, (str, int, float)) and not isinstance(v, bool)
                 and k not in _VOLATILE_PARAMS][:3]
        return f"{self.target} {' '.join(shown)}" if shown else self.target

    def summary(self) -> dict[str, Any]:
        return {
            "seq": self.seq, "call_id": self.call_id, "tool": self.tool_name, "category": self.category,
            "op": self.op, "op_target": self.op_target, "label": self.label, "exit_code": self.exit_code,
            "origin": self.origin, "model": self.model, "model_basis": self.model_basis,
            "target": self.target, "status": self.status, "start_time": self.start_time,
            "end_time": self.end_time, "agent": self.agent_key, "turn_index": self.turn_index,
            "duration_ms": self.duration_ms, "duration_source": self.duration_source,
            "output_size_bytes": self.output_size_bytes, "error_signature": self.error_signature,
        }


@dataclass
class Marker:
    phase: str
    ns: int
    time: str | None
    agent_id: str | None
    meta: dict[str, Any] = field(default_factory=dict)
    # * False : `ns` est l'heure d'un import, pas celle de l'activite decrite (ancien import de transcript, total de
    #   session) ; un tel marqueur ne se place pas dans le temps (tranches, chronologies).
    timed: bool = True
    # * Modele ecrit sur l'evenement (requete d'un releve par reponse, fil d'un total) : jamais celui de la session.
    model: str | None = None


@dataclass
class AgentInfo:
    """Un agent (sous-agent ou agent interne) observe dans la session."""
    agent_id: str
    agent_type: str | None
    classification: str            # subagent | stop_only | calls_only
    classification_note: str
    start_time: str | None
    stop_time: str | None
    calls: int
    resumes: int
    parent_call_key: str | None
    parent_call_seq: int | None
    # exact:tool_response.agentId | exact:collab_receivers | exact:workflow_run | exact:task_name | temporal_containment
    # | ambiguous | None
    link_basis: str | None
    model: str | None
    client_duration_ms: int | None
    usage: dict[str, Any] | None
    # * Ce qui suit vient des faits deja recueillis (rollouts Codex surtout) ; "inconnu" reste None, jamais devine.
    nickname: str | None = None
    agent_path: str | None = None
    parent_agent_id: str | None = None     # "main" ou identifiant du fil parent
    parent_basis: str | None = None
    depth: int | None = None
    stops: int = 0
    last_stop_time: str | None = None
    last_call_time: str | None = None
    end_state: str = "not_observed"        # stopped | resumed_after_stop | not_observed
    model_basis: str | None = None
    usage_basis: str | None = None
    origin: str | None = None
    # * Premiere et derniere activite observee de l'agent (debut, appels, marqueurs, arret), en ns.
    first_ns: int | None = None
    last_ns: int | None = None


@dataclass
class SessionView:
    client: str
    session_id: str | None
    calls: list[Call] = field(default_factory=list)
    markers: list[Marker] = field(default_factory=list)
    agent_infos: list[AgentInfo] = field(default_factory=list)
    model: str | None = None
    project_dir: str | None = None
    warnings: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    first_ns: int | None = None
    last_ns: int | None = None
    first_time: str | None = None
    last_time: str | None = None
    turns: int = 0
    epochs: int = 1
    agents: list[str] = field(default_factory=list)
    hook_ms_samples: list[float] = field(default_factory=list)
    schema_versions: list[str] = field(default_factory=list)
    # * Analyses partagees entre detecteurs et rapport (ex. repetitions du detecteur G), calculees une fois. Memo de
    #   valeurs derivees : hors egalite et hors repr, une analyse qui le remplit ne modifie pas la vue observee.
    cache: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    # * Agents dont les horodatages ne sont pas ceux des actions (rollout reecrit d'un bloc) : durees, intervalles
    #   et cadences n'ont pas de sens pour eux.
    timing_unreliable_agents: list[str] = field(default_factory=list)
    # * Nombre d'evenements par origine ("hook", "codex:rollout", autre import) : la provenance affichee en depend.
    origins: dict[str, int] = field(default_factory=dict)
    # * Version du client ecrite dans les lignes des transcripts Claude Code (la plus recente lue), sinon None.
    client_version_seen: str | None = None
    # * Tranche de temps [debut, fin[ en ns d'une vue restreinte (`timeslice.slice_view`), None pour une session entiere :
    #   les durees se coupent a ses bornes (un appel qui deborde de la tranche n'y compte que pour sa partie interieure).
    window: tuple[int | None, int | None] | None = None

    @property
    def collection(self) -> str:
        """hooks | rollout | transcript | mixed | unknown : d'ou viennent les appels de la session."""
        tool = {c.origin for c in self.calls if c.origin}
        if not tool:
            tool = {o for o in self.origins if o in (ORIGIN_HOOK, ORIGIN_ROLLOUT, ORIGIN_TRANSCRIPT)}
        if tool == {ORIGIN_ROLLOUT}:
            return "rollout"
        if tool == {ORIGIN_TRANSCRIPT}:
            return "transcript"
        if tool == {ORIGIN_HOOK}:
            return "hooks"
        return "mixed" if len(tool) > 1 else "unknown"


def event_origin(ev: dict[str, Any]) -> str:
    """Origine d'un evenement : hook du client, rollout Codex, ou autre import (transcript, usage)."""
    if ev.get("source") == S.SOURCE_IMPORT:
        return str((ev.get("evidence") or {}).get("import_source") or "import")
    return ORIGIN_HOOK


def _sort_key(ev: dict[str, Any]) -> tuple[int, int]:
    ns = ev.get("received_time_ns")
    if not isinstance(ns, int):
        ns = 0
    return ns, _PHASE_ORDER.get(ev.get("phase") or "", 1)


def _params_key(params: dict[str, Any] | None) -> str:
    if not params:
        return "{}"
    kept = {k: v for k, v in params.items() if k not in _VOLATILE_PARAMS and not N.is_timing_param(k, v)}
    return N.canonical_json(kept)


def _target_key(ev: dict[str, Any], cfg: dict[str, Any]) -> str | None:
    target = ev.get("target")
    if not isinstance(target, str):
        return None
    kind = ev.get("target_kind")
    if kind == "path":
        key = N.path_key(target, bool(cfg.get("case_insensitive_paths", False))) or target
        if not N._is_abs(target) and not target.startswith("~"):
            key = f"{(ev.get('project_dir') or '')}::{key}"
        return f"path:{key}"
    if kind == "command":
        return f"cmd:{ev.get('cwd') or ''}::{target}"
    return f"{kind or 'x'}:{target}"


def _iso_ns(text: Any) -> int | None:
    """Horodatage ISO 8601 (avec ou sans Z) -> ns UTC ; None s'il est illisible."""
    if not isinstance(text, str) or not text:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1_000_000) * 1000


def _time_text(ev: dict[str, Any], ns: int) -> str | None:
    """Heure ISO d'un evenement, recalculee en entiers depuis `received_time_ns` (`ns`, 0 s'il n'est pas un entier) ;
    le texte stocke seulement sans heure en nanosecondes.

    # ! Constate le 2026-12-12 : la milliseconde n'etait corrigee que pour les evenements importes de nouveau. Un store
    #   ecrit avant gardait des textes d'une milliseconde en avance une fois sur deux (ns / 1e9 en flottant : 696 des
    #   1 436 evenements Codex d'un store migre), et un store mele montrait les deux. Rien n'est reecrit : ni les
    #   evenements stockes, ni leurs identifiants, ni l'ordre (deja pris sur les nanosecondes).
    """
    return S.iso_ns(ns) if ns > 0 else ev.get("received_time")


def _real_time(ev: dict[str, Any], origin: str) -> bool:
    """L'horodatage de reception est-il celui de l'activite ? Oui pour les hooks et les imports qui datent chaque ligne
    (rollout Codex, transcript Claude) ; non pour un import qui date du moment de l'import."""
    return ev.get("source") != S.SOURCE_IMPORT or origin in REAL_TIME_ORIGINS


def _is_inherited(ev: dict[str, Any]) -> bool:
    """Evenement rejoue depuis l'historique du fil parent dans le rollout d'un enfant fourche (contrat C7)."""
    return (ev.get("evidence") or {}).get("inherited_from_parent") is True


def build_session(events: list[dict[str, Any]], cfg: dict[str, Any]) -> SessionView:
    """Construit la vue de session (appels correles + marqueurs) a partir d'evenements bruts."""
    client = next((e.get("client") for e in events if isinstance(e, dict) and e.get("client")), None) or "unknown"
    view = SessionView(client=str(client), session_id=None)
    counts = {"events": 0, "duplicate_events": 0, "invalid_events": 0, "orphan_ends": 0,
              "duplicate_phases": 0, "open_calls": 0, "heuristic_pairs": 0, "unmapped_events": 0, "inherited_events": 0}
    seen_ids: set[str] = set()
    valid: list[dict[str, Any]] = []
    for ev in events:
        problems = S.validate_event(ev)
        if problems:
            counts["invalid_events"] += 1
            view.warnings.append("evenement invalide ignore : " + "; ".join(problems[:2]))
            continue
        eid = ev["event_id"]
        if eid in seen_ids:
            counts["duplicate_events"] += 1
            continue
        seen_ids.add(eid)
        if _is_inherited(ev):
            # * Historique du parent recopie dans un enfant fourche : deja compte dans le fil parent.
            counts["inherited_events"] += 1
            continue
        valid.append(ev)
        sv = ev.get("schema_version")
        if sv and sv not in view.schema_versions:
            view.schema_versions.append(sv)
    valid.sort(key=_sort_key)
    counts["events"] = len(valid)

    calls_by_key: dict[str, Call] = {}
    open_by_agent: dict[str, list[Call]] = {}
    turn_index = 0
    turn_ids: dict[str, int] = {}
    main_turns = 0      # * tours du fil principal : ceux des sous-agents (fils Codex) ne sont pas des tours de session
    # * Epoque de contexte PAR AGENT : la compaction d'un sous-agent, ou le debut du fil d'un sous-agent Codex
    #   (son propre session_meta), ne vident pas le contexte du fil principal.
    epochs: dict[str, int] = {}
    started: set[str] = set()
    agents: dict[str, None] = {}
    first_ev: dict[str, Any] | None = None      # * evenements du debut et de la fin : leur heure en texte a la fin
    last_ev: dict[str, Any] | None = None

    for ev in valid:
        phase: str = ev.get("phase") or S.PHASE_UNKNOWN
        raw_ns = ev.get("received_time_ns")
        ns: int = raw_ns if isinstance(raw_ns, int) else 0
        if view.session_id is None and ev.get("session_id"):
            view.session_id = ev["session_id"]
        origin = event_origin(ev)
        view.origins[origin] = view.origins.get(origin, 0) + 1
        if origin == ORIGIN_TRANSCRIPT and isinstance(ev.get("client_version"), str) and ev["client_version"]:
            view.client_version_seen = ev["client_version"]
        timed = _real_time(ev, origin)
        # * Un import date du moment de l'import ne deplace ni le debut ni la fin de la session. Les evenements lus dans
        #   un rollout Codex ou un transcript Claude portent l'heure reelle de l'action ou de la ligne. Des reglages de
        #   fil appliques apres coup (`S.dates_activity`) ne datent aucune activite.
        if timed and S.dates_activity(phase, ev.get("session_meta"), ev.get("usage")):
            first_ns, last_ns = view.first_ns, view.last_ns
            if first_ns is None or ns < first_ns:
                view.first_ns, first_ev = ns, ev
            if last_ns is None or ns > last_ns:
                view.last_ns, last_ev = ns, ev
        if ev.get("model") and not view.model:
            view.model = ev["model"]
        if ev.get("project_dir") and not view.project_dir:
            view.project_dir = ev["project_dir"]
        hm = (ev.get("evidence") or {}).get("hook_ms")
        if isinstance(hm, (int, float)):
            view.hook_ms_samples.append(float(hm))
        agent = ev.get("agent_id") or "main"
        agents.setdefault(agent, None)
        tid = ev.get("turn_id")
        if isinstance(tid, str) and tid not in turn_ids:
            turn_index += 1
            turn_ids[tid] = turn_index
            main_turns += agent == "main"

        if phase in (S.PHASE_START, S.PHASE_END, S.PHASE_FAILURE, S.PHASE_OBSERVATION):
            _apply_tool_event(ev, phase, ns, agent, epochs.get(agent, 0),
                              turn_ids.get(tid) if isinstance(tid, str) else turn_index or None,
                              calls_by_key, open_by_agent, counts, cfg)
            continue

        meta = dict(ev.get("session_meta") or {})
        # * `source` : fichier, ligne et octet de la ligne du rollout qui a produit le marqueur (import Codex).
        meta.update({k: v for k, v in (ev.get("evidence") or {}).items() if k in ("prompt_chars", "stop_hook_active", "source", "source_identity")})
        if phase == S.PHASE_USAGE and isinstance(ev.get("usage"), dict):
            meta["usage"] = ev["usage"]   # * usage de session (import) : un marqueur, jamais un appel
        if phase == S.PHASE_MESSAGE:
            # * Tour et client du message, quel que soit le client (detecteur F) : champs de l'evenement si la meta
            #   ne les porte pas deja.
            if isinstance(tid, str):
                meta.setdefault("turn_id", tid)
            if ev.get("client"):
                meta.setdefault("client", ev["client"])
        m_ns, m_time = ns, _time_text(ev, ns)
        if not timed:
            # * Import date du moment de l'import : l'heure de l'activite, si l'evenement la donne, place le marqueur.
            act = _iso_ns(ev.get("event_time"))
            if act is not None:
                m_ns, m_time, timed = act, ev.get("event_time"), True
        view.markers.append(Marker(phase=phase, ns=m_ns, time=m_time, agent_id=ev.get("agent_id"), meta=meta, timed=timed,
                                   model=ev.get("model") or None))
        if phase == S.PHASE_SESSION_START:
            if agent in started:
                epochs[agent] = epochs.get(agent, 0) + 1   # ? reprise / clear / compact : le contexte de CET agent a change
            started.add(agent)
            model = (ev.get("session_meta") or {}).get("model")
            if model and agent == "main":
                view.model = model
            elif model and not view.model:
                view.model = model
        elif phase == S.PHASE_COMPACT_END:
            epochs[agent] = epochs.get(agent, 0) + 1
        elif phase == S.PHASE_TURN_START and not isinstance(tid, str):
            turn_index += 1
            main_turns += agent == "main"
        elif phase == S.PHASE_INTERRUPT:
            for c in open_by_agent.get(agent, []):
                c.warnings.append("interrupt observed while call open (status left open)")
        elif phase == S.PHASE_UNKNOWN:
            counts["unmapped_events"] += 1

    if first_ev is not None and last_ev is not None:
        view.first_time = _time_text(first_ev, view.first_ns or 0)
        view.last_time = _time_text(last_ev, view.last_ns or 0)
    calls = sorted(calls_by_key.values(), key=lambda c: (c.order_ns, c.seq))
    for i, c in enumerate(calls):
        c.seq = i
        if c.status == STATUS_OPEN:
            counts["open_calls"] += 1
        if c.duration_ms is None and c.start_ns is not None and c.end_ns is not None:
            c.duration_ms = max(0, (c.end_ns - c.start_ns) // 1_000_000)
            c.duration_source = DURATION_RECONSTRUCTED_ROLLOUT if c.origin == ORIGIN_ROLLOUT else DURATION_RECONSTRUCTED
        c.model_observed = c.model
        c.model_basis = MODEL_OBSERVED if c.model else None
    view.calls = calls
    # * Un marqueur importe replace a l'heure de son activite (event_time) quitte l'ordre de lecture : tri stable.
    view.markers.sort(key=lambda m: m.ns)
    view.counts = counts
    view.turns = main_turns
    view.epochs = epochs.get("main", 0) + 1     # * epoques du fil principal (celles des sous-agents : par appel)
    view.agents = list(agents)
    if counts["inherited_events"]:
        view.warnings.append(f"{counts['inherited_events']} evenement(s) herite(s) du fil parent (historique recopie dans un "
                             "enfant fourche) exclus : deja comptes dans le fil parent")
    view.timing_unreliable_agents = _timing_unreliable(calls, view.markers)
    if view.timing_unreliable_agents:
        view.warnings.append(f"horodatages non fiables pour {len(view.timing_unreliable_agents)} agent(s) : tout leur fil "
                             "tient en moins de 2 s (rollout reecrit d'un bloc) ; durees, intervalles et cadences ignores pour eux")
    view.agent_infos = _build_agents(view)
    _fill_models(view)
    from agentwatch.core.intent import attach_intents  # import tardif : intent depend de Call
    attach_intents(calls, cfg)
    return view


def _fill_models(view: SessionView) -> None:
    """Modele d'un appel sans modele observe : celui de son agent s'il est connu, sinon celui de la session, et la base
    le dit. Les ventilations par modele ne retiennent que `model_observed` ou le modele connu de l'agent."""
    agent_model = {a.agent_id: a.model for a in view.agent_infos if a.model}
    for c in view.calls:
        if c.model:
            continue
        known = agent_model.get(c.agent_id) if c.agent_id else None
        if known:
            c.model, c.model_basis = known, MODEL_AGENT
        elif view.model:
            c.model, c.model_basis = view.model, MODEL_SESSION_FALLBACK


UNRELIABLE_MIN_CALLS = 3
UNRELIABLE_SPAN_NS = 2_000_000_000


def _timing_unreliable(calls: list[Call], markers: list[Marker]) -> list[str]:
    """Agents dont tout le fil (appels ET marqueurs : debut, tours, messages) tient en moins de 2 s avec au moins
    3 appels : aucun modele ne repond si vite, les horodatages ne sont pas ceux des actions.

    # * Constate le 2026-09-19 : 190 rollouts Codex de juin a aout ont toutes leurs lignes a la meme milliseconde
    #   (reecrits d'un bloc par Codex, sans releve de tokens) : 117 fils de 8 sessions, 3 509 appels.
    """
    span: dict[str, list[int]] = {}
    count: dict[str, int] = {}
    for agent, ns, is_call in ([(c.agent_key, c.order_ns, True) for c in calls]
                               + [(m.agent_id or "main", m.ns, False) for m in markers
                                  if m.timed and S.dates_activity(m.phase, m.meta)]):
        if not ns:
            continue
        s = span.setdefault(agent, [ns, ns])
        s[0], s[1] = min(s[0], ns), max(s[1], ns)
        if is_call:
            count[agent] = count.get(agent, 0) + 1
    return sorted(a for a, (lo, hi) in span.items() if count.get(a, 0) >= UNRELIABLE_MIN_CALLS and hi - lo < UNRELIABLE_SPAN_NS)


def _agent_slots(view: SessionView) -> dict[str, dict[str, Any]]:
    """Faits par agent : debuts et arrets (marqueurs), appels, premiere et derniere activite observees."""
    ids: dict[str, dict[str, Any]] = {}

    def slot(aid: str) -> dict[str, Any]:
        return ids.setdefault(aid, {"type": None, "start": None, "stop": None, "start_ns": None, "stop_ns": None,
                                    "calls": [], "activity": []})

    for m in view.markers:
        # * L'arret d'un sous-agent Codex est ecrit dans le fil de son PARENT (element SubAgentActivity) : l'agent
        #   concerne est dans les metadonnees du marqueur, pas dans son emetteur. Claude Code porte les deux, egaux.
        aid_m = (m.meta.get("agent_id") or m.agent_id) if m.phase == S.PHASE_SUBAGENT_STOP else m.agent_id
        if m.phase in (S.PHASE_SUBAGENT_START, S.PHASE_SUBAGENT_STOP) and aid_m:
            s = slot(str(aid_m))
            s["type"] = s["type"] or m.meta.get("agent_type")
            run = _workflow_run(m.meta.get("agent_transcript_path"))
            if run and not s.get("workflow_run_id"):
                s["workflow_run_id"] = run
            if m.phase == S.PHASE_SUBAGENT_START:
                for k in ("agent_nickname", "agent_path", "parent_thread_id", "depth"):
                    if s.get(k) is None and m.meta.get(k) is not None:
                        s[k] = m.meta.get(k)
                s["origin"] = s.get("origin") or (ORIGIN_ROLLOUT if m.meta.get("thread_source") or m.meta.get("parent_thread_id")
                                                   else None)
                # * Un agent repris re-emet SubagentStart : on garde le premier debut et on compte.
                s["starts"] = s.get("starts", 0) + 1
                s["last_start_ns"] = max(s.get("last_start_ns") or 0, m.ns)
                if s["start_ns"] is None or m.ns < s["start_ns"]:
                    s["start"], s["start_ns"] = m.time, m.ns
            else:
                s["stops"] = s.get("stops", 0) + 1
                if s["stop_ns"] is None or m.ns > s["stop_ns"]:
                    s["stop"], s["stop_ns"] = m.time, m.ns
    for c in view.calls:
        if c.agent_id:
            s = slot(c.agent_id)
            s["type"] = s["type"] or c.agent_type
            s["calls"].append(c)
    for m in view.markers:
        # * Autres marqueurs d'un agent observe (messages, releves par requete, tours) : son activite, pas un agent de plus.
        if (m.agent_id and m.timed and m.ns and m.phase not in (S.PHASE_SUBAGENT_START, S.PHASE_SUBAGENT_STOP)
                and S.dates_activity(m.phase, m.meta)):
            s = ids.get(str(m.agent_id))
            if s is not None:
                s["activity"].append(m.ns)
    for s in ids.values():
        call_ns = [n for c in s["calls"] for n in (c.start_ns, c.end_ns) if n]
        stamps = [n for n in (s["start_ns"], s["stop_ns"], *call_ns, *s["activity"]) if n]
        s["first_ns"], s["last_ns"] = (min(stamps), max(stamps)) if stamps else (None, None)
        # * Inclusion dans l'appel lanceur : debut, arret et appels seulement (les releves de l'agent peuvent deborder).
        core = [n for n in (s["start_ns"], s["stop_ns"], *[c.order_ns for c in s["calls"]]) if n]
        s["core_first_ns"], s["core_last_ns"] = (min(core), max(core)) if core else (None, None)
    return ids


def _workflow_run(path: Any) -> str | None:
    """Execution de workflow d'un sous-agent Claude Code : dossier `subagents/workflows/<runId>/` de son transcript."""
    parts = path.replace("\\", "/").split("/") if isinstance(path, str) else []
    for i in range(1, len(parts) - 2):
        if parts[i] == "workflows" and parts[i - 1] == "subagents" and parts[i + 1]:
            return parts[i + 1]
    return None


def _exact_spawners(spawners: list[Call],
                    slots: dict[str, dict[str, Any]] | None = None) -> dict[str, tuple[Call, str]]:
    """Agent -> (appel lanceur, base) quand le lien est ecrit : agentId de la reponse Agent (Claude Code) ou fils
    destinataires de l'appel spawn_agent (element CollabAgentToolCall, Codex) ; avec les faits par agent (`slots`),
    execution de workflow (runId de la reponse Workflow = dossier du transcript du sous-agent, Claude Code) ou chemin
    rendu par spawn_agent (`task_name` = `agent_path` du fil, Codex).

    # ! Constate le 2026-12-11 : 304 des 305 sous-agents de 430e9532 (workflows) et tous les fils lances par
    #   spawn_agent de 01a1577d et 01a0c67a restaient sans appel lanceur, ces deux liens ecrits n'etant pas lus.
    """
    exact: dict[str, tuple[Call, str]] = {}
    runs: dict[str, Call] = {}
    paths: dict[str, list[Call]] = {}
    for c in spawners:
        aid = c.evidence.get("spawned_agent_id")
        if isinstance(aid, str) and aid:
            exact.setdefault(aid, (c, "exact:tool_response.agentId"))
        receivers = c.evidence.get("collab_receivers")
        for rid in receivers if isinstance(receivers, list) else []:
            if isinstance(rid, str) and rid:
                exact.setdefault(rid, (c, "exact:collab_receivers"))
        run = c.evidence.get("workflow_run_id")
        if isinstance(run, str) and run:
            runs.setdefault(run, c)
        path = c.evidence.get("spawned_agent_path")
        if isinstance(path, str) and path:
            paths.setdefault(path, []).append(c)
    for aid, s in (slots or {}).items():
        if aid in exact:
            continue
        if s.get("workflow_run_id") in runs:
            exact[aid] = (runs[s["workflow_run_id"]], "exact:workflow_run")
        elif s.get("agent_path") in paths:
            # * Meme chemin relance plus tard : le dernier appel lance avant le debut de l'agent.
            cands = sorted(paths[s["agent_path"]], key=lambda c: c.order_ns)
            first = s.get("core_first_ns") or s.get("first_ns")
            before = [c for c in cands if first and c.order_ns and c.order_ns <= first]
            exact[aid] = ((before or cands)[-1 if before else 0], "exact:task_name")
    return exact


def _temporal_parent(aid: str, s: dict[str, Any], candidates: list[Call]) -> tuple[Call | None, str | None]:
    """Repli : unique appel lanceur (d'un AUTRE agent) dont la duree contient toute l'activite de l'agent."""
    first_ns, last_ns = s["core_first_ns"], s["core_last_ns"]
    if not first_ns:
        return None, None
    cands = [c for c in candidates if c.agent_key != aid and c.start_ns and c.start_ns <= first_ns
             and (c.end_ns is None or (last_ns or first_ns) <= c.end_ns)]
    if len(cands) > 1:
        # * Lanceurs imbriques (un sous-agent qui lance un sous-agent) : l'appel d'un AUTRE agent contenu dans un
        #   candidat est plus interieur que lui. Deux appels paralleles d'un meme agent restent ambigus.
        inner = [c for c in cands if not any(o.agent_key != c.agent_key and o.start_ns >= c.start_ns
                                             and (c.end_ns is None or (o.end_ns is not None and o.end_ns <= c.end_ns))
                                             for o in cands)]
        cands = inner if len(inner) == 1 else cands
    if len(cands) == 1:
        basis = "temporal_containment (heuristique)"
        if s["type"] and cands[0].params.get("subagent_type") not in (None, s["type"]):
            basis += " ; type different de subagent_type"
        return cands[0], basis
    if len(cands) > 1:
        return None, f"ambiguous ({len(cands)} appels Agent candidats, aucun lien retenu)"
    return None, None


AGENT_USAGE_LAST_REQUEST = "reponse de l'outil Agent : derniere requete seulement"


def _transcript_agent_totals(view: SessionView) -> dict[str, dict[str, Any]]:
    """Totaux par sous-agent ecrits par l'import des transcripts Claude (marqueur de portee "session", cle `agents`
    dans l'usage ou dans les metadonnees). Un total recalcule pour une tranche ("sliced") n'en porte pas."""
    out: dict[str, dict[str, Any]] = {}
    for m in view.markers:
        u = m.meta.get("usage") if m.phase == S.PHASE_USAGE else None
        if not isinstance(u, dict) or u.get("scope") != "session" or u.get("sliced"):
            continue
        agents = u.get("agents") if isinstance(u.get("agents"), dict) else m.meta.get("agents")
        for aid, entry in (agents.items() if isinstance(agents, dict) else ()):
            key = str(aid)
            if isinstance(entry, dict) and (key not in out or as_count(entry.get("requests")) > as_count(out[key].get("requests"))):
                out[key] = entry | {"source": entry.get("source") or u.get("source")}
    return out


def _agent_usage(tu: dict[str, Any] | None, tr: dict[str, Any] | None,
                 parent: Call | None) -> tuple[dict[str, Any] | None, str | None]:
    """Tokens d'un sous-agent, du plus complet au moins complet : totaux du fil (rollout Codex), totaux du transcript
    du sous-agent (Claude), puis l'usage de la reponse de l'outil Agent, qui ne decrit que la DERNIERE requete.

    # ! Jamais l'allocation par appel (portee "call") de l'appel lanceur : c'est une part des tokens du parent, pas
    #   ceux de l'agent (corrige : elle masquait les totaux du fil).
    """
    if tu is not None:
        return ({"source": tu.get("source"), "scope": "thread", "requests": tu.get("requests"),
                 "input_tokens": tu.get("input_tokens"), "cached_input_tokens": tu.get("cached_input_tokens"),
                 "output_tokens": tu.get("output_tokens"), "reasoning_output_tokens": tu.get("reasoning_output_tokens"),
                 "total_tokens": tu.get("total_tokens"), "windows": tu.get("windows")},
                "releves token_usage_record du fil (rollout), sommes")
    if tr is not None:
        totals = tr.get("totals") if isinstance(tr.get("totals"), dict) else tr
        usage = {k: totals.get(k) for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
                                             "cache_read_tokens", "cache_creation_tokens", "total_tokens") if k in totals}
        return ({"source": tr.get("source"), "scope": "agent_transcript", "requests": tr.get("requests"), **usage},
                "totaux du transcript du sous-agent")
    pu = parent.usage if parent else None
    if isinstance(pu, dict) and pu.get("scope") == "agent":
        return pu, AGENT_USAGE_LAST_REQUEST
    return None, None


def _build_agents(view: SessionView) -> list[AgentInfo]:
    """Resume par agent et lien avec l'appel Agent qui l'a lance.

    # * Lien exact quand la reponse de l'outil Agent porte l'identifiant du sous-agent (observe sur Claude Code
    #   2.1.270), ou quand l'appel spawn_agent de Codex nomme son fil destinataire. Sinon, inclusion temporelle dans
    #   un unique appel Agent : heuristique, signalee comme telle. Plusieurs candidats : ambigu, aucun lien invente.
    # * Les lanceurs viennent de TOUS les agents (sous-agent qui lance un sous-agent) ; un appel deja lie exactement
    #   a un agent n'est pas candidat pour un autre.
    """
    ids = _agent_slots(view)
    # * Usage par fil releve dans les rollouts Codex (marqueur de portee "thread") : le plus complet de chaque fil.
    thread_usage: dict[str, dict[str, Any]] = {}
    for m in view.markers:
        u = m.meta.get("usage") if m.phase == S.PHASE_USAGE else None
        if isinstance(u, dict) and u.get("scope") == "thread" and u.get("agent_id"):
            aid_u = str(u["agent_id"])
            if aid_u not in thread_usage or as_count(u.get("requests")) > as_count(thread_usage[aid_u].get("requests")):
                thread_usage[aid_u] = u
    transcript_usage = _transcript_agent_totals(view)
    spawners = [c for c in view.calls if c.category == S.CAT_AGENT]
    # * Appel Workflow (Claude Code) : lanceur des sous-agents de son execution, par lien exact seulement.
    runs = [c for c in view.calls if c.category != S.CAT_AGENT and c.evidence.get("workflow_run_id")]
    exact = _exact_spawners(spawners + runs, ids)
    linked = {id(c) for c, _ in exact.values()}
    free_spawners = [c for c in spawners if id(c) not in linked]
    infos: list[AgentInfo] = []
    for aid, s in ids.items():
        parent, basis = exact.get(aid, (None, None))
        if parent is None:
            parent, basis = _temporal_parent(aid, s, free_spawners)
        if s["calls"] or s["start"]:
            classification, note = "subagent", "sous-agent observe (demarrage et/ou appels d'outils)"
        else:
            classification, note = "stop_only", ("seulement un SubagentStop : aucun appel observe ; agent interne du client "
                                                  "ou demarre avant l'installation des hooks")
        starts, stops = s.get("starts", 0), s.get("stops", 0)
        # ? Un agent repris apres interruption : plus de debuts que d'arrets acheves. Un arret
        #   suivi d'un nouveau debut signale la reprise ; le dernier arret fait foi pour la fin.
        resumes = max(0, starts - 1)
        last_start_ns = s.get("last_start_ns")
        call_ns = [c.order_ns for c in s["calls"] if c.order_ns]
        last_call_ns = max(call_ns) if call_ns else None
        # * L'arret ne compte que s'il suit le DERNIER debut ET le dernier appel de l'agent ; sinon l'agent a ete
        #   repris (nouvelle tache confiee a un sous-agent Codex, reprise Claude Code) et sa fin n'est pas etablie.
        after_start = bool(s["stop_ns"]) and (not last_start_ns or s["stop_ns"] >= last_start_ns)
        after_calls = bool(s["stop_ns"]) and (last_call_ns is None or s["stop_ns"] >= last_call_ns)
        stop_time = s["stop"] if after_start and after_calls else None
        end_state = "stopped" if stop_time else ("resumed_after_stop" if s["stop_ns"] else "not_observed")
        origin = s.get("origin") or next((c.origin for c in s["calls"] if c.origin), None)
        # * Modele : celui ecrit sur les evenements de CET agent, s'il est unique. Celui de la session n'est pas prete.
        seen_models = {c.model_observed for c in s["calls"] if c.model_observed}
        model, model_basis = (parent.evidence.get("spawned_agent_model") if parent else None), None
        if model:
            model_basis = "reponse de l'outil Agent"
        elif len(seen_models) == 1:
            model, model_basis = next(iter(seen_models)), ("turn_context du fil (rollout)" if origin == ORIGIN_ROLLOUT
                                                           else "evenements de l'agent")
        elif len(seen_models) > 1:
            model_basis = f"{len(seen_models)} modeles differents sur ses appels : non tranche"
        tr = transcript_usage.get(aid)
        if not model and tr and tr.get("model"):
            model, model_basis = str(tr["model"]), "transcript du sous-agent"
        usage, usage_basis = _agent_usage(thread_usage.get(aid), tr, parent)
        parent_agent, parent_basis = _parent_agent(view, s, parent, basis)
        last_call = max(s["calls"], key=lambda c: c.order_ns) if s["calls"] else None
        infos.append(AgentInfo(
            agent_id=aid, agent_type=s["type"], classification=classification, classification_note=note,
            start_time=s["start"], stop_time=stop_time, calls=len(s["calls"]), resumes=resumes,
            parent_call_key=parent.key if parent else None, parent_call_seq=parent.seq if parent else None,
            link_basis=basis, model=model,
            client_duration_ms=(parent.evidence.get("spawned_agent_duration_ms") if parent else None),
            usage=usage,
            nickname=s.get("agent_nickname"), agent_path=s.get("agent_path"), parent_agent_id=parent_agent,
            parent_basis=parent_basis,
            depth=s.get("depth") if isinstance(s.get("depth"), int) else None,
            stops=stops, last_stop_time=s["stop"], last_call_time=(last_call.start_time or last_call.end_time) if last_call else None,
            end_state=end_state, model_basis=model_basis, usage_basis=usage_basis, origin=origin,
            first_ns=s["first_ns"], last_ns=s["last_ns"],
        ))
    _fill_depths(infos)
    infos.sort(key=lambda a: (a.start_time or a.stop_time or ""))
    return infos


def _parent_agent(view: SessionView, s: dict[str, Any], parent: Call | None, basis: str | None) -> tuple[str | None, str | None]:
    """Agent parent : fil parent ecrit par Codex, sinon agent de l'appel lanceur (Claude Code, sous-agents imbriques)."""
    parent_thread = s.get("parent_thread_id")
    if isinstance(parent_thread, str) and parent_thread:
        return ("main" if parent_thread == view.session_id else parent_thread), "parent_thread_id ecrit par Codex dans le session_meta du fil"
    if parent is not None:
        how = "lien exact" if (basis or "").startswith("exact") else "lien heuristique"
        return parent.agent_key, f"agent de l'appel {parent.tool_name} #{parent.seq} qui l'a lance ({how})"
    return None, None


def _fill_depths(infos: list[AgentInfo]) -> None:
    """Profondeur d'un agent sans profondeur ecrite : celle de son parent + 1 (le fil principal vaut 0)."""
    by_id = {a.agent_id: a for a in infos}

    def depth(a: AgentInfo, seen: set[str]) -> int | None:
        if a.depth is not None:
            return a.depth
        if a.parent_agent_id is None or a.agent_id in seen:
            return None
        if a.parent_agent_id == "main":
            return 1
        up = by_id.get(a.parent_agent_id)
        d = depth(up, seen | {a.agent_id}) if up is not None else None
        return d + 1 if d is not None else None

    for a in infos:
        a.depth = depth(a, set())


def _apply_tool_event(ev: dict[str, Any], phase: str, ns: int, agent: str, epoch: int, turn_index: int | None,
                      calls_by_key: dict[str, Call], open_by_agent: dict[str, list[Call]],
                      counts: dict[str, int], cfg: dict[str, Any]) -> None:
    call_id = ev.get("call_id")
    fp = (ev.get("input_fingerprint") or {}).get("value")
    key: str | None = f"{agent}|{call_id}" if call_id else None
    call: Call | None = calls_by_key.get(key) if key else None
    ambiguous = False
    if call is None and key is None:
        # ? Pas d'identifiant : appariement heuristique avec un debut ouvert de meme outil et
        #   meme empreinte d'entree, sinon nouvel appel marque ambigu.
        if phase in (S.PHASE_END, S.PHASE_FAILURE):
            for cand in reversed(open_by_agent.get(agent, [])):
                if cand.tool_name == ev.get("tool_name") and cand.input_fingerprint == fp and not cand.has_end:
                    call, key = cand, cand.key
                    counts["heuristic_pairs"] += 1
                    break
        if call is None:
            key = f"{agent}|anon-{ev['event_id']}"
        ambiguous = True
    if call is None:
        assert key is not None
        call = Call(key=key, client=ev.get("client") or "unknown", session_id=ev.get("session_id"),
                    seq=len(calls_by_key), agent_id=ev.get("agent_id"), agent_type=ev.get("agent_type"),
                    call_id=call_id, context_epoch=epoch, turn_id=ev.get("turn_id"), turn_index=turn_index,
                    cwd=ev.get("cwd"), project_dir=ev.get("project_dir"), model=ev.get("model"))
        calls_by_key[key] = call
        if phase != S.PHASE_START:
            counts["orphan_ends"] += 1
            call.warnings.append("start not observed for this call")
    call.ambiguous = call.ambiguous or ambiguous
    call.event_ids.append(ev["event_id"])
    if phase in (S.PHASE_START, S.PHASE_END, S.PHASE_FAILURE):
        origin = event_origin(ev)
        call.origin = origin if call.origin in (None, origin) else "mixed"
    _merge_static(call, ev, cfg)
    src = (ev.get("evidence") or {}).get("source")

    if phase == S.PHASE_START:
        if call.has_start:
            counts["duplicate_phases"] += 1
            call.warnings.append("duplicate start event")
            return
        call.has_start = True
        call.start_ns, call.start_time = ns, _time_text(ev, ns)
        if src:
            call.evidence["source_start"] = src     # * ligne du rollout qui ouvre l'appel
        if isinstance((ev.get("evidence") or {}).get("source_identity"), dict):
            call.evidence["source_identity_start"] = ev["evidence"]["source_identity"]
        open_by_agent.setdefault(agent, []).append(call)
    elif phase in (S.PHASE_END, S.PHASE_FAILURE):
        if call.has_end:
            counts["duplicate_phases"] += 1
            call.warnings.append("duplicate end event")
            return
        call.has_end = True
        call.end_ns, call.end_time = ns, _time_text(ev, ns)
        call.status = ev.get("status") or S.STATUS_UNKNOWN
        call.exit_code = ev.get("exit_code")
        call.error_summary = ev.get("error_summary")
        kept, removed = N.strip_report_trailer(call.error_summary) if call.error_summary else ("", 0)
        if removed and kept.strip():
            # ! Import anterieur : la fin stockee portait aussi une ligne de compte rendu entiere. Elle est retiree ; ce
            #   qui reste est la fin PARTIELLE de la vraie sortie (le magasin n'en gardait que quelques centaines de
            #   caracteres) : le diagnostic complet ne se retrouve que dans le rollout.
            call.error_summary = kept
            call.evidence["error_trailer_lines_removed"] = removed
            call.evidence["error_cause"] = "partial: stored summary shared its tail with a post-processing report line (reimport to recover)"
            call.warnings.append("error diagnosis partly hidden by a post-processing report line")
        if N.is_report_trailer_fragment(call.error_summary) or (removed and not kept.strip()):
            # ! Import anterieur : le resume stocke n'est que la fin d'une ligne de compte rendu ajoutee apres coup. Le
            #   diagnostic n'est pas dans le magasin : la cause reste INCONNUE (un reimport cible la retrouve dans le
            #   rollout), plutot que de presenter cette ligne comme l'erreur.
            call.error_summary = None
            call.error_signature = None
            call.evidence["error_cause"] = "unknown: stored summary was a post-processing report line (reimport to recover)"
            call.warnings.append("error diagnosis hidden by a post-processing report line")
        else:
            # * Signature recalculee a l'analyse depuis le resume masque : les evenements anciens
            #   beneficient des ameliorations de normalisation sans etre re-ingeres.
            call.error_signature = ((N.make_error_signature(call.error_summary) if call.error_summary else None)
                                    or ev.get("error_signature"))
        call.output_size_bytes = ev.get("output_size_bytes")
        call.output_size_source = ev.get("output_size_source")
        call.output_truncated = ev.get("output_truncated")
        rf = (ev.get("result_fingerprint") or {}).get("value")
        call.result_fingerprint = rf
        call.content_fingerprint = (ev.get("content_fingerprint") or {}).get("value") if isinstance(ev.get("content_fingerprint"), dict) else None
        rs = ev.get("resource_state") or {}
        call.resource_revision = rs.get("revision")
        if isinstance(ev.get("result_paths"), list):
            call.result_paths = ev["result_paths"]
        if isinstance(ev.get("duration_ms"), int):
            call.duration_ms, call.duration_source = ev["duration_ms"], ev.get("duration_source") or "client"
        for k in ("result_count", "numLines", "totalLines", "stdout_chars", "stderr_chars", "status_basis", "exit_code_source", "error_hint",
                  "payload_failed_state",
                  "spawned_agent_id", "spawned_agent_type", "spawned_agent_model", "spawned_agent_status",
                  "spawned_agent_duration_ms", "spawned_agent_tool_calls", "spawned_agent_tool_stats",
                  "spawned_agent_path", "workflow_run_id",
                  "state_fp", "result_phase", "timed_out", "exec_call_id", "read_only_hint", "call_identity_basis",
                  "rollout_item", "item_status", "web_action", "extension_action", "result_tools", "image_chars",
                  "collab_receivers", "collab_sender", "collab_status",
                  "delivered_chars", "original_token_count", "image_parts", "text_chars",
                  "error_trailer_lines_removed", "error_cause",
                  # * exec Codex en echec sans action en echec (`rollouts._exec_failure_call`, docs/events.md)
                  "exec_outcome", "exec_actions", "exec_script_chars"):
            if k in (ev.get("evidence") or {}):
                call.evidence[k] = ev["evidence"][k]
        if src:
            call.evidence["source_end"] = src       # * ligne du rollout qui ferme l'appel (resultat, statut, duree)
        if isinstance((ev.get("evidence") or {}).get("source_identity"), dict):
            call.evidence["source_identity_end"] = ev["evidence"]["source_identity"]
        if isinstance(ev.get("usage"), dict):
            call.usage = ev["usage"]
        lst = open_by_agent.get(agent, [])
        if call in lst:
            lst.remove(call)
    else:  # observation complementaire : n'ecrase pas les valeurs connues
        if isinstance(ev.get("duration_ms"), int) and call.duration_ms is None:
            call.duration_ms, call.duration_source = ev["duration_ms"], ev.get("duration_source") or "observation"
        if isinstance(ev.get("usage"), dict) and call.usage is None:
            call.usage = ev["usage"]
        cf = ev.get("content_fingerprint")
        if isinstance(cf, dict) and cf.get("value") and call.content_fingerprint is None:
            call.content_fingerprint = cf["value"]     # * ex. image vue : contenu lu dans la sortie de l'exec (rollout)
        evd = ev.get("evidence") or {}
        for k in ("collab_receivers", "collab_sender", "collab_status", "web_action", "web_results",
                  "exec_delivered_chars", "exec_images", "exec_truncated_tokens", "allocation_correlation"):
            if k in evd and k not in call.evidence:
                call.evidence[k] = evd[k]              # * element CollabAgentToolCall ou WebSearch : complete l'appel de fonction ;
                #                                          livraison de l'exec entier (taille, images, coupe) : partagee par ses actions
        if src:
            obs = call.evidence.setdefault("source_observations", [])
            if len(obs) < 5:
                obs.append(src)                        # * releve de tokens de la reponse consommatrice, element complementaire
    for w in ev.get("warnings") or []:
        if w not in call.warnings:
            call.warnings.append(w)


def _shell_kind(params: dict[str, Any]) -> str | None:
    """Classe d'une commande shell, recalculee par le classifieur courant depuis la commande stockee.

    # * Les evenements anciens beneficient ainsi des formes en lecture seule ajoutees depuis (curl sans corps,
    #   kubectl get...). Une commande tronquee a l'ingestion ("...") garde la classe calculee sur le texte entier.
    """
    stored = params.get("shell_kind")
    cmd = params.get("command")
    if stored is None or not isinstance(cmd, str) or not cmd.strip() or cmd.endswith("..."):
        return stored
    kind = N.classify_shell(cmd)["kind"]
    if kind != stored:
        params["shell_kind"] = kind
    return kind


def _merge_static(call: Call, ev: dict[str, Any], cfg: dict[str, Any]) -> None:
    """Champs identiques entre debut et fin : on garde la premiere valeur non nulle."""
    if call.tool_name is None and ev.get("tool_name"):
        call.tool_name = ev["tool_name"]
        call.category = ev.get("tool_category") or S.CAT_UNKNOWN
        call.mcp_server, call.mcp_tool = ev.get("mcp_server"), ev.get("mcp_tool")
    if call.target is None and ev.get("target") is not None:
        call.target, call.target_kind = ev.get("target"), ev.get("target_kind")
        call.target_key = _target_key(ev, cfg)
    if not call.params and ev.get("params"):
        call.params = dict(ev["params"])
        call.params_key = _params_key(call.params)
        call.shell_kind = _shell_kind(call.params)
    if call.input_fingerprint is None:
        call.input_fingerprint = (ev.get("input_fingerprint") or {}).get("value")
    if call.model is None and ev.get("model"):
        call.model = ev["model"]      # * modele de la requete emettrice (transcript, rollout), porte par n'importe quelle phase
    if call.turn_id is None and ev.get("turn_id"):
        call.turn_id = ev["turn_id"]
