"""Detecteur G : appels repetes, pourquoi ils sont refaits, a quel rythme, et ce qu'on peut y gagner.

Un groupe = un meme appel (meme agent, meme outil, meme cible, memes parametres ; delais d'attente et tailles de
sortie exclus) fait au moins `min_calls` fois. Tous les outils : shell, MCP, fonctions (attente d'un sous-agent),
lectures. Chaque reprise (appel precedent, appel suivant) recoit :

- une RAISON OBSERVEE, la premiere qui s'applique :
  `same_response` (dans la meme reponse du modele : boucle de script ou appels paralleles, aucun aller-retour),
  `context_loss` (compaction ou reprise de CET agent entre les deux), `new_input` (message de l'utilisateur ou
  d'un autre agent, nouveau tour), `after_change` (ecriture sur la cible, action sur le meme serveur MCP),
  `unavailable` (le resultat precedent disait le service indisponible), `after_failure` (le precedent a echoue),
  `waiting` (le precedent disait "en cours", ou l'attente est arrivee a echeance), `possible_change` (action a
  effet inconnu du meme agent entre les deux), `none` (rien d'observe) ;
- la RAISON DECLAREE par l'agent dans ses commentaires entre les deux appels (categories fixes : retry, wait,
  unavailable, in_progress, verify, after_change, fix, explore ; import des rollouts Codex) ;
- son APPORT : etat different (information nouvelle), phase differente (decision possible), ou identique ;
- son INTERVALLE depuis l'appel precedent (debut a debut) et le temps mort (fin a debut).

Verdict par groupe, sur les reprises qui ont coute un aller-retour du modele :
- `agent` : reprises sans raison ni apport (l'agent redemande ce qu'il sait deja), ou sondage avec un outil
  d'etat alors qu'un outil d'attente du meme serveur sert ailleurs dans la session ;
- `outil` : sondage d'un traitement en cours, ou attente qui arrive a echeance : une attente bloquante, un delai
  plus long ou une cadence minimale imposee par l'outil feraient le meme travail en moins d'appels ;
- `environnement` : le service etait indisponible ; reessayer etait legitime, seule la cadence se discute ;
- `echec` : reprises apres echec (boucles d'erreur : detecteur B) ;
- `justifie` : reprises expliquees (modification, nouvelle consigne, perte de contexte) ou qui ont appris
  quelque chose ; `gratuit` : repetitions dans une meme reponse (aucun aller-retour) ;
- `indetermine` : empreintes d'etat manquantes.
La cadence est simulee : pour chaque delai minimal candidat (10 s a 10 min), appels evites et retard ajoute a la
detection de chaque changement de phase observe (en cours -> termine, indisponible -> disponible).

# ! Rien n'est invente : une raison non observee reste `none`, un apport sans empreinte reste inconnu, et la
#   raison declaree n'est qu'une categorie reconnue par motifs dans un texte jamais conserve.
# * Partage des roles : les lectures locales redondantes restent au detecteur A, les boucles d'echec au
#   detecteur B. G les montre dans son tableau (pourquoi, a quel rythme) sans les signaler une seconde fois.
"""

from __future__ import annotations

import bisect
import re
from collections import Counter, defaultdict
from statistics import median
from typing import Any

from agentwatch.core import intent as I
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, SessionView
from agentwatch.detectors import base as B
from agentwatch.detectors.redundant_reads import _touches

RULE_ID = "G.repeated_calls"
# * 1.3 : un outil MCP a readOnlyHint false, ou dont le nom commence par un verbe qui modifie, compte comme une action du
#   serveur qui explique une reprise (core/intent.mcp_is_read).
RULE_VERSION = "1.3"
CACHE_KEY = "repeated_calls"

REASONS = ("same_response", "context_loss", "new_input", "after_change", "unavailable", "after_failure", "waiting",
           "possible_change", "none")
REASON_LABELS = {
    "same_response": "meme reponse", "context_loss": "contexte perdu", "new_input": "nouvelle consigne",
    "after_change": "apres modification", "unavailable": "service indisponible", "after_failure": "apres echec",
    "waiting": "attente en cours", "possible_change": "action inconnue entre deux", "none": "sans raison observee",
}
DECLARED_LABELS = {"retry": "reessai", "wait": "attente", "unavailable": "indisponible", "in_progress": "en cours",
                   "verify": "verification", "after_change": "apres modification", "fix": "correction", "explore": "exploration"}
VERDICT_LABELS = {
    "agent": "ameliorable : agent", "outil": "ameliorable : outil", "environnement": "environnement (pas l'agent)",
    "echec": "apres echec (voir B)", "justifie": "justifie", "gratuit": "sans aller-retour", "indetermine": "indetermine",
    # * Les faits montrent une piste, mais pas a qui l'attribuer : une partie des reprises a une raison observee.
    "a_examiner": "candidat a examiner",
}
IMPROVABLE = ("agent", "outil", "a_examiner")
_FAILED = {S.STATUS_ERROR, S.STATUS_TIMEOUT, S.STATUS_DENIED, S.STATUS_INTERRUPTED}
_WAIT_NAME = re.compile(r"(?i)(?:^|[_.])(?:wait|await|poll|watch|sleep)")
_READ_NAME = re.compile(r"(?i)(?:^|[_.])(?:list|get|read|status|show|info)")
_TIMEOUT_PARAMS = ("timeout", "timeout_ms", "timeout_s", "timeout_sec", "timeout_seconds", "max_wait", "max_wait_s",
                   "max_wait_seconds", "wait_s", "wait_seconds", "yield_time_ms", "poll_interval", "interval")
_DEFAULT_COOLDOWNS = (10, 30, 60, 120, 300, 600)
_DEFAULT_MAX_COOLDOWN_S = 600.0
# * Sortes de constats G qui decrivent un sondage ; reprises par la fusion A/G (detectors) et le rapport MCP.
POLLING_KINDS = frozenset({"polling_cadence", "slow_polling", "retry_cadence", "polling_instead_of_wait", "wait_timeout"})
# ! Plancher du plafond simule : sous 1 s, l'attente bloquante simulee ne decrit plus un outil plausible.
MIN_MAX_COOLDOWN_S = 1.0
# * Parametres qui designent la ressource consultee (identifiant, chemin, nom) : deux appels qui partagent une de ces
#   valeurs (en clair ou en empreinte) portent sur la meme ressource.
_RESOURCE_PARAM = re.compile(r"(?i)(?:^|_)(?:id|ids|path|paths|file|files|filename|name|uri|url|job|task|resource)$")


# ---------------------------------------------------------------------------- petits outils
def group_key(c: Call) -> str:
    """Cle d'un groupe d'appels « refaits a l'identique ».

    # ! Les delais demandes sont exclus de `params_key` (parametres volatils) : sans precaution, une pause de 5 s et
    #   une pause de 30 s deviendraient le meme appel repete. Pour un outil d'attente ou de pause, la duree demandee
    #   FAIT partie de l'appel et entre dans la cle (constate le 2026-09-21 : 15 `clock.sleep` de 5 a 30 s presentes
    #   comme quinze fois le meme appel).
    """
    parts = [c.agent_key, str(c.tool_name), str(c.target_key), c.params_key]
    # Des actions importees (ex. web_search) ont une empreinte d'entree, mais
    # aucun parametre expose. Le seul nom de l'outil ne prouve pas la repetition.
    if not c.target_key and c.params_key in ("", "{}"):
        parts.append("input=" + c.input_fingerprint if c.input_fingerprint else "unresolved=" + c.key)
    if _WAIT_NAME.search(c.mcp_tool or c.tool_name or ""):
        req = requested_delay_s(c)
        parts.append(f"delai={req:g}s" if req is not None else "delai=?")
    return "\x1f".join(parts)


def phase_of(c: Call) -> str:
    """Phase du resultat : unavailable | in_progress | failed | done | unknown (faits d'ingestion, sinon statut)."""
    ph = c.evidence.get("result_phase")
    if ph == "unavailable":
        return ph
    if c.evidence.get("error_hint") and c.error_signature:
        return "failed"
    if ph in ("in_progress", "failed", "done"):
        return str(ph)
    if c.evidence.get("timed_out") is True:
        return "in_progress"
    if c.status in _FAILED:
        return "failed"
    if c.status == S.STATUS_SUCCESS:
        return "done"
    return "unknown"


def _state(c: Call) -> tuple[str, str] | None:
    """Empreinte comparable du resultat : etat (horodatages neutralises), sinon contenu obtenu. Jamais la reponse
    complete : elle porte la duree de l'appel et differerait sans que rien n'ait change."""
    sf = c.evidence.get("state_fp")
    if isinstance(sf, str) and sf:
        return "state", sf
    if c.content_fingerprint:
        return "content", c.content_fingerprint
    return None


def _namespace(tool: str | None) -> str | None:
    if not tool or tool.startswith("mcp__"):
        return None
    return tool.split(".", 1)[0] if "." in tool else None


def _q(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def _max_in_window(ns: list[int], width_ns: int) -> int:
    best, j = 0, 0
    for i in range(len(ns)):
        while ns[i] - ns[j] > width_ns:
            j += 1
        best = max(best, i - j + 1)
    return best


def fmt_duration(s: float | None) -> str:
    """Duree lisible : 850 ms, 12 s, 3 min 20 s, 1 h 05."""
    if s is None:
        return "?"
    if s < 1:
        return f"{int(round(s * 1000))} ms"
    if s < 60:
        return f"{s:.0f} s" if s >= 10 else f"{s:.1f} s"
    if s < 3600:
        m, r = divmod(int(round(s)), 60)
        return f"{m} min {r:02d} s" if r else f"{m} min"
    h, r = divmod(int(round(s)), 3600)
    return f"{h} h {r // 60:02d}"


# ---------------------------------------------------------------------------- contexte entre deux appels
class _Context:
    """Index de ce qui s'est passe entre deux appels : consignes, commentaires de l'agent, autres appels."""

    def __init__(self, view: SessionView, cfg: dict[str, Any]) -> None:
        self.calls = view.calls
        self.starts = [c.order_ns for c in view.calls]
        # * Cle de groupe de chaque appel, calculee une fois : `actions_between` la relisait pour chaque appel intercale
        #   de chaque reprise (des centaines de milliers d'appels a `group_key` sur une session de 3000 appels).
        self.group_keys = [group_key(c) for c in view.calls]
        self.case_insensitive = bool(cfg.get("case_insensitive_paths", False))
        self.inputs: dict[str, list[int]] = defaultdict(list)
        self.declared: dict[str, list[tuple[int, list[str]]]] = defaultdict(list)
        seen: set[tuple[str, str]] = set()
        for m in view.markers:
            agent = m.agent_id or "main"
            if m.phase == S.PHASE_MESSAGE:
                mid = m.meta.get("message_id")
                if isinstance(mid, str):
                    if (agent, mid) in seen:
                        continue     # * copie de l'historique (sous-agent) ou reimport : un seul message
                    seen.add((agent, mid))
                role = m.meta.get("role")
                if role in ("user", "agent") and (m.meta.get("chars") or 0) > 0:
                    self.inputs[agent].append(m.ns)
                elif role == "assistant" and m.meta.get("declared"):
                    self.declared[agent].append((m.ns, [str(x) for x in m.meta["declared"]]))
            elif m.phase == S.PHASE_TURN_START:
                self.inputs[agent].append(m.ns)
        for v in self.inputs.values():
            v.sort()
        for d in self.declared.values():
            d.sort(key=lambda t: t[0])
        self.declared_ns = {a: [t[0] for t in d] for a, d in self.declared.items()}

    def new_input(self, agent: str, lo: int, hi: int) -> bool:
        arr = self.inputs.get(agent) or []
        i = bisect.bisect_right(arr, lo)
        return i < len(arr) and arr[i] <= hi

    def declared_between(self, agent: str, lo: int, hi: int) -> list[str]:
        arr = self.declared_ns.get(agent) or []
        i, j = bisect.bisect_right(arr, lo), bisect.bisect_right(arr, hi)
        out: set[str] = set()
        for _, labels in self.declared[agent][i:j]:
            out.update(labels)
        return sorted(out)

    def actions_between(self, prev: Call, cur: Call, gk: str, limit: int = 400) -> tuple[bool, bool]:
        """(modification pertinente observee, action a effet inconnu du meme agent) entre les deux appels."""
        i = bisect.bisect_right(self.starts, prev.order_ns)
        j = bisect.bisect_left(self.starts, cur.order_ns)
        strong = weak = False
        calls, gks = self.calls, self.group_keys
        for k in range(i, min(j, i + limit)):
            w = calls[k]
            if gks[k] == gk or w.key in (prev.key, cur.key):
                continue
            if self._strong(w, cur):
                return True, weak
            if w.agent_key == cur.agent_key and (w.unknown_effect or w.is_write_like or w.op in I.RUN_LIKE_OPS):
                weak = True
        if j - i > limit:
            weak = True      # ? trop d'appels intercales pour tout examiner : un effet reste possible
        return strong, weak

    def _strong(self, w: Call, c: Call) -> bool:
        """`w` peut-il avoir change ce que `c` consulte ? Une ecriture du MEME agent, ou une ecriture qui touche la
        ressource consultee (quel que soit l'agent).

        # ! Avant 2026-12 : toute ecriture de n'importe quel agent expliquait la reprise ; un sous-agent qui ecrit ses
        #   propres fichiers « justifiait » le sondage d'un job par l'agent principal, et le sondage disparaissait.
        """
        same_agent = w.agent_key == c.agent_key
        if c.category == S.CAT_MCP:
            # * Ressource distante : seule une action du meme serveur (soumission, annulation...) la change.
            action = (w.category == S.CAT_MCP and w.mcp_server == c.mcp_server and w.tool_name != c.tool_name
                      and w.op != I.OP_MCP_READ and not _WAIT_NAME.search(w.mcp_tool or ""))
            return action and (same_agent or shares_resource(w, c))
        target = str(c.op_target) if c.op_target else None
        if c.op == I.OP_READ and target:
            return w.is_write_like and _touches(w, target, self.case_insensitive)
        if c.op in I.READ_LIKE_OPS or c.category == S.CAT_SHELL or c.op in I.RUN_LIKE_OPS:
            return w.is_write_like and (same_agent or _touches(w, target, self.case_insensitive))
        ns = _namespace(c.tool_name)
        if ns:
            # * Fonctions d'un meme espace (collaboration.*) : un message ou une tache donnee a un sous-agent
            #   relance legitimement l'attente.
            return (w.agent_key == c.agent_key and _namespace(w.tool_name) == ns and w.tool_name != c.tool_name
                    and not _WAIT_NAME.search(w.tool_name or "") and not _READ_NAME.search(w.tool_name or ""))
        return False


def _resource_values(c: Call) -> set[str]:
    out: set[str] = set()
    hidden = c.params.get("_fp") if isinstance(c.params.get("_fp"), dict) else {}
    for prefix, items in (("v", c.params.items()), ("fp", hidden.items())):
        for k, v in items:
            if str(k).startswith("_") or not _RESOURCE_PARAM.search(str(k)):
                continue
            for x in (v if isinstance(v, list) else [v]):
                if isinstance(x, (str, int)) and not isinstance(x, bool) and str(x).strip():
                    out.add(f"{prefix}:{x}")
    return out


def shares_resource(w: Call, c: Call) -> bool:
    """Les deux appels designent-ils une meme ressource (identifiant, chemin ou nom, en clair ou en empreinte) ?"""
    mine = _resource_values(c)
    return bool(mine) and bool(mine & _resource_values(w))


# ---------------------------------------------------------------------------- reprises
def _repeat(prev: Call, cur: Call, ctx: _Context, gk: str, gap_ms: int) -> dict[str, Any]:
    same_resp, _basis = B.same_response(prev, cur, gap_ms)
    p_phase, c_phase = phase_of(prev), phase_of(cur)
    sp, sc = _state(prev), _state(cur)
    outcome = ("same" if sp[1] == sc[1] else "changed") if sp and sc and sp[0] == sc[0] else "unknown"
    flags: list[str] = []
    if same_resp:
        flags.append("same_response")
    if cur.context_epoch != prev.context_epoch:
        flags.append("context_loss")
    if ctx.new_input(cur.agent_key, prev.order_ns, cur.order_ns):
        flags.append("new_input")
    strong, weak = ctx.actions_between(prev, cur, gk)
    if strong:
        flags.append("after_change")
    if p_phase == "unavailable":
        flags.append("unavailable")
    elif p_phase == "failed":
        flags.append("after_failure")
    elif p_phase == "in_progress":
        flags.append("waiting")
    if weak and not strong:
        flags.append("possible_change")
    interval = (cur.order_ns - prev.order_ns) / 1e9 if cur.order_ns and prev.order_ns else None
    idle = (cur.start_ns - prev.end_ns) / 1e9 if cur.start_ns is not None and prev.end_ns is not None else None
    reason = flags[0] if flags else "none"
    declared = ctx.declared_between(cur.agent_key, prev.order_ns, cur.order_ns)
    basis = "observee"
    if reason in ("none", "possible_change"):
        # * Rien d'observe entre les deux : un outil dont la fonction est d'attendre (wait, sleep, wait_agent) attend
        #   encore ; sinon, la raison annoncee par l'agent (commentaire) est retenue, marquee comme telle.
        if _WAIT_NAME.search(cur.mcp_tool or cur.tool_name or ""):
            reason, basis = "waiting", "nature de l'outil (attente)"
        elif "unavailable" in declared:
            reason, basis = "unavailable", "annoncee par l'agent"
        elif "in_progress" in declared or "wait" in declared:
            reason, basis = "waiting", "annoncee par l'agent"
    phase_changed = p_phase != c_phase and "unknown" not in (p_phase, c_phase)
    if reason in ("same_response",):
        value = "free"
    elif reason in ("context_loss", "new_input", "after_change") or outcome == "changed" or phase_changed:
        value = "useful"
    elif outcome == "same":
        value = "explained_no_gain" if reason != "none" else "no_gain"
    else:
        value = "unknown"
    return {"seq": cur.seq, "key": cur.key, "reason": reason, "reason_basis": basis, "flags": flags, "outcome": outcome,
            "phase": c_phase, "prev_phase": p_phase, "phase_changed": phase_changed, "round_trip": not same_resp,
            "interval_s": interval, "idle_s": idle, "value": value, "declared": declared}


def _episodes(calls: list[Call], gap_s: float) -> list[tuple[int, int]]:
    """Plages [debut, fin] d'appels separes de moins de `gap_s` : une attente, une serie de tentatives."""
    out: list[tuple[int, int]] = []
    start = 0
    for k in range(1, len(calls)):
        if calls[k].order_ns - calls[k - 1].order_ns > gap_s * 1e9:
            out.append((start, k - 1))
            start = k
    if calls:
        out.append((start, len(calls) - 1))
    return out


def simulate_cooldown(calls: list[Call], phases: list[str], episodes: list[tuple[int, int]], cooldown_s: float,
                      round_trip: list[bool] | None = None) -> dict[str, Any]:
    """Ce qu'aurait donne un delai minimal entre deux appels : appels gardes, evites (dont allers-retours du modele),
    et retard ajoute a la detection de chaque changement de phase.

    # * Modele : un appel arrive avant la fin du delai est retenu jusqu'a cette fin, puis servi (attente cote outil,
    #   ou consigne suivie par l'agent) ; les appels intermediaires disparaissent. Un changement vu par un appel
    #   evite l'est donc a la fin du delai : retard = dernier appel servi + delai - instant du changement (<= delai).
    """
    import math
    from bisect import bisect_left

    if not math.isfinite(cooldown_s) or cooldown_s <= 0:
        raise ValueError("cooldown_s must be finite and positive")
    cd = max(1, int(cooldown_s * 1e9))
    retained: list[int] = []
    scheduled: list[int] = []
    delays: list[float] = []
    for a, b in episodes:
        last: int | None = None
        pending: int | None = None
        episode_times: list[int] = []
        for k in range(a, b + 1):
            t = calls[k].order_ns
            if pending is not None and last is not None and last + cd <= t:
                last += cd
                # Une demande exactement a l'echeance rejoint la consultation differee.
                retained.append(k if last == t else pending)
                scheduled.append(last)
                episode_times.append(last)
                pending = None
                if last == t:
                    continue
            if last is None or t - last >= cd:
                last = t
                retained.append(k)
                scheduled.append(t)
                episode_times.append(t)
            else:
                pending = k
        # ! La derniere demande differee (souvent le resultat terminal) coute un appel.
        #   La supprimer du compteur tout en pretendant observer sa reponse etait incoherent.
        if pending is not None and last is not None:
            retained.append(pending)
            scheduled.append(last + cd)
            episode_times.append(last + cd)
        for k in range(a + 1, b + 1):
            if phases[k] != phases[k - 1] and "unknown" not in (phases[k], phases[k - 1]):
                t = calls[k].order_ns
                ix = bisect_left(episode_times, t)
                if ix < len(episode_times):
                    delays.append((episode_times[ix] - t) / 1e9)
    kept_set = set(retained)
    removed = [k for k in range(len(calls)) if k not in kept_set]
    avoided_rt = sum(bool(round_trip[k]) for k in removed) if round_trip is not None else 0
    # * Sans changement de phase observe, le retard de detection n'est pas estimable : None, et non 0 ms, qui se
    #   lirait comme « aucun retard » (constate le 2026-09-21 sur `clock.sleep`, dont la phase ne change jamais).
    return {"cooldown_s": cooldown_s, "calls": len(retained), "avoided": len(removed), "avoided_round_trips": avoided_rt,
            "retained_indices": retained, "removed_indices": removed, "scheduled_times_ns": scheduled,
            "model": "causal_throttle_with_deferred_final_request",
            "changes": len(delays),
            "max_delay_s": round(max(delays), 1) if delays else None,
            "mean_delay_s": round(sum(delays) / len(delays), 1) if delays else None}


def max_cooldown_s(d: dict[str, Any]) -> float:
    """Plafond des delais simules (`max_cooldown_s`, 600 s par defaut, au moins `MIN_MAX_COOLDOWN_S`) : delais minimaux
    candidats et attente bloquante."""
    import math
    v = d.get("max_cooldown_s", _DEFAULT_MAX_COOLDOWN_S)
    ok = type(v) in (int, float) and math.isfinite(v) and v > 0
    return max(MIN_MAX_COOLDOWN_S, float(v)) if ok else _DEFAULT_MAX_COOLDOWN_S


def cooldown_candidates(d: dict[str, Any]) -> list[float]:
    """Delais minimaux candidats de la configuration (`cooldowns_s`), valides et plafonnes par `max_cooldown_s`."""
    import math
    raw = d.get("cooldowns_s", list(_DEFAULT_COOLDOWNS))
    raw = raw if isinstance(raw, list) else list(_DEFAULT_COOLDOWNS)
    cap = max_cooldown_s(d)
    return sorted({float(c) for c in raw if type(c) in (int, float) and math.isfinite(c) and 0 < c <= cap})


def simulate_blocking_wait(calls: list[Call], phases: list[str], episodes: list[tuple[int, int]], max_wait_s: float,
                           round_trip: list[bool] | None = None) -> dict[str, Any]:
    """Ce qu'aurait donne une attente bloquante : un appel qui rend la main au changement de phase, ou au plus tard
    apres `max_wait_s`.

    # * Modele : dans chaque episode, la premiere consultation est gardee ; chaque attente suivante rend la main au
    #   premier changement de phase observe apres son debut (a l'instant de l'appel qui l'a vu : borne haute) ou a
    #   son plafond, puis l'agent relance. Aucun retard ajoute par rapport aux consultations observees.
    # ! Hypothese, jamais etablie par la trace : un outil d'attente bloquante existe ou peut etre fourni (serveur, ou
    #   boucle dans le script de l'agent). Chaque retour coute un aller-retour du modele.
    """
    import math

    if not math.isfinite(max_wait_s) or max_wait_s <= 0:
        raise ValueError("max_wait_s must be finite and positive")
    cap = max(1, int(max_wait_s * 1e9))
    kept = changes_seen = 0
    first_rts = 0
    for a, b in episodes:
        kept += 1
        first_rts += bool(round_trip[a]) if round_trip is not None else 0
        changes = [calls[k].order_ns for k in range(a + 1, b + 1)
                   if phases[k] != phases[k - 1] and "unknown" not in (phases[k], phases[k - 1])]
        changes_seen += len(changes)
        # * Compte par segment, pas par attente : de t au changement suivant (ou a la fin), ceil(ecart / plafond)
        #   retours. Meme resultat que la boucle attente par attente, mais le cout ne depend plus du plafond
        #   (un plafond minuscule sur une longue session faisait des milliards de tours).
        t, end = calls[a].order_ns, calls[b].order_ns
        for c in changes:
            if c > t:
                kept += -(-(c - t) // cap)
                t = c
        if t < end:
            kept += -(-(end - t) // cap)
    kept = min(kept, len(calls))
    observed_rt = sum(bool(x) for x in round_trip) if round_trip is not None else 0
    model_rt = first_rts + (kept - len(episodes))
    return {"max_wait_s": max_wait_s, "calls": kept, "avoided": max(0, len(calls) - kept),
            "avoided_round_trips": max(0, observed_rt - model_rt) if round_trip is not None else 0,
            "changes": changes_seen, "added_delay_s": 0.0 if changes_seen else None,
            "model": "blocking_wait_returns_on_phase_change",
            "assumption": ("un outil d'attente bloquante (rend la main au changement d'etat, delai maximal) existe ou "
                           "peut etre fourni ; non etabli par la trace")}


def _cadence(calls: list[Call], reps: list[dict[str, Any]], episodes: list[tuple[int, int]], d: dict[str, Any]) -> dict[str, Any]:
    from agentwatch.config import fixed_delay_budget

    phases = [phase_of(calls[0])] + [r["phase"] for r in reps]
    rts = [False] + [bool(r["round_trip"]) for r in reps]
    candidates = cooldown_candidates(d)
    sims = [simulate_cooldown(calls, phases, episodes, c, rts) for c in candidates]
    spans = [(calls[b].order_ns - calls[a].order_ns) / 1e9 for a, b in episodes if b > a]
    typical = median(spans) if spans else 0.0
    tolerance = fixed_delay_budget(d)
    # ! Ni la duree finale, ni les gains observes ne selectionnent la politique.
    ok = [s for s in sims if s["cooldown_s"] <= tolerance]
    best = max(ok, key=lambda s: s["cooldown_s"]) if ok else None
    changes = max((s["changes"] for s in sims), default=0)
    cap = max_cooldown_s(d)
    return {"typical_wait_s": round(typical, 1), "tolerated_delay_s": round(tolerance, 1), "simulation": sims,
            "recommended": best, "phase_changes_seen": changes, "max_cooldown_s": cap,
            "blocking_wait": simulate_blocking_wait(calls, phases, episodes, cap, rts),
            "policy_selection": "fixed_configuration_before_replay",
            "delay_measure": "poll_start_delay_not_result_receipt",
            "basis": (f"budget fixe de retard = {tolerance:g} s ; cadence choisie independamment de l'issue de la trace"
                      + ("" if changes else " ; aucun changement de phase observe : retard de detection non estimable"))}


def _interval_stats(values: list[float]) -> dict[str, Any] | None:
    if not values:
        return None
    med = median(values)
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    cv = (var ** 0.5) / mean if mean > 0 else None
    pattern = "irregulier"
    if len(values) >= 4:
        half = len(values) // 2
        first, second = median(values[:half]), median(values[half:])
        if first > 0 and second >= 1.5 * first:
            pattern = "espacement croissant (backoff)"
        elif cv is not None and cv < 0.3:
            pattern = "cadence fixe"
    elif cv is not None and cv < 0.3 and len(values) >= 2:
        pattern = "cadence fixe"
    if sum(1 for v in values if v < 5) >= max(2, len(values) // 2):
        pattern = "rafales (< 5 s)" if pattern == "irregulier" else pattern + ", rafales"
    return {"median": round(med, 1), "min": round(min(values), 1), "p90": round(_q(values, 0.9), 1),
            "max": round(max(values), 1), "cv": round(cv, 2) if cv is not None else None, "pattern": pattern, "n": len(values)}


def _context_reread(calls: list[Call]) -> int | None:
    """Contexte relu pour decider ces appels : entree totale (dont cache) des reponses emettrices, une fois chacune."""
    seen: dict[str, int] = {}
    for c in calls:
        u = c.usage or {}
        rid, tok = u.get("emitter_request_id"), u.get("emitter_input_tokens")
        if isinstance(rid, str) and isinstance(tok, int):
            seen[rid] = tok
    return sum(seen.values()) if seen else None


def requested_delay_s(c: Call) -> float | None:
    """Delai d'attente demande, en secondes, quand l'unite est explicite dans le nom du parametre."""
    for k, v in c.params.items():
        if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
            continue
        lk = k.lower()
        if not re.search(r"(timeout|yield|wait|sleep|duration|delay)", lk):
            continue
        if lk.endswith("_ms"):
            return float(v) / 1000
        if lk.endswith(("_s", "_sec", "_secs", "_seconds")):
            return float(v)
    return None


def describes_external_state(calls: list[Call]) -> bool:
    """Le resultat de ces appels dit-il quelque chose de l'etat d'un travail EXTERIEUR ?

    Une pause pure (`clock.sleep`) rend « termine » quand la pause est finie : cela ne decrit pas l'avancement de ce
    qu'on attend. Sans cible ni etat rapporte, la reprise ne peut etre jugee ni utile ni inutile.
    # * Constate le 2026-09-21 : 15 `clock.sleep` sans cible, tous en phase `done` avec un etat vide, etaient lus
    #   comme une attente relancee avant l'arrivee de ce qu'elle attend.
    """
    for c in calls:
        if c.target or c.evidence.get("timed_out") is not None:
            return True
        if c.evidence.get("result_phase") in ("in_progress", "unavailable", "failed"):
            return True
        sf = c.evidence.get("state_fp")
        if isinstance(sf, str) and sf not in ("", "empty"):
            return True
        if c.content_fingerprint:
            return True
    return False


def _episode_intervals(calls: list[Call], reps: list[dict[str, Any]], episodes: list[tuple[int, int]]) -> list[float]:
    """Intervalles entre appels D'UN MEME episode : l'ecart entre deux episodes n'est pas une cadence de reprise.

    # * Constate le 2026-09-21 : 5 episodes separes de pres d'une heure donnaient un intervalle median de 1 min.
    """
    inside = {k for a, b in episodes for k in range(a + 1, b + 1)}
    return [float(r["interval_s"]) for i, r in enumerate(reps, start=1)
            if i in inside and r["round_trip"] and isinstance(r["interval_s"], (int, float))]


def _wait_profile(calls: list[Call]) -> dict[str, Any]:
    """Les attentes vont-elles jusqu'au delai demande (echeance) ou rendent-elles la main avant (sortie, fin) ?"""
    full = early = n = 0
    for c in calls:
        req = requested_delay_s(c)
        if req is None or c.duration_ms is None or req < 1:
            continue
        n += 1
        dur = c.duration_ms / 1000
        if dur >= 0.9 * req:
            full += 1
        elif dur < 0.5 * req:
            early += 1
    return {"measured": n, "to_deadline": full, "returned_early": early}


def _wait_timing(calls: list[Call], idles: list[float], iv_stats: dict[str, Any] | None) -> dict[str, Any]:
    """Les trois durees d'une attente, jamais confondues : delai demande (parametre), duree observee de l'appel, et
    intervalle observe entre deux appels (duree de l'attente + temps mort jusqu'a la relance)."""
    requested = sorted({r for r in (requested_delay_s(c) for c in calls) if r is not None})
    durs = [c.duration_ms / 1000 for c in calls if isinstance(c.duration_ms, int)]
    return {"requested_s": requested[:6], "call_duration_median_s": round(median(durs), 1) if durs else None,
            "interval_median_s": iv_stats["median"] if iv_stats else None,
            "idle_median_s": round(median(idles), 1) if idles else None}


def _timeouts_used(calls: list[Call]) -> dict[str, list[Any]]:
    """Delais demandes par l'agent (parametres numeriques de delai, gardes en clair), tries, 6 au plus par parametre."""
    from agentwatch.core.normalize import is_timing_param
    out: dict[str, set[float]] = defaultdict(set)
    for c in calls:
        for k, v in c.params.items():
            if k in _TIMEOUT_PARAMS or is_timing_param(k, v):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    out[k].add(float(v))
    return {k: [str(int(x)) if x == int(x) else str(x) for x in sorted(v)][:6] for k, v in out.items()}


# ---------------------------------------------------------------------------- analyse
def analyse(view: SessionView, cfg: dict[str, Any]) -> dict[str, Any]:
    """Groupes d'appels repetes (raisons, rythme, verdict) et rythme de chaque outil. Calcule une fois par vue."""
    cached = view.cache.get(CACHE_KEY)
    if cached is not None:
        return cached
    d = cfg.get("detectors", {}).get("repeated_calls", {})
    min_calls = max(2, int(d.get("min_calls", 3)))
    gap_ms = int(cfg.get("detectors", {}).get("batchable", {}).get("same_response_gap_ms", 2000))
    episode_gap = float(d.get("episode_gap_s", 1200))
    ctx = _Context(view, cfg)
    by_group: dict[str, list[Call]] = defaultdict(list)
    # * Horodatages reecrits d'un bloc : ni intervalle, ni reponse distincte, ni cadence ne sont lisibles.
    unreliable = set(view.timing_unreliable_agents)
    for c in view.calls:
        if c.tool_name and c.agent_key not in unreliable:
            by_group[group_key(c)].append(c)
    # * Outils d'attente vus par serveur MCP : une alternative au sondage deja a portee de l'agent.
    wait_tools: dict[str, Counter[str]] = defaultdict(Counter)
    for c in view.calls:
        if c.category == S.CAT_MCP and c.mcp_server and _WAIT_NAME.search(c.mcp_tool or ""):
            wait_tools[c.mcp_server][c.tool_name or "?"] += 1
    same_request_agents: dict[str, set[str]] = defaultdict(set)
    honored: dict[str, float] = {}
    for c in view.calls:
        same_request_agents[group_key(c).split("\x1f", 1)[1]].add(c.agent_key)
        req = requested_delay_s(c)
        if req is not None and c.duration_ms is not None and c.duration_ms / 1000 >= 0.9 * req:
            honored[str(c.tool_name)] = max(honored.get(str(c.tool_name), 0.0), req)

    repeat_of: dict[str, dict[str, Any]] = {}
    groups: list[dict[str, Any]] = []
    for gk, calls in by_group.items():
        if len(calls) < 2:
            continue
        reps = [_repeat(p, c, ctx, gk, gap_ms) for p, c in zip(calls, calls[1:])]
        for r in reps:
            repeat_of[r["key"]] = r
        if len(calls) < min_calls:
            continue
        groups.append(_summarise(gk, calls, reps, d, episode_gap, wait_tools, same_request_agents, honored))
    groups.sort(key=lambda g: (g["verdict"] in IMPROVABLE, g["round_trips"], g["calls"]), reverse=True)
    result = {"groups": groups, "rhythm": _rhythm(view, repeat_of, gap_ms, int(d.get("rhythm_top", 15)), unreliable),
              "totals": _totals(groups) | {"excluded_unreliable_calls": sum(1 for c in view.calls if c.agent_key in unreliable)},
              "min_calls": min_calls}
    view.cache[CACHE_KEY] = result
    return result


def _summarise(gk: str, calls: list[Call], reps: list[dict[str, Any]], d: dict[str, Any], episode_gap: float,
               wait_tools: dict[str, Counter[str]], same_request_agents: dict[str, set[str]],
               honored: dict[str, float] | None = None) -> dict[str, Any]:
    first = calls[0]
    rt = [r for r in reps if r["round_trip"]]
    n_rt = len(rt)
    reasons = Counter(r["reason"] for r in rt)
    values = Counter(r["value"] for r in rt)
    outcomes = Counter(r["outcome"] for r in rt)
    declared = Counter(label for r in rt for label in r["declared"])
    phases = Counter(phase_of(c) for c in calls)
    episodes = _episodes(calls, episode_gap)
    # * Seuls les intervalles INTERNES a un episode decrivent une cadence de reprise.
    intervals = _episode_intervals(calls, reps, episodes)
    idles = [float(r["idle_s"]) for r in rt if isinstance(r["idle_s"], (int, float)) and r["idle_s"] >= 0]
    ns = sorted(c.order_ns for c in calls if c.order_ns)
    rt_calls = [c for c, r in zip(calls[1:], reps) if r["round_trip"]]
    polling = reasons["waiting"] + reasons["unavailable"]
    iv_stats = _interval_stats(intervals)
    # * Suivi periodique : reprises a intervalle regulier, rien d'observe entre deux, phase inchangee. L'etat peut
    #   changer (compteurs de progression) sans qu'aucune decision n'en decoule : c'est un sondage.
    periodic = bool(n_rt >= 5 and iv_stats and iv_stats["cv"] is not None and iv_stats["cv"] < 0.5
                    and reasons["none"] + reasons["possible_change"] >= 0.6 * n_rt
                    and sum(1 for r in rt if r["phase_changed"]) <= max(1, n_rt // 10))
    is_wait_tool = bool(_WAIT_NAME.search(first.mcp_tool or first.tool_name or ""))
    # * Qui peut changer la cadence ? Un serveur MCP se modifie (attente bloquante, delai minimal, plafond) ; un outil
    #   du client (shell, wait, wait_agent) ne se modifie pas : c'est l'agent qui choisit sa boucle et ses delais.
    by_tool_owner = "outil" if first.category == S.CAT_MCP else "agent"
    timed_out = sum(1 for c in calls if c.evidence.get("timed_out") is True)
    wait_alt = None
    if first.category == S.CAT_MCP and first.mcp_server and not is_wait_tool:
        alts = wait_tools.get(first.mcp_server) or Counter()
        if alts:
            tool, n = alts.most_common(1)[0]
            wait_alt = {"tool": tool, "calls": n}
    domain_a = first.op in I.READ_LIKE_OPS - {I.OP_MCP_READ} or first.op in I.RUN_LIKE_OPS
    known = n_rt - outcomes["unknown"]
    cadence = None
    verdict, kind, why, suggestion = "indetermine", None, "", ""
    # ! Pause ou attente dont le resultat ne decrit aucun etat exterieur : les appels et leurs reprises sont
    #   conservees comme observations, mais leur utilite n'est pas jugeable. Aucun verdict, aucun signalement.
    bare_wait = is_wait_tool and not describes_external_state(calls)
    if bare_wait and n_rt:
        req = sorted({r for r in (requested_delay_s(c) for c in calls) if r is not None})
        verdict, kind = "indetermine", None
        why = (f"{len(calls)} pause(s) de cet agent, reparties en {len(episodes)} episode(s)"
               + (f" ; duree(s) demandee(s) : {', '.join(fmt_duration(r) for r in req[:4])}" if req else "")
               + ". Le resultat d'une pause dit seulement qu'elle est terminee : il ne decrit pas l'etat du travail "
                 "attendu, et aucune cible ni evenement ne lui est associe. Utilite des reprises : indeterminee")
        suggestion = ("aucune conclusion possible en l'etat : pour juger ces pauses, il faudrait relier chacune a ce "
                      "qu'elle attend (identifiant de tache, fichier produit, evenement)")
    elif n_rt == 0:
        verdict, why = "gratuit", "toutes les repetitions sont dans une meme reponse du modele (script, appels paralleles)"
    elif (polling * 2 >= n_rt and polling >= 2) or periodic:
        # * Au moins deux reprises sur un etat "en cours" ou "indisponible" : une seule ne fait pas un sondage
        #   (faux positif du 2026-09-19 : job_status repris une fois en cours, puis apres consigne et action).
        cadence = _cadence(calls, reps, episodes, d)
        rec = cadence["recommended"]
        cad_txt = (f"une cadence d'un appel toutes les {fmt_duration(rec['cooldown_s'])} au plus aurait laisse "
                   f"{rec['calls']} appel(s) sur {len(calls)} (dont {rec['avoided_round_trips']} aller(s)-retour(s) du "
                   f"modele en moins)"
                   + (f", pour un retard de detection de {fmt_duration(rec['max_delay_s'])} au plus" if cadence["phase_changes_seen"]
                      else ", retard de detection NON ESTIMABLE (aucun changement de phase observe) : rien n'etablit que "
                           "ces appels etaient retirables sans consequence") if rec else "")
        if reasons["unavailable"] > reasons["waiting"]:
            verdict, kind = "environnement", "retry_cadence"
            why = (f"{reasons['unavailable']} reprise(s) sur {n_rt} suivent un resultat disant le service indisponible : "
                   "reessayer etait legitime")
            suggestion = ("cote outil : renvoyer un delai de reprise (retry_after) ou attendre la disponibilite avant de repondre"
                          + (f" ; {cad_txt}" if cad_txt else ""))
        elif wait_alt:
            verdict, kind = "agent", "polling_instead_of_wait"
            why = (f"{reasons['waiting']} reprise(s) sur {n_rt} sondent un traitement en cours alors que "
                   f"`{wait_alt['tool']}` (attente du meme serveur) sert {wait_alt['calls']} fois dans la session")
            suggestion = (f"candidat : attendre avec `{wait_alt['tool']}` si son contrat couvre le meme travail, "
                          "les erreurs et le delai requis ; equivalence a verifier"
                          + (f" ; autre scenario : {cad_txt}" if cad_txt else ""))
        elif is_wait_tool or timed_out:
            verdict, kind = by_tool_owner, "wait_timeout"
            used = _timeouts_used(calls)
            prof = _wait_profile(calls)
            best = (honored or {}).get(str(first.tool_name))
            wt = _wait_timing(calls, idles, iv_stats)
            why = (f"l'attente est relancee {max(timed_out, reasons['waiting'])} fois avant que ce qu'elle attend n'arrive"
                   + (f" (delai DEMANDE a l'outil : {', '.join(f'{k}={v}' for k, v in used.items())})" if used else "")
                   # * Trois durees distinctes : ce que l'agent demande, ce que dure l'appel, et l'ecart entre deux appels
                   #   (duree de l'attente + temps de reponse du modele). Les confondre fait dire « relance toutes les 50 s »
                   #   d'une attente relancee toutes les 1 min 45 s.
                   + (f" ; duree OBSERVEE d'une attente : {fmt_duration(wt['call_duration_median_s'])} (mediane)"
                      if wt["call_duration_median_s"] is not None else "")
                   + (f" ; intervalle OBSERVE entre deux relances : {fmt_duration(wt['interval_median_s'])} (median, debut a debut)"
                      if wt["interval_median_s"] is not None else "")
                   + (f", dont {fmt_duration(wt['idle_median_s'])} entre la fin d'une attente et la suivante"
                      if wt["idle_median_s"] is not None else "")
                   + (f" ; {prof['to_deadline']} attente(s) sur {prof['measured']} vont jusqu'au delai demande, "
                      f"{prof['returned_early']} rendent la main avant" if prof["measured"] else "")
                   + (f" ; delai le plus long respecte par cet outil dans la session : {fmt_duration(best)}" if best else ""))
            # * Une reprise n'est inutile que si rien n'a change entre les deux appels. Quand des reprises suivent une
            #   consigne, une modification ou une compaction, leur utilite n'est pas jugeable ici : le groupe devient un
            #   candidat a examiner, sans attribuer le gaspillage a qui que ce soit (constate le 2026-09-20 : 2 des
            #   4 reprises d'un groupe `wait_agent` suivaient une consigne ou une modification).
            explained = reasons["new_input"] + reasons["after_change"] + reasons["context_loss"]
            idle_only = reasons["waiting"] + reasons["none"]
            if explained:
                verdict, kind = "a_examiner", "wait_timeout"
                why = (f"{idle_only} reprise(s) sur {n_rt} relancent une attente sans que rien d'observable n'ait change, et "
                       f"{explained} suivent une consigne, une modification ou une compaction, sans que rien n'etablisse "
                       f"qu'elles etaient inutiles ; faits observes : " + why)
            if prof["measured"] and prof["returned_early"] > prof["to_deadline"]:
                # * L'attente rend la main avant l'echeance : une sortie intermediaire (progression) la reveille.
                suggestion = ("fait observe : l'attente rend la main avant l'echeance (sortie intermediaire du traitement attendu). "
                              "A examiner : ce que devient le nombre d'appels si la progression va dans un journal et qu'une seule "
                              "attente porte sur la fin")
            elif verdict == "a_examiner":
                # ! Aucune instruction : des faits, ce qui reste a etablir, et l'alternative d'attente si elle est connue.
                suggestion = ("a examiner sur les reprises sans rien de nouveau : l'attente va jusqu'au delai demande"
                              + (f", et un delai de {fmt_duration(best)} a deja ete respecte par cet outil dans la session"
                                 if best else ", et aucun delai plus long n'a ete observe dans la session")
                              + (f" ; outil d'attente alternatif observe : `{wait_alt['tool']}`" if wait_alt else
                                 " ; aucun outil d'attente alternatif observe : l'alternative reste inconnue")
                              + ". Ce que les donnees n'etablissent pas : si les reprises restantes etaient utiles")
            elif by_tool_owner == "agent":
                suggestion = ("fait observe : les attentes vont jusqu'au delai demande"
                              + (f", et un delai de {fmt_duration(best)} a deja ete respecte par cet outil dans la session"
                                 if best else "")
                              + ". A examiner : un delai plus long, ou une attente par evenement attendu")
            else:
                suggestion = ("cote serveur : relever le delai maximal d'attente (ou attendre jusqu'au changement d'etat) ; une "
                              "attente par evenement attendu")
        else:
            verdict, kind = by_tool_owner, "polling_cadence"
            if polling * 2 >= n_rt:
                why = f"{reasons['waiting']} reprise(s) sur {n_rt} sondent un traitement en cours"
            else:
                why = (f"suivi periodique : {n_rt} reprises a intervalle regulier (median {fmt_duration(iv_stats['median'])}), "
                       "rien d'observe entre deux et phase inchangee")
            suggestion = (("cote outil : une attente bloquante (jusqu'au changement d'etat, avec delai max) ou une cadence minimale"
                           if by_tool_owner == "outil" else
                           "consigne : attendre dans un seul appel (boucle dans le script jusqu'a la fin, avec delai max) plutot "
                           "qu'un appel par aller-retour du modele")
                          + (f" ; {cad_txt}" if cad_txt else ""))
            if _slow_polling(cadence, iv_stats, int(d.get("min_avoidable_calls", 3))):
                kind, why, suggestion = _slow_polling_texts(cadence, iv_stats, why, suggestion)
    elif values["no_gain"] * 2 >= n_rt and values["no_gain"] >= 2:
        verdict, kind = "agent", "unexplained_repeats"
        # * Un resultat identique ne prouve pas un gaspillage : verifier qu'un etat n'a pas bouge est un travail utile,
        #   et le raisonnement du modele entre les deux appels n'est pas observe. C'est un candidat a verifier.
        why = (f"{values['no_gain']} reprise(s) sur {n_rt} sans raison observee entre les deux appels et au resultat "
               "identique : candidat a verifier (une verification voulue donne aussi un resultat identique)")
        suggestion = ("a verifier sur 2 reprises avant toute consigne : si le resultat etait encore utile et en contexte, "
                      "une consigne (AGENTS.md, skill) de le reutiliser s'applique ; sinon marquer faux positif")
        if domain_a:
            kind = None      # * lecture ou execution locale : signalee par le detecteur A
    elif reasons["after_failure"] * 2 >= n_rt:
        verdict, why = "echec", f"{reasons['after_failure']} reprise(s) sur {n_rt} suivent un echec"
        suggestion = "voir le detecteur B (boucles d'erreur) pour les echecs identiques"
    elif values["useful"] * 2 >= n_rt:
        verdict = "justifie"
        why = ("reprises expliquees : " + ", ".join(f"{REASON_LABELS[k]} {v}" for k, v in reasons.most_common()
                                                    if k in ("context_loss", "new_input", "after_change"))
               + (f" ; etat change {outcomes['changed']} fois" if outcomes["changed"] else ""))
        if reasons["context_loss"] * 2 >= n_rt:
            # * Reprendre une information apres une compaction est attendu : le contexte a ete remplace. Ce n'est un
            #   gaspillage que si elle est stable, volumineuse et relue souvent ; cela se juge sur le cout, pas sur la forme.
            suggestion = (f"{reasons['context_loss']} reprise(s) suivent une compaction (contexte remplace) : relecture attendue, "
                          "aucun gaspillage demontre. A examiner seulement si le contenu relu est stable et volumineux (voir le "
                          "cout calcule du groupe)")
    elif known * 2 < n_rt:
        verdict, why = "indetermine", f"apport inconnu pour {outcomes['unknown']} reprise(s) sur {n_rt} (empreinte d'etat absente)"
    else:
        verdict = "justifie" if values["useful"] >= values["no_gain"] else "agent"
        why = (f"reprises mixtes : utiles {values['useful']}, expliquees sans apport {values['explained_no_gain']}, "
               f"sans raison ni apport {values['no_gain']}")
        if verdict == "agent" and values["no_gain"] >= 2 and not domain_a:
            kind = "unexplained_repeats"
            suggestion = "consigne : reutiliser le resultat obtenu"
    phase_known = sum(1 for c in calls if c.evidence.get("result_phase") not in (None, "unknown"))
    if n_rt >= 5 and known >= 0.8 * n_rt and (not polling or phase_known >= 0.8 * len(calls)):
        confidence = B.CONFIDENCE_HIGH
    elif n_rt >= 2 and known >= 0.5 * n_rt:
        confidence = B.CONFIDENCE_MEDIUM
    else:
        confidence = B.CONFIDENCE_LOW
    target = first.label if first.label is not None else first.mcp_tool     # * cible affichee : parametres MCP en clair compris
    return {
        "wait_timing": _wait_timing(calls, idles, iv_stats),
        "group": gk, "agent": first.agent_key, "tool": first.tool_name, "category": first.category, "op": first.op,
        "target": (str(target)[:160] if target is not None else None), "params_key": first.params_key[:200],
        "calls": len(calls), "round_trips": n_rt, "same_response": len(reps) - n_rt, "episodes": len(episodes),
        "first_time": first.start_time or first.end_time, "last_time": calls[-1].start_time or calls[-1].end_time,
        "span_s": round((ns[-1] - ns[0]) / 1e9, 1) if len(ns) > 1 else 0.0,
        "reasons": dict(reasons), "values": dict(values), "outcomes": dict(outcomes), "declared": dict(declared),
        "phases": dict(phases), "phase_changes": sum(1 for r in rt if r["phase_changed"]),
        "interval_s": iv_stats, "idle_median_s": round(median(idles), 1) if idles else None, "periodic": periodic,
        "max_per_min": _max_in_window(ns, 60 * 10**9), "max_per_10min": _max_in_window(ns, 600 * 10**9),
        "context_reread_tokens": _context_reread(rt_calls), "observed_cost": B.observed_cost(rt_calls),
        "verdict": verdict, "verdict_label": VERDICT_LABELS[verdict], "kind": kind, "why": why, "suggestion": suggestion,
        "cadence": cadence, "wait_alternative": wait_alt, "timed_out": timed_out,
        "other_agents": max(0, len(same_request_agents.get(group_key(first).split("\x1f", 1)[1], set())) - 1),
        "confidence": confidence, "call_keys": [c.key for c in calls], "seqs": [c.seq for c in calls],
        "repeats": [{k: r[k] for k in ("seq", "reason", "reason_basis", "flags", "outcome", "phase", "value", "interval_s",
                                       "idle_s", "declared", "round_trip")} for r in reps],
    }


def _slow_polling(cadence: dict[str, Any], iv_stats: dict[str, Any] | None, min_avoidable: int) -> bool:
    """Sondage deja espace (intervalle median >= budget de retard) : aucune cadence dans le budget n'evite d'appel,
    mais une attente bloquante en eviterait au moins `min_avoidable` (allers-retours du modele)."""
    if not iv_stats or iv_stats.get("median") is None or iv_stats["median"] < cadence["tolerated_delay_s"]:
        return False
    rec = cadence.get("recommended")
    if rec and rec["avoided"] >= min_avoidable:
        return False
    bw = cadence.get("blocking_wait") or {}
    return int(bw.get("avoided_round_trips") or 0) >= min_avoidable


def _slow_polling_texts(cadence: dict[str, Any], iv_stats: dict[str, Any], why: str, suggestion: str) -> tuple[str, str, str]:
    bw = cadence["blocking_wait"]
    why = (why + f" ; intervalle median {fmt_duration(iv_stats['median'])}, au-dela du budget de retard "
           f"({fmt_duration(cadence['tolerated_delay_s'])}) : aucune cadence dans ce budget n'evite d'appel, et chaque "
           "consultation coute un aller-retour du modele")
    suggestion = (suggestion + f" ; attente bloquante (rend la main au changement d'etat, plafond "
                  f"{fmt_duration(bw['max_wait_s'])}) : {bw['calls']} appel(s) au lieu de {bw['calls'] + bw['avoided']}, "
                  f"{bw['avoided_round_trips']} aller(s)-retour(s) du modele en moins"
                  + (", sans retard ajoute aux changements observes" if bw["changes"] else
                     ", aucun changement de phase observe (fin du travail non vue)")
                  + " ; hypothese : " + bw["assumption"])
    return "slow_polling", why, suggestion


def _rhythm(view: SessionView, repeat_of: dict[str, dict[str, Any]], gap_ms: int, top: int,
            unreliable: set[str] | None = None) -> list[dict[str, Any]]:
    """Rythme de chaque outil : volume, intervalles entre appels successifs d'un meme agent, pics par minute et
    par 10 minutes (tous agents : la charge que voit l'outil), part des appels identiques a un precedent."""
    by_tool: dict[str, list[Call]] = defaultdict(list)
    for c in view.calls:
        if c.agent_key not in (unreliable or set()):
            by_tool[c.tool_name or "?"].append(c)
    rows: list[dict[str, Any]] = []
    for tool, cs in by_tool.items():
        ns = sorted(c.order_ns for c in cs if c.order_ns)
        by_agent: dict[str, list[Call]] = defaultdict(list)
        for c in cs:
            by_agent[c.agent_key].append(c)
        intervals: list[float] = []
        for seq in by_agent.values():
            for a, b in zip(seq, seq[1:]):
                if a.order_ns and b.order_ns and not B.same_response(a, b, gap_ms)[0]:
                    intervals.append((b.order_ns - a.order_ns) / 1e9)
        reps = [repeat_of[c.key] for c in cs if c.key in repeat_of]
        dur = [c.duration_ms for c in cs if isinstance(c.duration_ms, int)]
        rows.append({
            "tool": tool, "calls": len(cs), "agents": len(by_agent),
            "span_s": round((ns[-1] - ns[0]) / 1e9, 1) if len(ns) > 1 else 0.0,
            "interval_median_s": round(median(intervals), 1) if intervals else None,
            "interval_p10_s": round(_q(intervals, 0.1), 1) if intervals else None,
            "max_per_min": _max_in_window(ns, 60 * 10**9), "max_per_10min": _max_in_window(ns, 600 * 10**9),
            "identical_repeats": len(reps), "repeats_round_trip": sum(1 for r in reps if r["round_trip"]),
            "repeats_no_gain": sum(1 for r in reps if r["value"] in ("no_gain", "explained_no_gain")),
            "duration_ms_sum": sum(dur) if dur else None,
        })
    rows.sort(key=lambda r: (r["calls"], r["identical_repeats"]), reverse=True)
    return rows[:top]


def _totals(groups: list[dict[str, Any]]) -> dict[str, Any]:
    by_verdict: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    calls = rts = 0
    for g in groups:
        by_verdict[g["verdict"]] += g["round_trips"]
        by_reason.update(g["reasons"])
        calls += g["calls"]
        rts += g["round_trips"]
    return {"groups": len(groups), "calls": calls, "round_trips": rts, "round_trips_by_verdict": dict(by_verdict),
            "round_trips_by_reason": dict(by_reason)}


# ---------------------------------------------------------------------------- signalements
_TITLES = {
    "polling_cadence": "Sondage a cadence serree",
    "slow_polling": "Sondage lent : chaque consultation coute un aller-retour du modele",
    "polling_instead_of_wait": "Sondage alors qu'un outil d'attente existe",
    "wait_timeout": "Attente relancee a chaque echeance",
    "retry_cadence": "Reessais contre un service indisponible",
    "unexplained_repeats": "Appel refait sans raison ni apport",
}


def _eligible(g: dict[str, Any], min_avoidable: int) -> bool:
    kind = g["kind"]
    if not kind:
        return False
    if kind in ("polling_cadence", "retry_cadence"):
        rec = (g.get("cadence") or {}).get("recommended")
        return bool(rec) and rec["avoided"] >= min_avoidable      # * rien de chiffrable : le tableau garde le groupe
    if kind == "slow_polling":
        bw = (g.get("cadence") or {}).get("blocking_wait") or {}
        return int(bw.get("avoided_round_trips") or 0) >= min_avoidable
    if kind == "unexplained_repeats":
        return g["values"].get("no_gain", 0) >= 2
    return g["round_trips"] >= 2


def _sum(groups: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: Counter[str] = Counter()
    for g in groups:
        out.update(g.get(key) or {})
    return dict(out)


def detect(view: SessionView, cfg: dict[str, Any]) -> list[B.Finding]:
    """Un signalement par habitude (nature de la repetition x outil), qui rassemble ses groupes : 30 cellules
    attendues de la meme facon sont une seule habitude a corriger, pas 30 signalements."""
    d = cfg.get("detectors", {}).get("repeated_calls", {})
    min_avoidable = int(d.get("min_avoidable_calls", 3))
    res = analyse(view, cfg)
    by_key = {c.key: c for c in view.calls}
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for g in res["groups"]:
        if _eligible(g, min_avoidable):
            buckets[(str(g["kind"]), str(g["tool"]))].append(g)
    findings: list[B.Finding] = []
    for (kind, tool), gs in buckets.items():
        gs.sort(key=lambda g: (g["round_trips"], g["calls"]), reverse=True)
        lead = gs[0]
        members = [by_key[k] for g in gs for k in g["call_keys"] if k in by_key]
        rt_members = [by_key[g["call_keys"][i + 1]] for g in gs for i, r in enumerate(g["repeats"])
                      if r["round_trip"] and g["call_keys"][i + 1] in by_key]
        calls = sum(g["calls"] for g in gs)
        rts = sum(g["round_trips"] for g in gs)
        free = sum(g["same_response"] for g in gs)
        reasons, declared, outcomes = _sum(gs, "reasons"), _sum(gs, "declared"), _sum(gs, "outcomes")
        ctx_tokens = [g["context_reread_tokens"] for g in gs if isinstance(g.get("context_reread_tokens"), int)]
        used = _timeouts_used(members)
        medians = [g["interval_s"]["median"] for g in gs if g.get("interval_s")]
        highs = [g for g in gs if g["confidence"] == B.CONFIDENCE_HIGH]
        confidence = (B.CONFIDENCE_HIGH if highs and rts >= 5 else
                      B.CONFIDENCE_MEDIUM if any(g["confidence"] != B.CONFIDENCE_LOW for g in gs) else B.CONFIDENCE_LOW)
        reasons_txt = ", ".join(f"{REASON_LABELS.get(k, k)} {v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1]))
        declared_txt = ", ".join(f"{DECLARED_LABELS.get(k, k)} {v}" for k, v in sorted(declared.items(), key=lambda kv: -kv[1]))
        where = f"{len(gs)} cible(s) ou parametre(s) distincts" if len(gs) > 1 else f"cible {lead.get('target') or '-'!s:.80}"
        explanation = (f"{tool} : {calls} appels refaits a l'identique ({where}) ; {rts} reprise(s) ont coute un aller-retour "
                       f"du modele" + (f", {free} autre(s) etaient dans une meme reponse ou une boucle de script (aucun "
                                       f"aller-retour)" if free else "") + ". "
                       f"Raisons observees : {reasons_txt or 'aucune'}. "
                       + (f"Raisons annoncees par l'agent : {declared_txt}. " if declared_txt else "")
                       + (f"Intervalle OBSERVE entre deux appels, median par groupe : {', '.join(fmt_duration(m) for m in medians[:5])}. "
                          if medians else "")
                       + (f"Delai DEMANDE a l'outil (parametre) : {', '.join(f'{k}={v}' for k, v in used.items())}. " if used else "")
                       + f"Verdict : {lead['verdict_label']} : {lead['why']}.")
        if ctx_tokens:
            explanation += (f" Entree des reponses qui ont decide ces reprises : {sum(ctx_tokens)} tokens (releves par reponse, "
                            f"additionnes, en grande partie en cache) ; c'est la taille du contexte a ces moments-la, pas un "
                            f"cout supplementaire demontre.")
        findings.append(B.Finding(
            rule_id=RULE_ID, rule_version=RULE_VERSION, kind=kind,
            # * Un verdict non attribue se lit des le titre : ni « ameliorable », ni reproche a l'agent.
            title=(("Candidat a examiner : " if lead["verdict"] == "a_examiner" else "")
                   + f"{_TITLES[kind]} : {tool} ({calls} appels, {rts} aller(s)-retour(s)"
                   + (f", {len(gs)} groupes)" if len(gs) > 1 else ")")),
            confidence=confidence,
            confidence_rationale=(f"{len(gs)} groupe(s), {rts} reprise(s) avec aller-retour ; apport connu pour "
                                  f"{rts - outcomes.get('unknown', 0)} ; phase lue dans le resultat pour "
                                  f"{sum(1 for c in members if c.evidence.get('result_phase') not in (None, 'unknown'))}/"
                                  f"{len(members)} appels. " + B.LIMIT_HEURISTIC),
            calls=[c.key for c in members], call_refs=B.refs(members[:30]),
            evidence={"tool": tool, "kind": kind, "verdict": lead["verdict"], "groups": len(gs), "calls": calls,
                      "round_trips": rts, "same_response": free, "reasons": reasons, "declared": declared, "outcomes": outcomes,
                      "phases": _sum(gs, "phases"), "context_reread_tokens": sum(ctx_tokens) if ctx_tokens else None,
                      "timeouts_used": used,
                      # * « inconnue » explicite : aucun outil d'attente alternatif n'a ete observe, ce qui ne veut
                      #   pas dire qu'il n'en existe pas.
                      "wait_alternative": lead.get("wait_alternative") or "aucune observee dans la session (inconnue)",
                      "top_groups": [{"agent": g["agent"], "target": g.get("target"), "calls": g["calls"],
                                      "round_trips": g["round_trips"], "interval_s": g.get("interval_s"),
                                      "max_per_min": g["max_per_min"], "why": g["why"]} for g in gs[:8]],
                      "cadence": lead["cadence"]},
            explanation=explanation,
            counter_indications=[
                "Le raisonnement du modele entre deux appels n'est pas observe : seuls les faits (resultats, actions, "
                "messages) et les categories annoncees dans ses commentaires le sont.",
                "Un etat identique a l'empreinte (horodatages neutralises) peut cacher un detail qui comptait pour l'agent.",
                "La simulation de cadence suppose qu'un etat observe persiste jusqu'a l'appel suivant.",
            ],
            missing_data=[m for m in (
                None if not outcomes.get("unknown") else f"apport inconnu pour {outcomes['unknown']} reprise(s)",
                None if declared else "aucune raison annoncee par l'agent (commentaires non importes ou absents)",
                None if lead["verdict"] != "a_examiner" else
                "utilite des reprises qui suivent une consigne, une modification ou une compaction : non etablie",
                None if lead["verdict"] != "a_examiner" or lead.get("wait_alternative") else
                "aucun outil d'attente alternatif observe dans la session : l'alternative reste inconnue",
            ) if m],
            observed_cost=B.observed_cost(rt_members),
            proposal={"type": "repeated_calls", "verdict": lead["verdict"], "text": lead["suggestion"], "cadence": lead["cadence"]},
            validation_protocol=(
                ["Relire les reprises sans rien de nouveau : le resultat precedent etait-il encore utilisable ?",
                 "Etablir s'il existe un outil d'attente utilisable ici ; sans lui, aucune correction n'est chiffrable.",
                 "Marquer le signalement : agentwatch feedback --finding <id> --mark relevant|false-positive."]
                if lead["verdict"] == "a_examiner" else
                ["Relire 2 reprises du groupe principal : la raison observee et la raison annoncee concordent-elles ?",
                 "Appliquer la suggestion (consigne, delai, attente bloquante), puis comparer le nombre d'appels et le retard "
                 "de detection sur une session comparable (agentwatch trends).",
                 "Marquer le signalement : agentwatch feedback --finding <id> --mark relevant|false-positive."]),
        ))
    return findings
