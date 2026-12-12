"""Lecture incrementale d'un transcript Claude Code (fil principal ou sous-agent) : une session complete, sans hooks.

# * Pourquoi : les hooks ne voient ni les tokens, ni les sessions anterieures a leur installation. Le transcript que
#   Claude Code ecrit de toute facon contient chaque requete au modele (usage, modele), chaque appel d'outil et son
#   resultat, les invites, les compactions et les sous-agents. Il est lu apres coup, en lecture seule.
# * Format observe (Claude Code 2.1.260 a 2.1.334, 957 transcripts, 2,5 Go, releve du 2026-12-07) :
#   - une requete au modele = plusieurs lignes `assistant` (un bloc de contenu par ligne) de meme `requestId` ; un
#     requestId ne reparait jamais apres une autre requete ; le dernier bloc porte l'usage final (les compteurs ne
#     font que croitre, 958 requetes sur 45 000 en changent) ;
#   - un resultat d'outil = une ligne `user` a un seul bloc `tool_result` ; l'execution en flux intercale des
#     resultats entre deux blocs de la MEME requete (6 435 fois) : le consommateur d'un resultat est donc la premiere
#     requete d'identifiant DIFFERENT apres lui (contrat C2) ;
#   - une requete est close quand une autre commence ; la derniere d'un fichier seulement quand il est inactif depuis
#     `request_idle_s` (ses blocs peuvent encore arriver) ;
#   - `toolUseResult` (reponse structuree de l'outil) est sur les resultats du fil principal, rarement sur ceux des
#     sous-agents : la reponse est alors le contenu du bloc ;
#   - attachements de contexte : `prompt_snapshot.tools` (definitions envoyees), `deferred_tools_delta` (noms des
#     outils differes), `mcp_instructions_delta` (instructions par serveur), `skill_listing` (liste des skills).
# ! Confidentialite : appels construits comme des payloads de hook et passes par l'adaptateur Claude Code puis
#   `sanitize_event` (memes parametres retenus, memes empreintes HMAC). Invites et messages : longueurs, empreintes de
#   paragraphes et signatures MinHash (helpers des rollouts), jamais le texte. L'etat ne garde aucun texte : l'entree
#   d'un appel encore ouvert entre deux passages est relue dans le transcript (octet de sa ligne). Pendant un passage,
#   la fin d'un appel reprend son debut deja adapte (memoire seulement) : l'entree n'est analysee qu'une fois.
# * Reprise ou bifurcation d'une session : le nouveau transcript commence par l'historique du parent recopie ligne a
#   ligne (memes uuid, requestId, heures et usage ; seul sessionId change). Constate le 2026-12-07 : 7 sessions sur 114
#   recopient 1 064 requetes d'une autre. Les lignes recopiees (uuid connu du transcript d'origine, voir
#   transcripts._lineage) sont marquees `inherited_from_parent` (contrat C7) et leurs requetes ne comptent pas.
# * Une ligne au format inattendu (champ d'un autre type) est comptee et sautee : elle ne bloque jamais la suite du
#   fichier (sinon relu, et en echec, a chaque passage).
"""

from __future__ import annotations

import copy
import json
import math
import os
import time
from typing import Any

from agentwatch import CLIENT_CLAUDE_CODE
from agentwatch.collector import inventory as INV
from agentwatch.collector import privacy as P
from agentwatch.collector import rollouts as R
from agentwatch.collector.rollout_io import iso_to_ns
from agentwatch.collector.store import longpath
from agentwatch.core import schema as S

SOURCE = "claude:transcript"
DURATION_TRANSCRIPT = "reconstructed_between_transcript_timestamps"
REQUEST_IDLE_NS = 600 * 1_000_000_000      # * fichier inactif depuis 10 min : sa derniere requete n'aura plus de bloc
MAX_LINE_BYTES = 64 * 1024 * 1024          # * garde-fou par ligne (la plus longue observee : 10,96 Mo)
METHOD = ("part de l'entree non mise en cache (entree + ecriture en cache) de la premiere requete d'identifiant different "
          "apres le resultat, au prorata des octets visibles par le modele (image : 6000), + part de la sortie de la "
          "requete emettrice au prorata des octets de l'entree de chaque appel")
_MESSAGE_ARGS = {"Agent": "prompt", "Task": "prompt", "SendMessage": "message"}
_AGENT_TOOLS = ("Agent", "Task")
_FINAL_STOPS = ("end_turn", "stop_sequence", "max_tokens")
_INTERRUPT = "[Request interrupted by user"
_RAW = (("input", "input_tokens"), ("cache_write", "cache_creation_input_tokens"),
        ("cache_read", "cache_read_input_tokens"), ("output", "output_tokens"))
_MAX_CLOSED, _MAX_EMIT, _MAX_API, _MAX_HELD = 50, 2000, 64, 2000
_MAX_STARTS = 1000                         # * debuts d'appels gardes pour leur fin (`TranscriptReader._starts`)
_SIGS: dict[bytes, Any] = {}               # * parametres MinHash par cle locale (calcules une fois par processus)
_LINE_ERRORS = (TypeError, ValueError, KeyError, AttributeError, IndexError, OverflowError, RecursionError)
# * Evenements d'une ligne recopiee qui restent ceux de la session : son debut, et l'etat de son contexte (inventaire).
_NOT_INHERITED = (S.PHASE_CONTEXT_INVENTORY, S.PHASE_SESSION_START, S.PHASE_SUBAGENT_START)
HOOK_GRACE_NS = 30 * 1_000_000_000         # * session suivie par les hooks : delai laisse a un hook en arriere-plan
# * Notification de fin d'une tache d'arriere-plan (agent lance avec run_in_background), ecrite dans le fil qui l'a
#   lancee : en file d'attente (`queue-operation`), en piece jointe (`queued_command`) ou en message `user`.
_NOTIFICATION = "<task-notification>"
_NOTIFICATION_END = "</task-notification>"
_TERMINAL_TASK = ("completed", "failed", "killed", "stopped")
_MAX_NOTIFIED = 500
_COMPACT_MATCH_NS = 600 * 1_000_000_000    # * compaction des hooks a moins de 10 min : la meme
_SPAN_MARGIN_NS = 120 * 1_000_000_000      # * periode couverte par les hooks, a 2 min pres


class HookSeen(dict):
    """Ce que les hooks ont ecrit pour une session : {tool_use_id: {"agent", "start", "end"}} des appels, plus le debut
    de session, les tours (identifiants), les compactions (heures), les sous-agents demarres ou arretes et la periode
    couverte. Un marqueur du transcript n'est ecrit que si les hooks ne l'ont pas deja (contrat C4) : des hooks installes
    en cours de session, ou en panne un moment, laissent au transcript ce qu'ils n'ont pas vu."""

    def __init__(self) -> None:
        super().__init__()
        self.session_start = False
        self.turns: dict[str, set[str]] = {"turn_start": set(), "turn_end": set()}
        self.anonymous = {"turn_start": False, "turn_end": False}     # * tour sans identifiant (client < 2.1.196)
        self.compactions: list[int] = []
        self.agents: dict[str, set[str]] = {"subagent_start": set(), "subagent_stop": set()}
        self.first_ns: int | None = None
        self.last_ns: int | None = None

    def note(self, ev: Any) -> None:
        """Ajoute un evenement de hook (les evenements importes sont ignores)."""
        if not isinstance(ev, dict) or ev.get("source") == S.SOURCE_IMPORT:
            return
        phase, ns = ev.get("phase"), ev.get("received_time_ns")
        if isinstance(ns, int) and not isinstance(ns, bool):
            self.first_ns = ns if self.first_ns is None else min(self.first_ns, ns)
            self.last_ns = ns if self.last_ns is None else max(self.last_ns, ns)
        else:
            ns = None
        if phase in (S.PHASE_START, S.PHASE_END, S.PHASE_FAILURE):
            cid = ev.get("call_id")
            if isinstance(cid, str) and cid:
                row = self.setdefault(cid, {"agent": ev.get("agent_id"), "start": False, "end": False})
                row["agent"] = row["agent"] or ev.get("agent_id")
                row["start" if phase == S.PHASE_START else "end"] = True
        elif phase == S.PHASE_SESSION_START:
            self.session_start = True
        elif phase in (S.PHASE_TURN_START, S.PHASE_TURN_END):
            kind = "turn_start" if phase == S.PHASE_TURN_START else "turn_end"
            tid = ev.get("turn_id")
            if isinstance(tid, str) and tid:
                self.turns[kind].add(tid)
            else:
                self.anonymous[kind] = True
        elif phase in (S.PHASE_COMPACT_START, S.PHASE_COMPACT_END) and ns is not None:
            self.compactions.append(ns)
        elif phase in (S.PHASE_SUBAGENT_START, S.PHASE_SUBAGENT_STOP) and isinstance(ev.get("agent_id"), str):
            self.agents["subagent_start" if phase == S.PHASE_SUBAGENT_START else "subagent_stop"].add(ev["agent_id"])

    def _within(self, ns: int | None) -> bool:
        if ns is None:
            return True
        return (self.first_ns is not None and self.last_ns is not None
                and self.first_ns - _SPAN_MARGIN_NS <= ns <= self.last_ns + _SPAN_MARGIN_NS)

    def covers(self, kind: str, key: str | None, ns: int | None) -> bool:
        """Les hooks ont-ils deja ce marqueur ? Tours : par identifiant ; sans identifiant d'un cote ou de l'autre,
        par la periode couverte par les hooks. Compaction : une des leurs a moins de 10 min."""
        if kind == "session_start":
            return self.session_start
        if kind in self.turns:
            if key and key in self.turns[kind]:
                return True
            if self.anonymous[kind] or not key:
                return (self.anonymous[kind] or bool(self.turns[kind])) and self._within(ns)
            return False
        if kind == "compact":
            return ns is not None and any(abs(ns - t) <= _COMPACT_MATCH_NS for t in self.compactions)
        if kind in self.agents:
            return bool(key) and key in self.agents[kind]
        return False


def as_count(v: Any) -> int | None:
    """Compteur entier >= 0, ou None (absent, negatif, non entier, booleen) : jamais un zero invente."""
    if isinstance(v, int) and not isinstance(v, bool):
        return v if v >= 0 else None
    if isinstance(v, float) and math.isfinite(v) and v >= 0 and v.is_integer():
        return int(v)
    return None


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) and v else None


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _observation(msg: dict[str, Any]) -> dict[str, Any]:
    """Compteurs d'une ligne `assistant` (aucun texte) : bruts, ecriture en cache 5 min / 1 h, terminal ou non."""
    u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
    vals = {k: as_count(u.get(src)) for k, src in _RAW}
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else None
    split = [as_count(cc.get("ephemeral_5m_input_tokens")), as_count(cc.get("ephemeral_1h_input_tokens"))] if cc else [None, None]
    it = u.get("iterations")
    single = it[0] if isinstance(it, list) and len(it) == 1 and isinstance(it[0], dict) and it[0].get("type") == "message" else None
    # * Copie d'historique aux compteurs remis a zero : l'iteration unique les contredit, le champ reste inconnu.
    mismatch = [k for k, src in _RAW if single is not None and vals[k] is not None
                and as_count(single.get(src)) is not None and as_count(single.get(src)) != vals[k]]
    return {"u": vals, "w": split, "terminal": bool(_str(msg.get("stop_reason"))), "mismatch": mismatch,
            "tier": _str(u.get("service_tier"))}


def result_parts(content: Any) -> tuple[str, int, int]:
    """(texte visible par le modele, images, documents) du contenu d'un bloc tool_result."""
    if isinstance(content, str):
        return content, 0, 0
    texts: list[str] = []
    images = docs = 0
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if isinstance(b.get("text"), str):
            texts.append(b["text"])
        elif b.get("type") == "image":
            images += 1
        elif b.get("type") == "document":
            docs += 1
        elif b.get("type") == "tool_reference" and isinstance(b.get("tool_name"), str):
            texts.append(b["tool_name"])
    return "\n".join(texts), images, docs


def _user_text(content: Any) -> tuple[str, int]:
    """(texte, images) d'un message `user` qui n'est pas un resultat d'outil."""
    if isinstance(content, str):
        return content, 0
    blocks = content if isinstance(content, list) else []
    text = "\n\n".join(b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str))
    return text, sum(1 for b in blocks if isinstance(b, dict) and b.get("type") == "image")


def _new_totals() -> dict[str, Any]:
    return {"requests": 0, "complete": 0, "fields": {k: 0 for k, _ in _RAW}, "sum": {k: 0 for k, _ in _RAW},
            "w5": 0, "w1": 0, "w_known": 0}


def _init_state(state: dict[str, Any] | None) -> dict[str, Any]:
    """Etat d'un transcript : curseur, contexte courant, requete ouverte, appels ouverts, totaux, inventaires. Aucun texte."""
    st = dict(state or {})
    for k, v in (("offset", 0), ("line_no", 0), ("first_ns", None), ("last_ns", None), ("tail_partial", False),
                 ("started", False), ("model", None), ("cwd", None), ("project", None), ("branch", None),
                 ("version", None), ("entrypoint", None), ("turn", None), ("window", 0), ("req", None),
                 ("requests", 0), ("first_req_ns", None), ("last_req_ns", None), ("messages", 0),
                 ("calls_seen", 0), ("calls_from_hooks", 0), ("allocations", 0), ("first_rid", None), ("copy", None),
                 ("bad_lines", 0), ("bad_line", None)):
        st.setdefault(k, v)
    for k in ("closed", "pending", "held"):
        st.setdefault(k, [])
    for k in ("calls", "emit", "api", "inv", "counts", "notified"):
        st.setdefault(k, {})
    st.setdefault("totals", _new_totals())
    return st


def _tree_copy(v: Any) -> Any:
    """Copie profonde d'un evenement (arbre JSON : dict, list, scalaires) ; 2,3 fois plus rapide que copy.deepcopy
    (mesure le 2026-12-11 sur 635 debuts d'appels : 60 contre 140 us). Autre type : copy.deepcopy."""
    if isinstance(v, dict):
        return {k: _tree_copy(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_tree_copy(x) for x in v]
    return v if v is None or isinstance(v, (str, int, float)) else copy.deepcopy(v)


class TranscriptReader:
    """Lignes d'un transcript -> evenements AgentWatch. Etat serialisable (`st`) entre deux passages.

    `info` : {"session_id", "agent_id", "agent_type", "spawn_depth", "parent_tool_use_id", "rel", "path",
    "spawned": {tool_use_id: agentId} (fichiers .meta.json de la session), et pour un transcript qui recopie l'historique
    d'une session anterieure "copied_uuids" (uuid des lignes de ses transcripts) et "copy_from"}. `hooks` : None si la
    session n'a aucun evenement de hook ; sinon un HookSeen (contrat C4 : pas de doublon, seulement l'usage,
    l'inventaire, les messages et ce que les hooks n'ont pas vu). Un simple dict {tool_use_id: ...} laisse aux hooks
    tous les marqueurs. `hold_ns` (> 0, session avec hooks) : un debut ou une fin que les hooks n'ont pas encore ecrit
    est retenu jusqu'a `hold_ns` apres l'heure de sa ligne (`now_ns` : heure du passage), voir `_held`.
    """

    def __init__(self, info: dict[str, Any], key: bytes, cfg: dict[str, Any], state: dict[str, Any] | None = None,
                 hooks: dict[str, dict[str, Any]] | None = None, now_ns: int | None = None, hold_ns: int = 0) -> None:
        from agentwatch.adapters import AdapterContext, get_adapter
        self.info = info
        self.key = key
        self.cfg = cfg
        self.fp = lambda s: P.fingerprint(key, s)
        self.hooks = hooks
        self.now_ns = now_ns
        self.hold_ns = hold_ns
        self.adapter = get_adapter(CLIENT_CLAUDE_CODE)
        self._ctx_cls = AdapterContext
        self.st = _init_state(state)
        self.events: list[dict[str, Any]] = []
        self._src: dict[str, Any] | None = None
        self._inputs: dict[str, Any] = {}       # * entrees des appels ouverts lues pendant CE passage (jamais dans l'etat)
        self._starts: dict[str, tuple[dict[str, Any], str | None, bool, dict[str, Any]]] = {}   # * voir `_start_event`
        self._inh = False                       # * ligne en cours recopiee de l'historique d'une autre session
        self._more = False                      # * lecture bornee par `max_bytes` : la suite au passage suivant
        self.new_bad_lines = 0
        self._copied: set[str] | None = None
        self._init_copy()

    def _init_copy(self) -> None:
        """Copie d'historique a reconnaitre (`info["copied_uuids"]`, origines `copy_paths`) : suivie jusqu'a la premiere
        ligne posterieure au moment ou elle est decidee (`until_ns`, voir `_check_copied`) ; jamais pour un fichier dont
        une requete est deja lue sans copie."""
        copied = self.info.get("copied_uuids")
        copy = self.st["copy"]
        if copied is not None and copy is None and not self.st["first_rid"]:
            copy = self.st["copy"] = {"from": list(self.info.get("copy_from") or []), "done": False, "lines": 0,
                                      "requests": 0, "paths": list(self.info.get("copy_paths") or []),
                                      "until_ns": self.now_ns or time.time_ns()}
        elif isinstance(copy, dict) and copy.get("done") is False:
            if copied is None:
                copy["done"] = True             # * plus aucune origine reconnue (etat d'une version anterieure)
            elif "until_ns" not in copy:
                copy.update({"paths": list(self.info.get("copy_paths") or []), "until_ns": self.now_ns or time.time_ns()})
        self._copied = copied if (copy or {}).get("done") is False else None

    # ------------------------------------------------------------------ identite
    @property
    def session_id(self) -> str | None:
        return self.info.get("session_id")

    @property
    def agent_id(self) -> str | None:
        return self.info.get("agent_id")

    @property
    def agent_type(self) -> str | None:
        return (self.info.get("agent_type") or "subagent") if self.agent_id else None

    def _project(self) -> str | None:
        return self.st.get("project") or self.st.get("cwd")

    def _count(self, key: str) -> None:
        c = self.st["counts"]
        c[key] = c.get(key, 0) + 1

    # ------------------------------------------------------------------ fabrication d'evenements
    def _eid(self, *parts: Any) -> str:
        head = ["transcript", str(self.session_id), self.agent_id or "main"]
        return P.sha256_hex("|".join([*head, *[str(x) for x in parts]]).encode("utf-8"))[:32]

    def _finish(self, ev: dict[str, Any], ns: int | None, eid: str) -> None:
        from agentwatch.collector.ingest import sanitize_event
        ev["source"] = S.SOURCE_IMPORT
        ev["client"] = CLIENT_CLAUDE_CODE
        ev["event_id"] = eid
        # * Heure du transcript (jamais celle de l'import) : a defaut, celle de la derniere ligne datee.
        ns = ns if ns is not None else self.st.get("last_ns")
        if ns is not None:
            ev["received_time_ns"] = ns
            ev["received_time"] = S.now_iso(ns / 1e9)
        ev["client_version"] = ev.get("client_version") or self.st.get("version")
        ev["evidence"]["import_source"] = SOURCE
        if self._src is not None:
            ev["evidence"]["source"] = dict(self._src)
        if self._inh and ev.get("phase") not in _NOT_INHERITED:
            ev["evidence"]["inherited_from_parent"] = True
        self.events.append(sanitize_event(ev, self.key, self.cfg))

    def _marker(self, phase: str, ns: int | None, eid_parts: tuple[Any, ...], meta: dict[str, Any] | None = None,
                hook_name: str | None = None, model: str | None = None, evidence: dict[str, Any] | None = None) -> None:
        ev = S.empty_event()
        ev.update({"phase": phase, "session_id": self.session_id, "agent_id": self.agent_id, "agent_type": self.agent_type,
                   "turn_id": self.st.get("turn"), "model": model or self.st.get("model"), "cwd": self.st.get("cwd"),
                   "project_dir": self._project(), "hook_event_name": hook_name or f"transcript:{phase}"})
        if meta is not None:
            ev["session_meta"] = meta
        if evidence:
            ev["evidence"].update(evidence)
        self._finish(ev, ns, self._eid(phase, *eid_parts))

    def _message_meta(self, role: str, text: str, extra: dict[str, Any]) -> dict[str, Any]:
        """Memes cles que les marqueurs de message des rollouts Codex (detecteur F, echanges entre agents)."""
        sigs: list[str | None] = []
        with_sig = role in ("user", "agent_instruction", "agent")
        sig = None
        if with_sig:
            sig = _SIGS.get(self.key)
            if sig is None:
                sig = _SIGS[self.key] = R.signature_params(self.key)
        paras, chars, sizes = R.paragraph_fingerprints(text, self.fp, sig, sigs)
        meta = {"role": role, "chars": chars, "paragraphs": paras, "paragraph_chars": sizes, "turn_id": self.st.get("turn"),
                **{k: v for k, v in extra.items() if v is not None}}
        if with_sig and any(sigs):
            meta["paragraph_sigs"] = sigs
        if with_sig and R.is_json_object(text):
            meta["json_object"] = True
        if role == "assistant" and text:
            meta["declared"] = R.declared_intents(text)
        return meta

    def _message(self, role: str, text: str, ns: int | None, eid_parts: tuple[Any, ...], extra: dict[str, Any]) -> None:
        self.st["messages"] += 1
        self._marker(S.PHASE_MESSAGE, ns, eid_parts, self._message_meta(role, text, extra), "transcript:message")

    # ------------------------------------------------------------------ lecture
    def read_new_lines(self, max_line: int = MAX_LINE_BYTES, max_bytes: int = 0) -> dict[str, Any]:
        """Lignes completes apres l'octet deja lu. Un fichier plus court que cet octet (tronque ou remplace) est relu
        en entier : identifiants stables, aucun doublon utile. Une ligne de plus de `max_line` octets est sautee et
        comptee ; une ligne incomplete (ecriture en cours) est relue au prochain passage.

        # * `max_bytes` (> 0) : passage borne (collecteur continu, rattrapage d'un gros fichier par tranches). La
        #   lecture s'arrete a la premiere fin de ligne au-dela, `more` le signale et la suite est lue au passage
        #   suivant ; comme pour une ligne en cours d'ecriture, la derniere requete reste ouverte (`tail_partial`)."""
        out = {"lines": 0, "bytes": 0, "reset": False, "more": False}
        path = longpath(self.info["path"])
        start = int(self.st.get("offset") or 0)
        if os.path.getsize(path) < start:
            self.st = _init_state(None)
            self._init_copy()
            start, out["reset"] = 0, True
        pos, partial = start, False
        with open(path, "rb") as fh:
            fh.seek(start)
            while True:
                if max_bytes and pos - start >= max_bytes:
                    partial = out["more"] = True
                    break
                line = fh.readline(max_line + 1)
                if not line:
                    break
                if len(line) > max_line and not line.endswith(b"\n"):
                    skipped = _skip_rest(fh, len(line))
                    if skipped is None:
                        partial = True
                        break
                    self.st["line_no"] += 1
                    self._count("<ligne trop longue, ignoree>")
                    pos += skipped
                    continue
                if not line.endswith(b"\n"):
                    partial = True
                    break
                self.feed(line, pos)
                pos += len(line)
                out["lines"] += 1
        self.st["offset"] = pos
        self.st["tail_partial"] = partial
        self._more = out["more"]
        out["bytes"] = pos - start
        return out

    def feed(self, raw: bytes, offset: int) -> None:
        """Traite une ligne complete (octets) situee a `offset` dans le fichier. Une ligne au format inattendu (champ
        d'un autre type que celui observe) est comptee (`bad_lines`, la premiere notee) et sautee, jamais fatale."""
        try:
            self._feed(raw, offset)
        except _LINE_ERRORS as exc:
            self.st["bad_lines"] += 1
            self.new_bad_lines += 1
            self._count("<ligne au format inattendu, ignoree>")
            if self.st["bad_line"] is None:
                self.st["bad_line"] = {"line": self.st["line_no"], "error": type(exc).__name__}
        finally:
            self._inh = False

    def _feed(self, raw: bytes, offset: int) -> None:
        self.st["line_no"] += 1
        self._src = {"file": os.path.basename(self.info["path"]), "line": self.st["line_no"], "offset": offset}
        try:
            o = json.loads(raw)
        except ValueError:
            self._count("<ligne JSON invalide>")
            return
        if not isinstance(o, dict):
            self._count("<ligne JSON non objet>")
            return
        t = o.get("type")
        ns = iso_to_ns(o.get("timestamp"))
        if self._copied is not None:
            self._check_copied(o, ns)
        if ns is not None:
            self.st["last_ns"] = ns
            if self.st["first_ns"] is None:
                self.st["first_ns"] = ns
        if t in ("assistant", "user", "attachment", "system"):
            if o.get("isSidechain") is True and not self.agent_id:
                self._count("<ligne de sous-agent dans le fil principal>")   # ? anciennes versions : jamais vu ici
                return
            self._note_context(o)
        if t == "assistant":
            self._on_assistant(o, ns, offset)
        elif t == "user":
            self._on_user(o, ns)
        elif t == "attachment":
            self._on_attachment(o.get("attachment"), o, ns)
        elif t == "system" and o.get("subtype") == "compact_boundary":
            self._on_compact(o, ns)
        elif t == "queue-operation" and o.get("operation") == "enqueue" and isinstance(o.get("content"), str) \
                and _NOTIFICATION in o["content"]:
            self._on_task_notification(o["content"], ns, "queue")
            self._count(f"ligne {t}")
        elif t == "api-request" and isinstance(o.get("id"), str) and ns is not None:
            api = self.st["api"]
            api[o["id"]] = ns
            for k in list(api)[:-_MAX_API]:
                del api[k]
        else:
            self._count(f"ligne {t}" + (f":{o.get('subtype')}" if t == "system" else ""))

    def _check_copied(self, o: dict[str, Any], ns: int | None) -> None:
        """Ligne recopiee de l'historique d'une session anterieure (uuid connu) : `_inh` le temps de la ligne. Chaque
        ligne est cherchee, meme apres une requete propre.
        # ! S'arreter a la premiere requete inconnue comptait deux fois toute la suite de la copie : constate, une
        #   requete propre en 28e position de 89af983b, lu comme une copie, y faisait recompter 126 requetes communes
        #   (43 088 728 tokens). La copie est finie a la premiere ligne datee d'apres le moment ou elle a ete decidee
        #   (`until_ns`) : une ligne recopiee garde l'heure de son origine, anterieure a la naissance du fichier."""
        copy = self.st["copy"]
        if copy is None:                     # * etat remis a zero (fichier tronque) : plus de copie suivie
            self._copied = None
            return
        uuid = o.get("uuid")
        if isinstance(uuid, str) and uuid in (self._copied or ()):
            self._inh = True
            copy["lines"] += 1
            return
        until = copy.get("until_ns")
        if until is not None and ns is not None and ns > until:
            copy["done"] = True
            self._copied = None

    def _note_context(self, o: dict[str, Any]) -> None:
        for field, key in (("cwd", "cwd"), ("gitBranch", "branch"), ("version", "version"), ("entrypoint", "entrypoint")):
            v = _str(o.get(field))
            if v:
                self.st[key] = v
        if self.st["project"] is None and self.st["cwd"]:
            self.st["project"] = self.st["cwd"]

    # ------------------------------------------------------------------ requetes
    def _on_assistant(self, o: dict[str, Any], ns: int | None, offset: int) -> None:
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        model = _str(msg.get("model"))
        if model == "<synthetic>":
            # * Message local du client (erreur d'API, refus) : aucune requete, aucun resultat consomme.
            self._count("<message assistant local (synthetic)>")
            return
        rid = _str(o.get("requestId")) or _str(msg.get("id")) or _str(o.get("uuid"))
        if rid is None:
            self._count("<ligne assistant sans identifiant>")
            return
        req = self.st["req"]
        if req is None or req["rid"] != rid:
            if rid in self.st["closed"]:
                self._count("<bloc d'une requete deja close>")     # ? jamais vu : copie ou bloc tardif, ignore
                return
            if req is not None:
                self.close_request()
            req = self.st["req"] = {"rid": rid, "model": model, "first_ns": ns, "last_ns": ns, "ref": _str(o.get("requestRef")),
                                    "last": None, "term": None, "stop": None, "tools": [], "consumed": self.st["pending"],
                                    "turn": self.st.get("turn"), "window": self.st["window"], "inh": self._inh}
            self.st["pending"] = []
            self.st["first_rid"] = self.st["first_rid"] or rid
            if model:
                self.st["model"] = model
            if not self.st["started"]:
                self._start_marker()
        req["last_ns"] = ns if ns is not None else req["last_ns"]
        obs = _observation(msg)
        req["last"] = obs
        if obs["terminal"]:
            req["term"] = obs
        req["stop"] = _str(msg.get("stop_reason")) or req["stop"]
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        for i, b in enumerate(content):
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                self._on_tool_use(b, req, ns, offset)
            elif b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                self._message("assistant", b["text"], ns, ("assistant", o.get("uuid"), i),
                              {"message_id": _str(o.get("uuid")), "request_id": rid})

    def close_request(self) -> None:
        """Clot la requete ouverte : releve par requete (C1), parts d'emission et de consommation (C2), fin de tour."""
        req = self.st["req"]
        if req is None:
            return
        self.st["req"] = None
        closed = self.st["closed"]
        closed.append(req["rid"])
        del closed[:-_MAX_CLOSED]
        if req.get("inh"):
            # * Requete recopiee d'une session anterieure : deja comptee dans son transcript d'origine (ni releve, ni
            #   total, ni part par appel).
            self.st["copy"]["requests"] += 1
            for cid, _w, _known in req["consumed"]:
                self.st["emit"].pop(cid, None)
            return
        obs = req.get("term") or req.get("last") or _observation({})
        vals = {k: (None if k in obs["mismatch"] else v) for k, v in obs["u"].items()}
        idx = self.st["requests"]
        self.st["requests"] += 1
        self._add_totals(vals, obs["w"])
        ns0 = req.get("first_ns")
        self.st["first_req_ns"] = self.st["first_req_ns"] or ns0
        self.st["last_req_ns"] = req.get("last_ns") or self.st["last_req_ns"]
        inp, cw, cr, out = vals["input"], vals["cache_write"], vals["cache_read"], vals["output"]
        total_in = inp + cw + cr if None not in (inp, cw, cr) else None
        api_ns = self.st["api"].pop(req["ref"], None) if req.get("ref") else None
        usage = {"scope": "response", "source": SOURCE, "thread_id": self.session_id, "agent_id": self.agent_id,
                 "format": "claude_message", "index": idx, "response_id": req["rid"], "window": req.get("window", self.st["window"]),
                 "consumed_outputs": len(req["consumed"]), "emitted_calls": len(req["tools"]),
                 "input_tokens": total_in, "cached_input_tokens": cr, "cache_write_input_tokens": cw,
                 "cache_write_5m": obs["w"][0], "cache_write_1h": obs["w"][1], "output_tokens": out,
                 "reasoning_output_tokens": 0, "stop_reason": req.get("stop"), "service_tier": obs.get("tier"),
                 "latency_ms": (max(0, (req["last_ns"] - api_ns) // 1_000_000) if api_ns and req.get("last_ns") else None)}
        ev = S.empty_event()
        ev.update({"phase": S.PHASE_USAGE, "session_id": self.session_id, "agent_id": self.agent_id, "agent_type": self.agent_type,
                   "turn_id": req.get("turn"), "model": req.get("model"), "hook_event_name": "transcript_response_usage",
                   "cwd": self.st.get("cwd"), "project_dir": self._project(), "usage": usage})
        ev["evidence"]["usage_basis"] = "terminal" if req.get("term") else "last_block_without_stop_reason"
        if obs["mismatch"]:
            ev["evidence"]["usage_conflicts"] = obs["mismatch"]
        if any(v is not None for v in obs["u"].values()):
            self._finish(ev, ns0, self._eid("usage", req["rid"]))
        else:
            # ! Aucun compteur ecrit : pas de releve (un releve vide se lirait comme zero) ; la requete reste comptee
            #   dans le total du fil (`usage_coverage.missing_requests`). Jamais vu dans les transcripts reels.
            self._count("<requete sans usage ecrit>")
        self._emission(req, out, total_in, cr)
        self._consumption(req, idx, inp, cw, cr)
        if (not self.agent_id and req.get("stop") in _FINAL_STOPS
                and not self._covered("turn_end", req.get("turn"), req.get("last_ns"))):
            self._marker(S.PHASE_TURN_END, req.get("last_ns"), ("turn_end", req["rid"]), {"stop_reason": req["stop"]},
                         model=req.get("model"))

    def _covered(self, kind: str, key: str | None, ns: int | None) -> bool:
        """Marqueur deja ecrit par les hooks de la session (voir HookSeen.covers) ; sans hooks : non."""
        if self.hooks is None:
            return False
        return self.hooks.covers(kind, key, ns) if isinstance(self.hooks, HookSeen) else True

    def _add_totals(self, vals: dict[str, int | None], split: list[int | None]) -> None:
        t = self.st["totals"]
        t["requests"] += 1
        t["complete"] += all(v is not None for v in vals.values())
        for k, v in vals.items():
            if v is not None:
                t["fields"][k] += 1
                t["sum"][k] += v
        if split[0] is not None and split[1] is not None:
            t["w5"] += split[0]
            t["w1"] += split[1]
            t["w_known"] += 1

    def _emission(self, req: dict[str, Any], out: int | None, total_in: int | None, cached: int | None) -> None:
        """Part de la sortie de la requete pour chacun de ses appels, au prorata des octets de leur entree."""
        tools = req["tools"]
        if not tools:
            return
        parts = R.split_exact(out, [max(1, n) for _, n in tools]) if out is not None else [None] * len(tools)
        emit = self.st["emit"]
        for (cid, _n), part in zip(tools, parts):
            emit[cid] = [req["rid"], part, total_in, cached, len(tools), req.get("model")]
        for k in list(emit)[:-_MAX_EMIT]:
            del emit[k]

    def _consumption(self, req: dict[str, Any], idx: int, inp: int | None, cw: int | None, cr: int | None) -> None:
        """Entree non mise en cache de la requete partagee entre les resultats qu'elle a lus (prorata des tailles)."""
        consumed = req["consumed"]
        if not consumed:
            return
        weights = [max(1, int(w)) for _, w, _known in consumed]
        n = len(consumed)
        uncached = R.split_exact(inp + cw, weights) if inp is not None and cw is not None else [None] * n
        cached = R.split_exact(cr, weights) if cr is not None else [None] * n
        writes = R.split_exact(cw, weights) if cw is not None else [None] * n
        for (cid, _w, known), a, b, c in zip(consumed, uncached, cached, writes):
            emit = self.st["emit"].pop(cid, None)
            if not known:
                self._count("<resultat sans appel connu (part non attribuee)>")
                continue
            self._allocation(cid, req, idx, n, a, b, c, emit)

    def _allocation(self, cid: str, req: dict[str, Any], idx: int, siblings: int, uncached: int | None, cached: int | None,
                    write: int | None, emit: list[Any] | None) -> None:
        emit = emit if isinstance(emit, list) and len(emit) == 6 else [None, None, None, None, None, None]
        hook = (self.hooks or {}).get(cid)
        ev = S.empty_event()
        ev.update({"phase": S.PHASE_OBSERVATION, "session_id": self.session_id, "call_id": cid,
                   "agent_id": hook["agent"] if hook else self.agent_id, "agent_type": None if hook else self.agent_type,
                   "hook_event_name": "transcript_usage", "model": emit[5] or req.get("model"),
                   "usage": {"scope": "call", "source": SOURCE, "uncached_input_tokens": uncached, "output_tokens": emit[1],
                             "cached_input_tokens": cached, "cache_write_input_tokens": write,
                             "emitter_request_id": emit[0], "consumer_request_id": req["rid"], "consumer_index": idx,
                             "window": req.get("window", self.st["window"]), "siblings": siblings, "emitter_siblings": emit[4],
                             # * Entree totale de la requete EMETTRICE (non partagee, dont cache) : le contexte relu pour
                             #   decider cet appel. A compter une fois par requete (emitter_request_id).
                             "emitter_input_tokens": emit[2], "emitter_cached_input_tokens": emit[3], "method": METHOD}})
        ev["evidence"]["allocation_correlation"] = {
            "emission_rule": "tool_use_blocks_of_request", "consumption_rule": "first_request_with_different_requestId_after_result",
            "weights": "model_visible_result_bytes", "semantics": "rule_based_allocation_not_tool_marginal_cost"}
        if hook:
            self.st["calls_from_hooks"] += 1
        self.st["allocations"] += 1
        self._finish(ev, req.get("first_ns"), self._eid("allocation", cid, req["rid"]))

    def finish_pass(self, now_ns: int, idle_ns: int = REQUEST_IDLE_NS, fallback_ns: int | None = None) -> None:
        """Fin d'un passage : evenements retenus (`_held`) dont le delai est passe, puis la derniere requete, close
        seulement si le fichier est inactif depuis `idle_ns` (sinon ses blocs peuvent encore arriver) ; un debut de
        session sans requete est alors ecrit sans modele. Inactivite mesuree par l'heure de la derniere ligne datee, a
        defaut `fallback_ns` (date du fichier).
        # * Une derniere ligne restee incomplete aussi longtemps ne s'achevera plus (client arrete en pleine ecriture) :
        #   la requete est close quand meme. Une lecture bornee par `max_bytes` n'est pas la fin du fichier : rien."""
        self.release_held(now_ns)
        if self._more:
            return
        last = self.st.get("last_ns") or fallback_ns
        if last is None or now_ns - last <= idle_ns:
            return
        if self.st["req"] is not None:
            self.close_request()
        if not self.st["started"] and self.st["first_ns"] is not None:
            self._start_marker()

    def is_open(self) -> bool:
        """Requete ouverte, ou debut de session pas encore ecrit : un passage ulterieur peut avoir a les clore."""
        return self.st["req"] is not None or (not self.st["started"] and self.st["first_ns"] is not None)

    def held_since(self) -> int | None:
        """Heure de la plus ancienne ligne dont un evenement est retenu (`_held`), ou None."""
        return min((int(h[2]) for h in self.st["held"]), default=None)

    # ------------------------------------------------------------------ debut de session / sous-agent
    def _start_marker(self) -> None:
        self.st["started"] = True
        ns = self.st["first_ns"]
        if self._covered("subagent_start" if self.agent_id else "session_start", self.agent_id, ns):
            return       # * les hooks ont leur SessionStart / SubagentStart : pas de doublon (contrat C4)
        src, self._src = self._src, None
        base = {"model": self.st.get("model"), "client_version": self.st.get("version"),
                "entrypoint": self.st.get("entrypoint"), "git_branch": self.st.get("branch")}
        if self.agent_id:
            # * Chemin relatif au dossier des projets, comme le SubagentStop des hooks (cle masquee et bornee a l'ecriture).
            meta = {"agent_id": self.agent_id, "agent_type": self.agent_type, "depth": self.info.get("spawn_depth"),
                    "parent_tool_use_id": self.info.get("parent_tool_use_id"), "agent_transcript_path": self.info.get("rel"), **base}
            self._marker(S.PHASE_SUBAGENT_START, ns, ("start",), meta, "transcript:subagent_start")
        else:
            meta = {"start_type": "transcript", "transcript_path": self.info.get("path"), **base}
            self._marker(S.PHASE_SESSION_START, ns, ("start",), meta, "transcript:session_start")
        self._src = src

    # ------------------------------------------------------------------ appels d'outils
    def _hook(self, cid: str) -> dict[str, Any] | None:
        return self.hooks.get(cid) if self.hooks else None

    def _payload(self, cid: str, call: dict[str, Any], tool_input: Any) -> dict[str, Any]:
        hook = self._hook(cid)
        agent = hook["agent"] if hook else self.agent_id
        return {"session_id": self.session_id, "prompt_id": call.get("turn"), "agent_id": agent,
                "agent_type": self.agent_type if agent == self.agent_id else None, "cwd": self.st.get("cwd"),
                "model": call.get("model"), "tool_name": call.get("tool"), "tool_use_id": cid, "tool_input": tool_input}

    def _adapt(self, payload: dict[str, Any]) -> dict[str, Any]:
        ev = self.adapter.parse_hook_payload(payload, self._ctx_cls(self.cfg, self.fp, self._project()))
        ev["evidence"].pop("payload_keys", None)
        return ev

    def _on_tool_use(self, b: dict[str, Any], req: dict[str, Any], ns: int | None, offset: int) -> None:
        cid = _str(b.get("id"))
        if cid is None:
            self._count("<tool_use sans identifiant>")
            return
        if cid in self.st["calls"] or any(c == cid for c, _ in req["tools"]):
            self._count("<tool_use repete>")
            return
        name = _str(b.get("name"))
        inp = b.get("input")
        req["tools"].append([cid, INV.json_bytes(inp)])
        call = {"tool": name, "ns": ns, "rid": req["rid"], "model": req.get("model") or self.st.get("model"),
                "off": offset, "turn": self.st.get("turn")}
        self.st["calls"][cid] = call
        self._inputs[cid] = inp
        self.st["calls_seen"] += 1
        hook = self._hook(cid)
        if not (hook and hook.get("start")) and not self._held(cid, "start", ns, call):
            self._start_event(cid, call, ns, inp)
        arg = _MESSAGE_ARGS.get(name or "")
        text = inp.get(arg) if arg and isinstance(inp, dict) else None
        if isinstance(text, str) and text.strip():
            target = inp.get("subagent_type") or inp.get("to") or inp.get("recipient")
            self._message("agent_instruction", text, ns, ("instruction", cid),
                          {"message_id": cid, "tool": name, "target": str(target)[:120] if isinstance(target, str) else None,
                           **R.payload_facts(text, self.fp)})

    def _start_event(self, cid: str, call: dict[str, Any], ns: int | None, tool_input: Any) -> None:
        """Debut d'un appel. Appel encore ouvert : l'evenement rendu par l'adaptateur est garde en memoire pour sa fin
        (`_starts` : payload hors entree, projet, entree absente, copie de l'evenement ; jamais dans l'etat), qui ne lit
        alors que la reponse (`_end_event`)."""
        payload = self._payload(cid, call, tool_input)
        ev = self._adapt({**payload, "hook_event_name": "PreToolUse"})
        if cid in self.st["calls"] and len(self._starts) < _MAX_STARTS:
            payload["tool_input"] = None
            self._starts[cid] = (payload, self._project(), tool_input is None, _tree_copy(ev))
        self._finish(ev, ns, self._eid("start", cid))

    def _held(self, cid: str, kind: str, ns: int | None, call: dict[str, Any]) -> bool:
        """Session suivie par les hooks, lances en arriere-plan : l'evenement du hook peut arriver apres la lecture du
        transcript. Un debut ou une fin que les hooks n'ont pas encore ecrit est donc retenu (`st["held"]` : identifiant,
        heure et octet de sa ligne, jamais son contenu) jusqu'a `hold_ns` apres l'heure de sa ligne, puis ecrit seulement
        si les hooks ne l'ont toujours pas (`release_held`). Rend True s'il est retenu."""
        if (self.hooks is None or not self.hold_ns or self._inh or ns is None or self.now_ns is None
                or not -self.hold_ns < self.now_ns - ns < self.hold_ns or len(self.st["held"]) >= _MAX_HELD):
            return False     # * ligne plus ancienne que le delai (ou datee dans le futur : horloge decalee) : ecrite
        src = self._src or {}
        self.st["held"].append([cid, kind, ns, src.get("offset"), src.get("line"), dict(call)])
        return True

    def release_held(self, now_ns: int) -> None:
        """Evenements retenus dont le delai est passe : ecrits, sauf ceux que les hooks ont ecrits entre-temps."""
        keep: list[list[Any]] = []
        for item in self.st["held"]:
            cid, kind, ns, off, line, call = item
            if now_ns - int(ns) < self.hold_ns:
                keep.append(item)
                continue
            hook = self._hook(cid)
            if hook and hook.get(kind):
                self._count("<evenement retenu, ecrit entre-temps par les hooks>")
                continue
            self._src = {"file": os.path.basename(self.info["path"]), "line": line, "offset": off}
            if kind == "start":
                self._start_event(cid, call, ns, self._tool_input(cid, call))
            else:
                self._replay_end(cid, call, off, ns)
        self.st["held"] = keep
        self._src = None

    def _replay_end(self, cid: str, call: dict[str, Any], off: Any, ns: int | None) -> None:
        """Fin retenue : son resultat est relu dans sa ligne du transcript (rien n'a ete garde)."""
        o = self._line_at(off)
        msg = o.get("message") if isinstance(o, dict) and isinstance(o.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        b = next((x for x in content if isinstance(x, dict) and x.get("type") == "tool_result" and x.get("tool_use_id") == cid), None)
        if b is None:
            self._count("<resultat retenu introuvable a la relecture>")
            return
        text, images, docs = result_parts(b.get("content"))
        self._end_event(cid, call, b, o, ns, text, len(text.encode("utf-8", errors="surrogatepass")), images, docs)

    def _line_at(self, off: Any) -> Any:
        """Ligne du transcript a l'octet `off`, decodee ; None si illisible."""
        try:
            with open(longpath(self.info["path"]), "rb") as fh:
                fh.seek(int(off or 0))
                return json.loads(fh.readline(MAX_LINE_BYTES))
        except (OSError, ValueError, TypeError, RecursionError):
            return None

    def _tool_input(self, cid: str, call: dict[str, Any]) -> Any:
        """Entree d'un appel : lue pendant ce passage, sinon relue dans sa ligne du transcript (jamais gardee dans l'etat)."""
        if cid in self._inputs:
            return self._inputs.pop(cid)
        o = self._line_at(call.get("off"))
        msg = o.get("message") if isinstance(o, dict) and isinstance(o.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        return next((b.get("input") for b in content if isinstance(b, dict) and b.get("id") == cid), None)

    def _on_user(self, o: dict[str, Any], ns: int | None) -> None:
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        content = msg.get("content")
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
        prompt_id = _str(o.get("promptId"))
        if results:
            if prompt_id:
                self.st["turn"] = prompt_id
            for b in results:
                self._on_result(b, o, ns)
            return
        text, images = _user_text(content)
        if not text.strip() and not images:
            self._count("<message user vide>")
            return
        if _NOTIFICATION in text:
            self._on_task_notification(text, ns, "user")
        if text.lstrip().startswith(_INTERRUPT):
            # * Les hooks n'ecrivent aucune interruption : le transcript est la seule source, avec ou sans hooks.
            self._marker(S.PHASE_INTERRUPT, ns, ("interrupt", o.get("uuid")),
                         {"kind": "user_interrupt", "during_tool_use": "tool use" in text[:80]})
            return
        role, origin = self._user_role(o, text)
        if role is None:
            self._count(f"<message user non transmis au modele ({origin})>")
            return
        if prompt_id and prompt_id != self.st.get("turn"):
            self.st["turn"] = prompt_id
            if not self.agent_id and not self._covered("turn_start", prompt_id, ns):
                self._marker(S.PHASE_TURN_START, ns, ("turn_start", prompt_id), {"origin": origin},
                             evidence={"prompt_chars": len(text)})
        extra: dict[str, Any] = {"message_id": _str(o.get("uuid")), "origin": origin, "images": images or None}
        body = text
        if role in ("user", "agent") and isinstance(content, list):
            human, injected = R.split_injected(content)
            body = "\n\n".join(human)
            extra.update({"injected_chars": sum(len(x) for x in injected) or None, "injected_blocks": len(injected) or None})
        if role == "agent":
            extra.update(R.payload_facts(body, self.fp))
        self._message(role, body, ns, ("message", o.get("uuid")), extra)

    def _user_role(self, o: dict[str, Any], text: str) -> tuple[str | None, str]:
        """(role du marqueur, origine) d'un message `user` sans resultat d'outil ; role None : jamais envoye au modele."""
        if o.get("isVisibleInTranscriptOnly") is True:
            return None, "transcript_only"
        if o.get("isCompactSummary") is True:
            return "context", "compact_summary"
        if o.get("isMeta") is True:
            return "context", "meta"
        origin, source = _str(o.get("turnOrigin")), _str(o.get("promptSource"))
        if origin == "peer":
            return "agent", "peer"
        if self.agent_id:
            return "agent", origin or "parent_or_workflow"
        head = text.lstrip()[:40]
        for prefix, label in (("<task-notification", "task_notification"), ("<command-", "command"),
                              ("<local-command", "command"), ("<system-reminder", "system_reminder")):
            if head.startswith(prefix):
                return "context", label
        if origin in ("task_notification", "system", "host_synthetic", "scheduled") or source == "system":
            return "context", origin or source or "system"
        return "user", origin or source or "human"

    def _on_result(self, b: dict[str, Any], o: dict[str, Any], ns: int | None) -> None:
        cid = _str(b.get("tool_use_id"))
        text, images, docs = result_parts(b.get("content"))
        tbytes = len(text.encode("utf-8", errors="surrogatepass"))
        call = self.st["calls"].pop(cid, None) if cid else None
        # * Resultat recopie : sa part revient a la session d'origine, pas a la requete propre qui le relirait.
        self.st["pending"].append([cid, tbytes + (images + docs) * R.IMAGE_WEIGHT_CHARS, call is not None and not self._inh])
        if call is None:
            self._count("<resultat sans tool_use connu>")
            return
        hook = self._hook(cid)
        if (hook and hook.get("end")) or self._held(cid, "end", ns, call):
            self._inputs.pop(cid, None)
            self._starts.pop(cid, None)
            return
        self._end_event(cid, call, b, o, ns, text, tbytes, images, docs)

    def _end_event(self, cid: str, call: dict[str, Any], b: dict[str, Any], o: dict[str, Any], ns: int | None,
                   text: str, tbytes: int, images: int, docs: int) -> None:
        tur = o.get("toolUseResult")
        payload = self._payload(cid, call, None)
        # * Debut adapte pendant ce passage, dans le meme contexte : l'entree n'est ni relue ni analysee une 2e fois
        #   (outil, empreinte, parametres, cible, commande shell : resultat identique). Sinon (fin lue a un passage
        #   suivant, debut ecrit par les hooks ou retenu) : entree relue dans sa ligne et chemin complet.
        start = self._starts.pop(cid, None)
        if start is not None and (start[0] != payload or start[1] != self._project()):
            start = None
        if start is not None:
            self._inputs.pop(cid, None)
            missing = start[2]
        else:
            payload["tool_input"] = self._tool_input(cid, call)
            missing = payload["tool_input"] is None
        if b.get("is_error") is True:
            payload.update({"hook_event_name": "PostToolUseFailure", "error": text or (tur if isinstance(tur, str) else None),
                            "is_interrupt": text.lstrip().startswith(_INTERRUPT)})
        else:
            payload.update({"hook_event_name": "PostToolUse", "tool_response": tur if tur is not None else b.get("content")})
        if start is not None:
            ev = self.adapter.parse_tool_end(start[3], payload, self._ctx_cls(self.cfg, self.fp, self._project()))
            ev["evidence"].pop("payload_keys", None)
        else:
            ev = self._adapt(payload)
        if missing:
            ev["warnings"].append("tool_input not found again in the transcript")
        # * Taille lue par le modele (le contenu du bloc), pas la reponse structuree de l'outil.
        ev["output_size_bytes"], ev["output_size_source"] = tbytes, "transcript_tool_result_content"
        ev["evidence"].update({"text_chars": len(text), "image_parts": images or None, "document_parts": docs or None})
        if b.get("is_error") is True:
            ev["evidence"]["status_basis"] = ev["evidence"].get("status_basis") or "transcript tool_result is_error=true"
        elif str(ev["evidence"].get("status_basis") or "").startswith("PostToolUse implies success"):
            ev["evidence"]["status_basis"] = "transcript tool_result without is_error"
        if _str(o.get("toolDenialKind")):
            ev["evidence"]["denial_kind"] = o["toolDenialKind"][:60]
        if ev.get("duration_ms") is None and call.get("ns") is not None and ns is not None:
            ev["duration_ms"], ev["duration_source"] = max(0, (ns - call["ns"]) // 1_000_000), DURATION_TRANSCRIPT
        if call.get("tool") in _AGENT_TOOLS:
            self._agent_end(cid, ev, tur, ns)
        self._finish(ev, ns, self._eid("end", cid))

    def _agent_end(self, cid: str, ev: dict[str, Any], tur: Any, ns: int | None) -> None:
        """Appel Agent/Task : lien vers le sous-agent (toolUseResult.agentId, sinon fichier .meta.json) ; son usage de
        derniere requete passe en preuve, pour que la part calculee de l'appel (C2) s'applique."""
        if isinstance(ev.get("usage"), dict) and ev["usage"].get("scope") == "agent":
            ev["evidence"]["spawned_agent_usage"] = ev["usage"]
            ev["usage"] = None
        spawned = ev["evidence"].get("spawned_agent_id")
        if spawned:
            ev["evidence"]["spawned_agent_link"] = "toolUseResult.agentId"
        elif (self.info.get("spawned") or {}).get(cid):
            spawned = ev["evidence"]["spawned_agent_id"] = self.info["spawned"][cid]
            ev["evidence"]["spawned_agent_link"] = "agent meta toolUseId"
        if spawned and isinstance(tur, dict) and tur.get("status") == "async_launched":
            # * Agent d'arriere-plan : sa fin viendra par une notification de tache (`_on_task_notification`).
            launched = self.st.setdefault("launched", {})
            launched[cid] = spawned
            for k in list(launched)[:-_MAX_NOTIFIED]:
                del launched[k]
        if (spawned and isinstance(tur, dict) and tur.get("status") == "completed"
                and not self._covered("subagent_stop", spawned, ns)):
            stop = S.empty_event()
            stop.update({"phase": S.PHASE_SUBAGENT_STOP, "session_id": self.session_id, "agent_id": spawned,
                         "agent_type": _str(tur.get("agentType")), "hook_event_name": "transcript:subagent_stop",
                         "session_meta": {"agent_id": spawned, "agent_type": _str(tur.get("agentType")),
                                          "parent_tool_use_id": cid}})
            self._finish(stop, ns, self._eid("subagent_stop", cid))

    def _on_task_notification(self, text: str, ns: int | None, form: str) -> None:
        """Fin d'un sous-agent lance en arriere-plan (reponse Agent `async_launched`) : la notification de tache que le
        client ecrit dans le fil lanceur (`<tool-use-id>` de l'appel Agent, `<status>` terminal) devient son
        SubagentStop, comme la reponse `completed` d'un agent au premier plan (`_agent_end`).

        # ! Constate le 2026-12-11 : les 13 agents d'arriere-plan de 110b9991 (et celui de 430e9532) finissaient
        #   `not_observed`, leur seule fin ecrite etant cette notification.
        # * Une meme notification parait sous plusieurs formes (file d'attente, piece jointe, message) : un arret par
        #   notification, compte par forme. Un agent repris notifie de nouveau : nouvel arret.
        """
        if self._inh:
            return
        for chunk in text.split(_NOTIFICATION)[1:]:
            body = chunk.split(_NOTIFICATION_END, 1)[0]
            cid, status = _tag(body, "tool-use-id"), _tag(body, "status")
            if not cid or status not in _TERMINAL_TASK:
                continue
            agent = (self.st.get("launched") or {}).get(cid) or (self.info.get("spawned") or {}).get(cid)
            if not agent:
                continue      # * tache d'arriere-plan qui n'est pas un agent (commande, workflow)
            seen = self.st["notified"].setdefault(cid, {})
            seen[form] = seen.get(form, 0) + 1
            if seen[form] <= seen.get("stops", 0):
                continue      # * notification deja vue sous une autre forme
            seen["stops"] = seen[form]
            for k in list(self.st["notified"])[:-_MAX_NOTIFIED]:
                del self.st["notified"][k]
            if self._covered("subagent_stop", agent, ns):
                continue
            stop = S.empty_event()
            stop.update({"phase": S.PHASE_SUBAGENT_STOP, "session_id": self.session_id, "agent_id": agent,
                         "hook_event_name": "transcript:task_notification",
                         "session_meta": {"agent_id": agent, "parent_tool_use_id": cid, "task_status": status}})
            self._finish(stop, ns, self._eid("subagent_stop", cid, "notification", seen["stops"]))

    # ------------------------------------------------------------------ compaction et contexte
    def _on_compact(self, o: dict[str, Any], ns: int | None) -> None:
        self.st["window"] += 1
        if self._covered("compact", None, ns):
            return
        cm = o.get("compactMetadata") if isinstance(o.get("compactMetadata"), dict) else {}
        self._marker(S.PHASE_COMPACT_END, ns, ("compact", o.get("uuid") or self.st["line_no"]),
                     {"compact_type": _str(cm.get("trigger")), "pre_tokens": as_count(cm.get("preTokens")),
                      "post_tokens": as_count(cm.get("postTokens")), "duration_ms": as_count(cm.get("durationMs")),
                      "window": self.st["window"]}, "transcript:compact_boundary")

    def _on_attachment(self, a: Any, o: dict[str, Any], ns: int | None) -> None:
        kind = a.get("type") if isinstance(a, dict) else None
        if kind == "prompt_snapshot" and isinstance(a.get("tools"), list):
            self._inventory("tool_definitions", ns, o, INV.claude_tool_entries(a["tools"]), replace=True)
        elif kind == "deferred_tools_delta":
            names = [n for n in _list(a.get("addedNames")) + _list(a.get("readdedNames")) if isinstance(n, str)]
            lines = {ln.split(" ", 1)[0]: ln for ln in _list(a.get("addedLines")) if isinstance(ln, str)}
            added = {n: len(lines.get(n, n).encode("utf-8")) + 1 for n in names}
            self._inventory("deferred_tools", ns, o, added, removed=a.get("removedNames"))
        elif kind == "mcp_instructions_delta":
            names, blocks = _list(a.get("addedNames")), _list(a.get("addedBlocks"))
            added = {n: len(blk.encode("utf-8")) + 1 for n, blk in zip(names, blocks) if isinstance(n, str) and isinstance(blk, str)}
            self._inventory("mcp_instructions", ns, o, added, removed=a.get("removedNames"))
        elif kind == "queued_command" and isinstance(a.get("prompt"), str) and _NOTIFICATION in a["prompt"]:
            self._on_task_notification(a["prompt"], ns, "attachment")
            self._count(f"attachment:{kind}")
        elif kind == "skill_listing" and isinstance(a.get("content"), str):
            entry = [as_count(a.get("skillCount")) or 0, len(a["content"].encode("utf-8"))]
            self._inventory("skill_listing", ns, o, {f"line:{self.st['line_no']}": entry}, replace=a.get("isInitial") is not False)
        else:
            self._count(f"attachment:{kind}")

    def _inventory(self, kind: str, ns: int | None, o: dict[str, Any], added: dict[str, Any], replace: bool = False,
                   removed: Any = None) -> None:
        """Etat des definitions du fil par nature (contrat C6) ; un marqueur seulement quand il change."""
        cur = self.st["inv"].setdefault(kind, {"entries": {}, "fp": None})
        entries = cur["entries"]
        if replace:
            entries.clear()
        entries.update(added)
        for n in removed if isinstance(removed, list) else []:
            entries.pop(n, None)
        inv = INV.summarize(kind, SOURCE, _groups(kind, entries))
        if kind == "skill_listing":
            inv["skills"] = sum(int(v[0]) for v in entries.values())
        if kind == "tool_definitions":
            entries.clear()      # * toujours remplace en entier : l'empreinte suffit (etat 10 fois plus petit)
        fp = INV.fingerprint(inv)
        if fp == cur["fp"]:
            return
        cur["fp"] = fp
        self._marker(S.PHASE_CONTEXT_INVENTORY, ns, ("inventory", kind, o.get("uuid") or self.st["line_no"]), {"inventory": inv},
                     "transcript:context_inventory")

    # ------------------------------------------------------------------ resume
    def summary(self) -> dict[str, Any]:
        """Totaux du fil (contrat C3) : conventions C1 (entree avec cache) et anciennes cles (entree brute)."""
        t = self.st["totals"]
        n = t["requests"]
        full = {k: (t["sum"][k] if n and t["fields"][k] == n else None) for k, _ in _RAW}
        seen = {k: (t["sum"][k] if t["fields"][k] else None) for k, _ in _RAW}
        inp = full["input"] + full["cache_write"] + full["cache_read"] if None not in (full["input"], full["cache_write"], full["cache_read"]) else None
        complete = n and t["complete"] == n
        observed = [v for v in seen.values() if v is not None]
        return {
            "requests": n, "model": self.st.get("model"), "first_ns": self.st.get("first_req_ns"), "last_ns": self.st.get("last_req_ns"),
            # * Heure de la derniere ligne datee : date le total d'une session sans requete (sinon heure de l'import).
            "last_line_ns": self.st.get("last_ns"),
            "totals": {"input_tokens": inp, "cached_input_tokens": full["cache_read"], "cache_write_input_tokens": full["cache_write"],
                       "output_tokens": full["output"],
                       "cache_write_5m": t["w5"] if n and t["w_known"] == n else None,
                       "cache_write_1h": t["w1"] if n and t["w_known"] == n else None},
            "raw": {"input_tokens": full["input"], "cache_creation_tokens": full["cache_write"],
                    "cache_read_tokens": full["cache_read"], "output_tokens": full["output"]},
            "total_tokens": sum(full.values()) if complete else None,
            "observed_tokens": sum(observed) if observed else None,
            "usage_coverage": {"requests": n, "complete_requests": t["complete"], "missing_requests": n - t["complete"],
                               "field_requests": dict(t["fields"]),
                               "status": "complete" if complete else "partial" if observed else "missing"},
            # * Historique recopie d'une session anterieure : hors des totaux ci-dessus.
            "copied": ({k: self.st["copy"][k] for k in ("from", "requests", "lines")} if self.st["copy"] else None),
        }

    def calls_without_hooks(self) -> int:
        """Appels du transcript lus dans ce passage et inconnus des hooks (tous, sans hooks)."""
        return max(0, self.st["calls_seen"] - self.st["calls_from_hooks"])


class ModelCallsReader(TranscriptReader):
    """Requetes au modele ecrites hors de la conversation : `<session>/subagents/model-calls/*.record` (resume de
    compaction, `source: compact`). Chaque reponse (`came`, avec son usage) devient un releve par requete du fil
    principal (contrat C1), marque `model_call_source` et `compaction`, comptee dans les totaux de la session ; la
    demande (`sent`) donne le modele. Dedoublonne par identifiant de requete (`came.requestId`).

    # * Constate le 2026-12-11 : 7 sessions, 33 resumes de compaction (348 497 tokens de sortie), aucun dans le
    #   transcript principal, qui n'en garde que la ligne `compact_boundary` (sans usage) ; ils manquaient a tous les
    #   totaux et a tous les couts. Format : triplets `attachment` model_call `sent` -> `user` isMeta (la demande, jamais
    #   lue) -> `attachment` model_call `came`, relies par parentUuid.
    # ! Aucun texte lu : seuls le modele, l'identifiant de requete, les compteurs et les heures."""

    _LINKS = 64                       # * lignes recentes gardees pour relier une reponse a sa demande

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.st["started"] = True     # * aucun debut de session ni de sous-agent : le fichier n'est pas un fil
        self.st.setdefault("links", {})

    def _feed(self, raw: bytes, offset: int) -> None:
        self.st["line_no"] += 1
        self._src = {"file": os.path.basename(self.info["path"]), "line": self.st["line_no"], "offset": offset}
        try:
            o = json.loads(raw)
        except ValueError:
            self._count("<ligne JSON invalide>")
            return
        if not isinstance(o, dict):
            self._count("<ligne JSON non objet>")
            return
        ns = iso_to_ns(o.get("timestamp"))
        if ns is not None:
            self.st["last_ns"] = ns
            if self.st["first_ns"] is None:
                self.st["first_ns"] = ns
        self._note_context(o)
        uid, links = _str(o.get("uuid")), self.st.setdefault("links", {})     # * etat remis a zero : recree
        a = o.get("attachment") if o.get("type") == "attachment" else None
        if not isinstance(a, dict) or a.get("type") != "model_call":
            if uid:
                links[uid] = [_str(o.get("parentUuid")), None, None]
            self._count(f"ligne {o.get('type')}")
        else:
            sent = a.get("sent") if isinstance(a.get("sent"), dict) else None
            if uid:
                links[uid] = [_str(o.get("parentUuid")), _str(sent.get("model")) if sent else None, ns if sent else None]
            if isinstance(a.get("came"), dict):
                self._on_came(o, a, a["came"], ns)
            elif sent is None:
                self._count("<model_call sans demande ni reponse>")
        for k in list(links)[:-self._LINKS]:
            del links[k]

    def _sent_of(self, parent: Any) -> tuple[str | None, int | None]:
        """(modele, heure) de la demande d'une reponse : en remontant ses parents (demande -> invite -> reponse)."""
        links = self.st.get("links") or {}
        for _ in range(4):
            row = links.get(parent) if isinstance(parent, str) else None
            if row is None:
                break
            if row[1] is not None or row[2] is not None:
                return row[1], row[2]
            parent = row[0]
        return None, None

    def _on_came(self, o: dict[str, Any], a: dict[str, Any], came: dict[str, Any], ns: int | None) -> None:
        usage = came.get("usage")
        if not isinstance(usage, dict):
            self._count("<reponse sans usage ecrit>")         # * demande interrompue ou sans reponse : rien a compter
            return
        rid = _str(came.get("requestId")) or _str(o.get("uuid"))
        if rid is None:
            self._count("<reponse sans identifiant>")
            return
        closed = self.st["closed"]
        if rid in closed:
            self._count("<reponse deja lue>")
            return
        closed.append(rid)
        del closed[:-_MAX_CLOSED]
        model, sent_ns = self._sent_of(o.get("parentUuid"))
        model = model or self.st.get("model")
        if model:
            self.st["model"] = model
        obs = _observation({"usage": usage, "stop_reason": came.get("stop_reason")})
        vals = {k: (None if k in obs["mismatch"] else v) for k, v in obs["u"].items()}
        self.st["requests"] += 1
        self._add_totals(vals, obs["w"])
        self.st["first_req_ns"] = self.st["first_req_ns"] or ns
        self.st["last_req_ns"] = ns or self.st["last_req_ns"]
        inp, cw, cr, out = vals["input"], vals["cache_write"], vals["cache_read"], vals["output"]
        source = _str(a.get("source"))
        # * Ni rang (`index`) ni fenetre : la requete n'appartient a aucune fenetre de la conversation (analyses du
        #   contexte par rang inchangees) ; elle compte dans les totaux, les couts et le temps du modele.
        u = {"scope": "response", "source": SOURCE, "thread_id": self.session_id, "agent_id": None,
             "format": "claude_message", "index": None, "response_id": rid, "window": None,
             "model_call_source": source, "compaction": source == "compact", "consumed_outputs": 0, "emitted_calls": 0,
             "input_tokens": inp + cw + cr if None not in (inp, cw, cr) else None, "cached_input_tokens": cr,
             "cache_write_input_tokens": cw, "cache_write_5m": obs["w"][0], "cache_write_1h": obs["w"][1],
             "output_tokens": out, "reasoning_output_tokens": 0, "stop_reason": _str(came.get("stop_reason")),
             "service_tier": obs.get("tier"),
             "latency_ms": max(0, (ns - sent_ns) // 1_000_000) if ns is not None and sent_ns is not None else None}
        ev = S.empty_event()
        ev.update({"phase": S.PHASE_USAGE, "session_id": self.session_id, "agent_id": None, "agent_type": None,
                   "model": model, "hook_event_name": "transcript_model_call_usage", "cwd": self.st.get("cwd"),
                   "project_dir": self._project(), "usage": u})
        ev["evidence"]["usage_basis"] = "terminal" if obs["terminal"] else "last_block_without_stop_reason"
        if obs["mismatch"]:
            ev["evidence"]["usage_conflicts"] = obs["mismatch"]
        if any(v is not None for v in obs["u"].values()):
            self._finish(ev, ns, self._eid("usage", rid))
        else:
            self._count("<requete sans usage ecrit>")

    def _start_marker(self) -> None:
        self.st["started"] = True


def _tag(body: str, name: str) -> str | None:
    """Valeur d'une balise `<name>...</name>` d'une notification de tache, bornee ; None si absente."""
    head, sep, rest = body.partition(f"<{name}>")
    value = rest.split(f"</{name}>", 1)[0].strip() if sep else ""
    return value[:120] or None


def _groups(kind: str, entries: dict[str, Any]) -> list[dict[str, list[Any]]]:
    """Entrees d'une nature d'inventaire -> groupes {proprietaire: [outils, octets, noms MCP]} (inventory.summarize)."""
    if kind == "tool_definitions":
        return list(entries.values())
    if kind == "deferred_tools":
        out = []
        for name, nbytes in entries.items():
            owner = INV.mcp_server_of(name)
            out.append({owner or INV.BUILTIN: [1, int(nbytes), [name] if owner else []]})
        return out
    if kind == "mcp_instructions":
        return [{str(server): [0, int(nbytes), []]} for server, nbytes in entries.items()]
    return [{INV.BUILTIN: [0, int(v[1]), []]} for v in entries.values()]     # * skill_listing : des octets, pas des outils


def _skip_rest(fh: Any, already: int) -> int | None:
    """Saute la fin d'une ligne trop longue ; rend sa taille totale, ou None si elle n'est pas encore complete."""
    total = already
    while True:
        chunk = fh.readline(1 << 20)
        if not chunk:
            return None
        total += len(chunk)
        if chunk.endswith(b"\n"):
            return total
