"""Adaptateur Claude Code (hooks command, entree JSON sur stdin).

Reference verifiee : https://code.claude.com/docs/en/hooks (voir docs/compatibility.md ; relue le 2026-12-07).
Evenements consommes : PreToolUse, PostToolUse, PostToolUseFailure, SessionStart,
SessionEnd, UserPromptSubmit, Stop, PreCompact, PostCompact, SubagentStart, SubagentStop,
Notification, PermissionRequest, PermissionDenied.
"""

from __future__ import annotations

import os
import re
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

from agentwatch import CLIENT_CLAUDE_CODE
from agentwatch.adapters import base
from agentwatch.core import normalize as N
from agentwatch.core import schema as S

_PHASES: dict[str, str] = {
    "PreToolUse": S.PHASE_START,
    "PostToolUse": S.PHASE_END,
    "PostToolUseFailure": S.PHASE_FAILURE,
    "SessionStart": S.PHASE_SESSION_START,
    "SessionEnd": S.PHASE_SESSION_END,
    "UserPromptSubmit": S.PHASE_TURN_START,
    "Stop": S.PHASE_TURN_END,
    "PreCompact": S.PHASE_COMPACT_START,
    "PostCompact": S.PHASE_COMPACT_END,
    "SubagentStart": S.PHASE_SUBAGENT_START,
    "SubagentStop": S.PHASE_SUBAGENT_STOP,
    # * Attentes : une notification (permission en attente depuis ~6 s, inactivite de 60 s, formulaire MCP) et la
    #   demande de permission elle-meme (debut exact de l'attente). Des marqueurs, jamais des appels.
    "Notification": S.PHASE_ACTIVITY,
    "PermissionRequest": S.PHASE_ACTIVITY,
    # * Refus du classifieur du mode auto : ferme l'appel (documente : porte tool_use_id et reason).
    "PermissionDenied": S.PHASE_FAILURE,
}

# * Parametres conserves en clair (apres masquage) par outil. Les autres cles ne sont
#   gardees que sous forme de nom + empreinte.
_PARAM_ALLOWLIST: dict[str, list[str]] = {
    "Read": ["offset", "limit", "pages"],
    "NotebookRead": ["cell_id"],
    "Grep": ["pattern", "path", "glob", "type", "output_mode", "-i", "-n", "-A", "-B", "-C",
             "context", "multiline", "head_limit", "offset", "-o"],
    "Glob": ["pattern", "path"],
    "LS": ["path", "ignore"],
    "Bash": ["timeout", "run_in_background"],
    "PowerShell": ["timeout", "run_in_background"],
    "Edit": ["replace_all"],
    "MultiEdit": [],
    "Write": [],
    "NotebookEdit": ["cell_id", "cell_type", "edit_mode"],
    "WebFetch": [],
    "WebSearch": ["allowed_domains", "blocked_domains"],
    "Agent": ["subagent_type", "model", "run_in_background", "isolation"],
    "Task": ["subagent_type", "model", "run_in_background"],
    "Skill": ["skill"],
    "ToolSearch": ["query", "max_results"],
    "BashOutput": ["bash_id", "shell_id"],
    "KillShell": ["shell_id"],
    "TaskOutput": ["task_id"],
    "TaskStop": ["task_id"],
}
_PATH_KEYS = ("file_path", "notebook_path", "path")
_DENIAL_CATEGORY_RE = re.compile(r"^\s*\[([^\]\n]{1,60})\]")
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.: -]{1,40}$")   # * ex. type de tache "cloud session", "MCP task"
_PROJECTS_TAIL_RE = re.compile(r"(?i)/\.claude/projects/(.+)$")


class ClaudeCodeAdapter:
    client = CLIENT_CLAUDE_CODE

    def parse_hook_payload(self, payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
        ev = S.empty_event()
        ev["client"] = self.client
        name = payload.get("hook_event_name")
        ev["hook_event_name"] = name if isinstance(name, str) else None
        ev["phase"] = _PHASES.get(ev["hook_event_name"] or "", S.PHASE_UNKNOWN)
        ev["session_id"] = _str(payload.get("session_id"))
        ev["turn_id"] = _str(payload.get("prompt_id"))         # v2.1.196+ ; sinon None
        ev["agent_id"] = _str(payload.get("agent_id"))
        ev["agent_type"] = _str(payload.get("agent_type"))
        ev["cwd"] = _str(payload.get("cwd"))
        ev["project_dir"] = ctx.project_dir_env or ev["cwd"]
        ev["model"] = _str(payload.get("model"))
        ev["evidence"]["payload_keys"] = sorted(str(k) for k in list(payload)[:40])
        if "permission_mode" in payload:
            ev["evidence"]["permission_mode"] = _str(payload.get("permission_mode"))
        effort = _effort(payload)
        if effort:
            ev["evidence"]["effort"] = effort

        phase = ev["phase"]
        if phase in (S.PHASE_START, S.PHASE_END, S.PHASE_FAILURE):
            self._parse_tool(ev, payload, ctx)
        elif phase == S.PHASE_SESSION_START:
            ev["session_meta"] = {
                "start_type": _str(payload.get("session_start_type") or payload.get("source")),
                "model": ev["model"],
                "permission_mode": _str(payload.get("permission_mode")),
                # * Chemin du transcript (masque par ~ a l'ecriture) : sert a `import-transcripts` pour
                #   lire l'usage en tokens ; le transcript lui-meme n'est jamais lu par le hook.
                "transcript_path": _str(payload.get("transcript_path")),
                **_resume_facts(payload),
            }
        elif phase == S.PHASE_SESSION_END:
            ev["session_meta"] = {"end_type": _str(payload.get("session_end_type") or payload.get("reason"))}
        elif phase == S.PHASE_TURN_START:
            prompt = payload.get("user_input", payload.get("prompt"))
            # ! Le contenu du prompt n'est jamais conserve : seulement sa longueur.
            ev["evidence"]["prompt_chars"] = len(prompt) if isinstance(prompt, str) else None
        elif phase == S.PHASE_TURN_END:
            ev["session_meta"] = _stop_facts(payload)
            _stop_hook_active(ev, payload)
        elif phase in (S.PHASE_COMPACT_START, S.PHASE_COMPACT_END):
            ev["session_meta"] = {"compact_type": _str(payload.get("compact_type") or payload.get("trigger"))}
            summary = payload.get("compact_summary")
            if isinstance(summary, str):
                # ! Le resume de compaction n'est jamais conserve : seulement sa longueur.
                ev["session_meta"]["summary_chars"] = len(summary)
        elif phase == S.PHASE_SUBAGENT_START:
            ev["session_meta"] = {"agent_id": ev["agent_id"], "agent_type": ev["agent_type"]}
        elif phase == S.PHASE_SUBAGENT_STOP:
            ev["session_meta"] = {"agent_id": ev["agent_id"], "agent_type": ev["agent_type"],
                                  "agent_transcript_path": projects_relative(_str(payload.get("agent_transcript_path"))),
                                  **_stop_facts(payload)}
            _stop_hook_active(ev, payload)
        elif phase == S.PHASE_ACTIVITY:
            self._parse_activity(ev, payload, ctx)
        elif phase == S.PHASE_UNKNOWN:
            ev["warnings"].append(f"hook event not mapped: {ev['hook_event_name']!r}")
        if effort and isinstance(ev["session_meta"], dict):
            ev["session_meta"]["effort"] = effort
        return ev

    def parse_tool_end(self, start: dict[str, Any], payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
        """Fin d'appel (PostToolUse, PostToolUseFailure) sans relire l'entree : `start` est l'evenement rendu par
        `parse_hook_payload` pour le debut du MEME appel (payload identique hors `hook_event_name`, `tool_input` compris,
        meme contexte), non modifie depuis ; il est repris (et modifie) puis seule la reponse de `payload` est lue.

        # * Meme resultat que `parse_hook_payload(payload)` : l'entete et la partie entree de `_parse_tool` ne lisent
        #   que des champs communs aux deux payloads. Sert a l'import des transcripts, ou la fin suit son debut."""
        fresh = S.empty_event()
        ev = start
        for k in ("event_id", "received_time", "received_time_ns"):
            ev[k] = fresh[k]
        name = payload.get("hook_event_name")
        ev["hook_event_name"] = name if isinstance(name, str) else None
        ev["phase"] = _PHASES.get(ev["hook_event_name"] or "", S.PHASE_UNKNOWN)
        ev["evidence"] = {"payload_keys": sorted(str(k) for k in list(payload)[:40]),     # * en tete, comme a la lecture
                          **{k: v for k, v in ev["evidence"].items() if k != "payload_keys"}}
        if ev["phase"] == S.PHASE_END:
            self._parse_response(ev, payload, ctx)
        elif ev["phase"] == S.PHASE_FAILURE:
            self._parse_failure(ev, payload, ctx)
        return ev

    # ------------------------------------------------------------------ attentes
    def _parse_activity(self, ev: dict[str, Any], payload: dict[str, Any], ctx: Any) -> None:
        """Notification et PermissionRequest : marqueurs d'attente, sans aucun texte.

        # * PermissionRequest ne porte pas de tool_use_id (documente) : l'empreinte de l'entree (meme calcul que
        #   `input_fingerprint` des appels) permet de le rattacher a l'appel ouvert du meme agent.
        """
        if ev["hook_event_name"] == "Notification":
            msg, title = payload.get("message"), payload.get("title")
            ev["session_meta"] = {"kind": "notification", "notification_type": _label(payload.get("notification_type")),
                                  "message_chars": len(msg) if isinstance(msg, str) else None,
                                  "title_chars": len(title) if isinstance(title, str) else None}
            return
        tool = _str(payload.get("tool_name"))
        self._tool_identity(ev, payload, tool)
        fp = ctx.fp(N.canonical_json({"t": tool, "i": payload.get("tool_input")}))
        ev["input_fingerprint"] = {"method": S.FINGERPRINT_METHOD_HMAC, "value": fp}
        suggestions = payload.get("permission_suggestions")
        ev["session_meta"] = {"kind": "permission_request", "tool_name": tool, "tool_category": ev["tool_category"],
                              "mcp_server": ev["mcp_server"], "mcp_tool": ev["mcp_tool"], "input_fp": fp,
                              "suggestions": len(suggestions) if isinstance(suggestions, list) else None}

    def _tool_identity(self, ev: dict[str, Any], payload: dict[str, Any], tool: str | None) -> None:
        """Nom, categorie et serveur MCP d'un outil (objet `mcp_server` du payload d'abord)."""
        ev["tool_name"] = tool
        cat, server, mcp_tool = N.categorize_tool(self.client, tool)
        if cat == S.CAT_MCP:
            server, mcp_tool, mcp_evidence = base.mcp_identity(payload, tool, server, mcp_tool)
            ev["evidence"].update(mcp_evidence)
        ev["tool_category"], ev["mcp_server"], ev["mcp_tool"] = cat, server, mcp_tool

    # ------------------------------------------------------------------ outils
    def _parse_tool(self, ev: dict[str, Any], payload: dict[str, Any], ctx: Any) -> None:
        cfg = ctx.config
        tool = _str(payload.get("tool_name"))
        ev["call_id"] = _str(payload.get("tool_use_id"))
        if ev["call_id"] is None:
            ev["warnings"].append("tool_use_id missing; correlation will be heuristic")
        self._tool_identity(ev, payload, tool)
        cat, server, mcp_tool = ev["tool_category"], ev["mcp_server"], ev["mcp_tool"]
        tool_input = payload.get("tool_input")
        if tool_input is None:
            ev["warnings"].append("tool_input missing")
        ev["input_fingerprint"] = {"method": S.FINGERPRINT_METHOD_HMAC,
                                   "value": ctx.fp(N.canonical_json({"t": tool, "i": tool_input}))}
        project, cwd = ev["project_dir"], ev["cwd"]

        if cat == S.CAT_SHELL:
            cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
            base.apply_shell_params(ev, cmd, cfg)
            ev["params"].update(base.pick_params(_without(tool_input, ("command", "description")),
                                                 _PARAM_ALLOWLIST.get(tool or "", []), ctx))
            if cfg.get("store_tool_descriptions") and isinstance(tool_input, dict):
                ev["params"]["description"] = _str(tool_input.get("description"))
        elif cat == S.CAT_MCP:
            ev["params"] = base.pick_params(tool_input, list(cfg.get("mcp_param_allowlist", [])), ctx,
                                            int(cfg.get("mcp_param_value_max_chars", 300)))
            p = base.first_path_like(tool_input, ("path", "file_path", "filePath", "file", "directory", "dir", "projectPath"))
            if p:
                ev["target"], ev["target_kind"] = N.normalize_path(p, project, cwd), "path"
            else:
                ev["target"], ev["target_kind"] = f"mcp:{server}/{mcp_tool}", "mcp"
        elif cat == S.CAT_WEB:
            url = base.first_path_like(tool_input, ("url",))
            ev["target"], ev["target_kind"] = N.strip_url(url), "url"
            if tool == "WebSearch" and isinstance(tool_input, dict):
                q = tool_input.get("query")
                ev["params"]["query_fp"] = ctx.fp(str(q))[:10] if q is not None else None
            ev["params"].update(base.pick_params(_without(tool_input, ("url", "query", "prompt")),
                                                 _PARAM_ALLOWLIST.get(tool or "", []), ctx))
        else:
            p = base.first_path_like(tool_input, _PATH_KEYS)
            if p:
                ev["target"], ev["target_kind"] = N.normalize_path(p, project, cwd), "path"
            elif tool in ("Grep", "Glob") and isinstance(tool_input, dict):
                ev["target"] = _str(tool_input.get("pattern"))
                ev["target_kind"] = "pattern"
            ev["params"].update(base.pick_params(_without(tool_input, _PATH_KEYS + ("old_string", "new_string", "content", "edits", "prompt", "description", "new_source")),
                                                 _PARAM_ALLOWLIST.get(tool or "", []), ctx))
            if tool == "Grep" and isinstance(tool_input, dict):
                # * Pour Grep, la cible est le chemin de recherche ; le motif reste un parametre.
                ev["params"]["pattern"] = _str(tool_input.get("pattern"))
                search_path = tool_input.get("path")
                ev["target"] = N.normalize_path(search_path, project, cwd) if isinstance(search_path, str) else "."
                ev["target_kind"] = "path"
            if tool == "Glob" and isinstance(tool_input, dict):
                ev["params"]["pattern"] = _str(tool_input.get("pattern"))
                search_path = tool_input.get("path")
                ev["target"] = N.normalize_path(search_path, project, cwd) if isinstance(search_path, str) else "."
                ev["target_kind"] = "path"
            self._edit_fingerprints(ev, tool, tool_input, ctx)
            self._agent_fingerprints(ev, tool, tool_input, ctx)

        if ev["target"] is None and ev["target_kind"] is None:
            ev["target_kind"] = "unknown"

        if ev["phase"] == S.PHASE_END:
            self._parse_response(ev, payload, ctx)
        elif ev["phase"] == S.PHASE_FAILURE:
            self._parse_failure(ev, payload, ctx)

    def _parse_failure(self, ev: dict[str, Any], payload: dict[str, Any], ctx: Any) -> None:
        if ev["hook_event_name"] == "PermissionDenied":
            reason = payload.get("reason")
            ev["error_summary"] = reason if isinstance(reason, str) and reason else None
            ev["status"] = S.STATUS_DENIED
            ev["evidence"]["status_basis"] = "PermissionDenied hook (auto mode classifier, documented)"
            m = _DENIAL_CATEGORY_RE.match(reason) if isinstance(reason, str) else None
            if m:
                ev["evidence"]["denial_category"] = m.group(1).strip()
        else:
            err = payload.get("error")
            ev["error_summary"] = err if isinstance(err, str) else (N.canonical_json(err) if err is not None else None)
            ev["status"], basis = base.classify_failure(err, payload.get("is_interrupt"))
            if basis:
                ev["evidence"]["status_basis"] = basis
            ev["evidence"]["is_interrupt"] = payload.get("is_interrupt")
            # * Verifie sur les 2 echecs reels du depot de sauvegarde (2026-12-07) et documente : `duration_ms`.
            _client_duration(ev, payload, None)
        kind = base.facts_kind(ev["tool_category"], ev["params"], ev["tool_name"])
        if kind:
            ev["evidence"].update(base.result_facts(ev["error_summary"], ev["status"], ctx.fp, ev["tool_name"], kind))

    def _edit_fingerprints(self, ev: dict[str, Any], tool: str | None, tool_input: Any, ctx: Any) -> None:
        if not isinstance(tool_input, dict):
            return
        if tool == "Edit":
            for key, label in (("old_string", "old"), ("new_string", "new")):
                v = tool_input.get(key)
                if isinstance(v, str):
                    ev["params"][f"{label}_chars"] = len(v)
                    ev["params"][f"{label}_fp"] = ctx.fp(v)[:10]
        elif tool == "Write":
            v = tool_input.get("content")
            if isinstance(v, str):
                ev["params"]["content_chars"] = len(v)
                ev["params"]["content_fp"] = ctx.fp(v)[:10]
        elif tool == "MultiEdit":
            edits = tool_input.get("edits")
            ev["params"]["edit_count"] = len(edits) if isinstance(edits, list) else None

    def _agent_fingerprints(self, ev: dict[str, Any], tool: str | None, tool_input: Any, ctx: Any) -> None:
        """Agent / Task : empreinte HMAC du prompt confie au sous-agent et longueurs ; jamais le texte.

        # * `prompt_fp` (texte aux espaces normalises, 16 hex) reconnait une meme delegation d'une session a l'autre ;
        #   `input_fingerprint` reste celui de l'entree complete (appariement, appels identiques).
        """
        if tool not in ("Agent", "Task") or not isinstance(tool_input, dict):
            return
        prompt, desc = tool_input.get("prompt"), tool_input.get("description")
        ev["params"]["prompt_fp"] = base.text_fingerprint(prompt, ctx.fp)
        ev["params"]["prompt_chars"] = len(prompt) if isinstance(prompt, str) else None
        ev["params"]["description_chars"] = len(desc) if isinstance(desc, str) else None

    def _parse_response(self, ev: dict[str, Any], payload: dict[str, Any], ctx: Any) -> None:
        cfg = ctx.config
        resp = payload.get("tool_response")
        ev["evidence"]["tool_response_keys"] = base.response_keys(resp)
        if resp is None:
            ev["warnings"].append("tool_response missing")
            ev["status"] = S.STATUS_UNKNOWN
            return
        ev["output_size_bytes"] = N.size_of(resp)
        ev["output_size_source"] = "serialized_tool_response"
        if isinstance(resp, dict) and ev["tool_category"] in (S.CAT_EDIT, S.CAT_WRITE):
            # * Observe en direct (2.1.270) : la reponse d'Edit/Write recopie le fichier entier
            #   (originalFile, content, structuredPatch). Ce n'est pas une sortie lue par le
            #   modele : on la retranche du volume et on la consigne a part.
            echoed = sum(N.size_of(resp.get(k)) for k in ("originalFile", "content", "structuredPatch", "oldString", "newString") if k in resp)
            ev["evidence"]["echoed_file_bytes"] = echoed
            ev["output_size_bytes"] = max(0, ev["output_size_bytes"] - echoed)
            ev["output_size_source"] = "serialized_tool_response_minus_echoed_file"
        status, code, err, warns = base.status_from_response(resp)
        if status == S.STATUS_UNKNOWN:
            # * Documente : PostToolUse n'est emis qu'apres un appel reussi ; les echecs
            #   passent par PostToolUseFailure. On ne garde 'unknown' que si la reponse
            #   porte un indice contraire (isError, interrupted), traite ci-dessus.
            status, warns = S.STATUS_SUCCESS, []
            ev["evidence"]["status_basis"] = "PostToolUse implies success (documented); response shape not recognized"
        ev["status"], ev["exit_code"] = status, code
        ev["warnings"].extend(warns)
        if err:
            ev["error_summary"] = err
        if ev["tool_category"] == S.CAT_MCP and status == S.STATUS_SUCCESS and not err:
            hint, failed_state = base.mcp_result_hints(resp)
            if hint:
                # * Le statut reste celui du client (succes) ; l'indice permet a l'analyse de
                #   traiter l'appel comme un echec probable et d'en tirer une signature.
                ev["evidence"]["error_hint"] = "mcp response text looks like an error although isError=false (heuristic)"
                ev["error_summary"] = hint[: int(cfg.get("max_error_chars", 400))]
            elif failed_state:
                ev["evidence"]["payload_failed_state"] = failed_state[:200]   # * etat de l'objet decrit, pas un echec
        _client_duration(ev, payload, resp)
        if isinstance(resp, dict) and ev["tool_name"] in ("Agent", "Task"):
            self._parse_agent_response(ev, resp)
        if (isinstance(resp, dict) and (ev["tool_name"] == "Workflow" or resp.get("taskType") == "local_workflow")
                and isinstance(resp.get("runId"), str) and resp["runId"]):
            # * Outil Workflow : identifiant de l'execution, nom du dossier `subagents/workflows/<runId>/` de ses agents
            #   (lien exact entre l'appel et les sous-agents qu'il lance).
            ev["evidence"]["workflow_run_id"] = resp["runId"][:80]
        if isinstance(resp, dict):
            ev["output_truncated"] = resp.get("truncated") if isinstance(resp.get("truncated"), bool) else None
            if ev["tool_category"] == S.CAT_SHELL:
                so, se = resp.get("stdout"), resp.get("stderr")
                ev["evidence"]["stdout_chars"] = len(so) if isinstance(so, str) else None
                ev["evidence"]["stderr_chars"] = len(se) if isinstance(se, str) else None
            if ev["tool_name"] == "Read":
                # ? Deux formes observees/documentees : champs a plat, ou imbriques sous "file".
                info = resp.get("file") if isinstance(resp.get("file"), dict) else resp
                for k in ("numLines", "startLine", "totalLines"):
                    if isinstance(info.get(k), int):
                        ev["evidence"][k] = info[k]
                content = info.get("content")
                ev["resource_state"] = {
                    "revision": ctx.fp(content)[:16] if isinstance(content, str) else None,
                    "source": "tool_response_content_hash",
                    "freshness": "at_call",
                }
            names = resp.get("filenames")
            if isinstance(names, list):
                ev["result_paths"] = base.bounded_paths(names, ev["project_dir"], ev["cwd"], int(cfg.get("max_result_paths", 200)))
                ev["evidence"]["result_count"] = len(names)
            elif isinstance(resp.get("numFiles"), int):
                ev["evidence"]["result_count"] = resp["numFiles"]
        # * Empreinte du resultat : sur le JSON canonique complet (comparaison d'egalite).
        ev["result_fingerprint"] = {"method": S.FINGERPRINT_METHOD_HMAC, "value": ctx.fp(N.canonical_json(resp))}
        if ev["tool_category"] in (S.CAT_READ, S.CAT_SEARCH, S.CAT_LIST, S.CAT_SHELL, S.CAT_MCP):
            ev["content_fingerprint"] = base.content_fingerprint(base.primary_text(resp, ev["tool_name"]), ctx.fp)
        kind = base.facts_kind(ev["tool_category"], ev["params"], ev["tool_name"])
        if kind:
            text = base.primary_text(resp, ev["tool_name"])
            if text is None and isinstance(resp, (dict, list)):
                text = N.canonical_json(resp)
            ev["evidence"].update(base.result_facts(text, ev["status"], ctx.fp, ev["tool_name"], kind))
        if cfg.get("detailed_excerpts"):
            text = _excerpt_source(resp)
            if text:
                ev["evidence"]["excerpt"] = text[: int(cfg.get("detailed_excerpt_chars", 240))]


    def _parse_agent_response(self, ev: dict[str, Any], resp: dict[str, Any]) -> None:
        """Reponse de l'outil Agent, observee en direct sur 2.1.270 : identifiant et type du
        sous-agent lance, modele resolu, statut, duree et usage rapportes par le client.

        # * Ni `prompt` ni `content` ne sont conserves : uniquement des identifiants et des nombres.
        # * L'usage est etiquete scope=agent, source=reponse de l'outil : ce n'est pas une mesure
        #   d'AgentWatch et il ne couvre pas le fil principal.
        """
        aid = resp.get("agentId")
        ev["evidence"]["spawned_agent_id"] = aid if isinstance(aid, str) else None
        ev["evidence"]["spawned_agent_type"] = _str(resp.get("agentType"))
        ev["evidence"]["spawned_agent_model"] = _str(resp.get("resolvedModel"))
        ev["evidence"]["spawned_agent_status"] = _str(resp.get("status"))
        for key, label in (("totalDurationMs", "spawned_agent_duration_ms"), ("totalToolUseCount", "spawned_agent_tool_calls")):
            v = resp.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                ev["evidence"][label] = int(v)
        stats = resp.get("toolStats")
        if isinstance(stats, dict):
            ev["evidence"]["spawned_agent_tool_stats"] = {str(k): v for k, v in list(stats.items())[:30]
                                                          if isinstance(v, (int, float)) and not isinstance(v, bool)}
        raw_usage = resp.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        total = resp.get("totalTokens")
        if usage or isinstance(total, int):
            ev["usage"] = {
                "scope": "agent", "source": "claude-code:Agent.tool_response", "agent_id": ev["evidence"]["spawned_agent_id"],
                "input_tokens": _first_int(usage, "input_tokens", "inputTokens"),
                "output_tokens": _first_int(usage, "output_tokens", "outputTokens"),
                "cache_read_tokens": _first_int(usage, "cache_read_input_tokens", "cache_read_tokens", "cacheReadInputTokens"),
                "cache_creation_tokens": _first_int(usage, "cache_creation_input_tokens", "cache_creation_tokens", "cacheCreationInputTokens"),
                "total_tokens": total if isinstance(total, int) and not isinstance(total, bool) else None,
                "raw_keys": sorted(str(k) for k in usage)[:20],
            }


def _client_duration(ev: dict[str, Any], payload: dict[str, Any], resp: Any) -> None:
    """Duree d'execution donnee par le client (hors attente de permission et hooks PreToolUse, documente)."""
    # * Observe en direct (2.1.270) : la cle est `duration_ms` ; la documentation cite `duration`.
    dur = payload.get("duration_ms", payload.get("duration"))
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        ev["duration_ms"], ev["duration_source"] = int(dur), "client"
    elif isinstance(resp, dict) and isinstance(resp.get("durationMs"), (int, float)):
        # * Observe en direct sur Glob (2.1.270) ; documente aussi pour certains outils MCP.
        ev["duration_ms"], ev["duration_source"] = int(resp["durationMs"]), "client_durationMs"


def _number(v: Any) -> int | float | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _resume_facts(payload: dict[str, Any]) -> dict[str, Any]:
    """SessionStart d'une reprise (2.1.251+, documente) : contexte a renvoyer, cache probablement expire, cout estime
    par le client de la reecriture du cache, silence depuis la derniere reponse. Nombres seulement."""
    out: dict[str, Any] = {}
    for key in ("context_tokens", "seconds_since_last_response", "estimated_cache_write_usd"):
        v = _number(payload.get(key))
        if v is not None:
            out[key] = v
    expired = payload.get("prompt_cache_likely_expired")
    if isinstance(expired, bool):
        out["prompt_cache_likely_expired"] = expired
    return out


def _stop_facts(payload: dict[str, Any]) -> dict[str, Any]:
    """Stop / SubagentStop : taches de fond encore actives (nombre et types), reveils programmes, longueur du
    dernier message. Ni description, ni commande, ni texte."""
    out: dict[str, Any] = {}
    tasks = payload.get("background_tasks")
    if isinstance(tasks, list):
        out["background_tasks"] = len(tasks)
        types: dict[str, int] = {}
        for t in tasks[:200]:
            label = _label(t.get("type")) if isinstance(t, dict) else None
            if label:
                types[label] = types.get(label, 0) + 1
        if types:
            out["background_task_types"] = types
    crons = payload.get("session_crons")
    if isinstance(crons, list):
        out["session_crons"] = len(crons)
    msg = payload.get("last_assistant_message")
    if isinstance(msg, str):
        out["last_message_chars"] = len(msg)
    return out


def _stop_hook_active(ev: dict[str, Any], payload: dict[str, Any]) -> None:
    v = payload.get("stop_hook_active")
    if isinstance(v, bool):
        ev["evidence"]["stop_hook_active"] = v


def _effort(payload: dict[str, Any]) -> str | None:
    """Niveau d'effort du modele (documente : {"level": "high"} ; une chaine seule est aussi acceptee)."""
    e = payload.get("effort")
    if isinstance(e, dict):
        e = e.get("level")
    return _label(e)


def _label(v: Any) -> str | None:
    """Etiquette courte d'une enumeration du client ; un texte libre devient "other" (jamais conserve)."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v if _LABEL_RE.match(v) else ("other" if v else None)


def projects_relative(path: str | None) -> str | None:
    """Chemin d'un transcript relatif a ~/.claude/projects (ou $CLAUDE_CONFIG_DIR/projects) ; autre chemin : inchange
    (masque comme les autres chemins a l'ecriture)."""
    if not path:
        return None
    norm = path.replace("\\", "/")
    roots = [os.path.expanduser("~").replace("\\", "/").rstrip("/") + "/.claude/projects/", "~/.claude/projects/"]
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        roots.insert(0, config_dir.replace("\\", "/").rstrip("/") + "/projects/")
    fold = os.name == "nt"
    head = norm.lower() if fold else norm
    for root in roots:
        if head.startswith(root.lower() if fold else root) and len(norm) > len(root):
            return norm[len(root):]
    m = _PROJECTS_TAIL_RE.search(norm)
    return m.group(1) if m else path


def _first_int(d: dict[str, Any], *keys: str) -> int | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    return None


def _excerpt_source(resp: Any) -> str | None:
    if isinstance(resp, dict):
        for k in ("stdout", "content", "text", "output"):
            v = resp.get(k)
            if isinstance(v, str):
                return v
    if isinstance(resp, str):
        return resp
    return None


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) and v != "" else None


def _without(d: Any, keys: tuple[str, ...]) -> Any:
    if not isinstance(d, dict):
        return d
    return {k: v for k, v in d.items() if k not in keys}
