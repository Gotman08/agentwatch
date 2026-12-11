"""Detecteur B : boucles d'erreurs.

Regle : au moins `min_failures` echecs de meme signature d'erreur sur une operation
comparable (meme outil, meme cible, memes parametres) dans la fenetre, sans correction
observable des preconditions entre deux echecs.

Distinctions :
- persistent : aucun succes de la meme operation apres la serie ;
- transient_recovered : la meme operation finit par reussir sans correction observee
  (retry transitoire, eventuellement avec backoff) -> informatif, confiance basse ;
- interruption humaine (statut interrupted) : jamais comptee ;
- refus de permission (denied) : signale a part, ce n'est pas une erreur d'execution.
"""

from __future__ import annotations

import re
from typing import Any

from agentwatch.core import normalize as N
from agentwatch.core import schema as S
from agentwatch.core.correlate import Call, SessionView
from agentwatch.detectors import base as B

RULE_ID = "B.error_loops"
RULE_VERSION = "1.1"
_FAIL = {S.STATUS_ERROR, S.STATUS_TIMEOUT}

_CAUSE_HINTS: list[tuple[str, str]] = [
    ("no such file", "precondition manquante : fichier ou chemin absent"),
    ("not found", "precondition manquante : commande, module ou fichier introuvable"),
    ("enoent", "precondition manquante : chemin absent"),
    ("permission", "permission ou sandbox insuffisante"),
    ("denied", "permission ou sandbox insuffisante"),
    ("timeout", "operation trop longue pour le delai configure"),
    ("timed out", "operation trop longue pour le delai configure"),
    ("syntax", "erreur de syntaxe dans l'entree construite par le modele"),
    ("modulenotfound", "dependance Python absente"),
    ("import", "dependance ou chemin d'import incorrect"),
    ("connection", "service reseau ou serveur MCP indisponible"),
    ("refused", "service reseau ou serveur MCP indisponible"),
    ("ssh", "connexion distante rompue : corriger la session (reconnexion, cle, VPN) plutot que relancer"),
    ("session", "session distante perdue : relancer ne la retablit pas"),
    ("interrompu", "service distant interrompu : attendre ou reconnecter, pas relancer a l'identique"),
    ("exit code", "commande en echec : voir le code de sortie"),
]
# * Entree refusee par la validation de l'outil (schema MCP, argparse, pydantic, JSON-RPC -32602) : l'appel est mal
#   forme, le service va bien. Relancer ou se reconnecter n'y change rien ; c'est le schema, les valeurs par defaut ou
#   le message d'erreur de l'outil qui guident (ou non) le modele vers la bonne forme.
# ! Mots entiers : `test_validation.py`, `cache invalidation`, `fatal: not a valid object name` (git) ou un simple
#   `Bad Request` ne sont pas des entrees refusees par un schema.
_VALIDATION_RE = re.compile(
    r"(?i)\bvalidation ?errors?\b|\bvalidation (?:failed|failure)\b|\bfailed (?:schema |input )?validation\b|"
    r"\b(?:schema|input|argument|parameter|request) validation\b|"
    r"\binvalid[ _-]?(?:param\w*|arg\w*|input|type|value|request|enum|choice)\b|\binvalid \w+ value\b|-32602|"
    r"\brequired (?:property|field|parameter|argument|option)\b|\bfield required\b|\barguments? (?:is|are) required\b|"
    r"\bmissing (?:required )?(?:param|arg|field|propert|value)\w*|\bunexpected (?:keyword )?argument\b|"
    r"\bunknown (?:param|arg|field|propert|option)\w*|\bunrecognized (?:param|arg|option)\w*|\badditional propert\w*|"
    r"\bmust be (?:one of|a |an |of type)|\bexpected (?:a |an )?(?:string|number|integer|boolean|array|object|one of)\b|"
    r"\b(?:is not|should be) a valid (?:string|number|integer|int|float|boolean|bool|list|array|object|dict|value|"
    r"choice|enum|option|url|uuid|date|email)\b")
# * Formes qui ne laissent aucun doute (code JSON-RPC, erreur de validation nommee, parametre requis) : elles l'emportent
#   sur un mot de connexion du meme message (`ssh_host: field required`) ; sinon la piste de connexion est gardee.
_STRONG_VALIDATION_RE = re.compile(
    r"(?i)-32602|\bvalidation ?errors?\b|\binvalid[ _-]?(?:params|parameters?|arguments?)\b|"
    r"\brequired (?:property|field|parameter|argument)\b|\bfield required\b|\bmissing required\b")
_CONNECTION_NEEDLES = {"connection", "refused", "ssh", "session", "interrompu"}
_VALIDATION_HINT = ("entree refusee par la validation de l'outil : parametre manquant, mal type ou hors des valeurs "
                    "permises ; relancer a l'identique ne change rien")
_CONNECTION_RE = re.compile(r"(?i)connection|refused|unreachable|ssh|session (?:lost|expired|closed|perdue)|not active|"
                            r"pas actif|interrompu|disconnected|deconnect|broken pipe|reset by peer|timed? ?out|econn")
_MCP_TOOLING = {
    "validation": ("Cote serveur MCP : la validation refuse l'entree construite par le modele. Rendre le schema explicite "
                   "(types, valeurs permises, exemples), donner une valeur par defaut aux parametres optionnels, et un "
                   "message d'erreur qui nomme le parametre fautif et la forme attendue ; une reconnexion n'y changerait rien."),
    "connection": ("Cote serveur MCP : renvoyer les pannes avec isError=true et un code stable (ex. SSH_SESSION_LOST) ; "
                   "fournir un outil d'attente/reconnexion avec delai plutot que de laisser le client interroger l'etat ; "
                   "apres N echecs identiques, le dire explicitement dans la reponse."),
    "other": ("Cote serveur MCP : renvoyer l'echec avec isError=true et un message qui dit la cause et la correction "
              "attendue (parametre, precondition, etat du service), pour que le modele ne relance pas a l'aveugle."),
}


def cause_kind(signature: str | None, summary: str | None = None) -> str | None:
    """validation | connection | None, lu dans la signature puis dans le resume d'erreur (deja masque). Un message qui
    porte les deux pistes reste une panne de connexion, sauf validation sans ambiguite (`_STRONG_VALIDATION_RE`)."""
    text = " ".join(t for t in (signature, summary) if t)
    if not text:
        return None
    connection = _CONNECTION_RE.search(text) is not None
    if _VALIDATION_RE.search(text) and (not connection or _STRONG_VALIDATION_RE.search(text)):
        return "validation"
    return "connection" if connection else None


def _hypotheses(signature: str | None, summary: str | None = None) -> list[str]:
    if not signature:
        return ["signature d'erreur absente : cause non determinable"]
    low = signature.lower()
    validation = cause_kind(signature, summary) == "validation"
    # * Entree refusee : le service a repondu, une piste de connexion (`session_id is required`) serait trompeuse.
    out = [_VALIDATION_HINT] if validation else []
    out += [text for needle, text in _CAUSE_HINTS
            if needle in low and text not in out and not (validation and needle in _CONNECTION_NEEDLES)]
    return out or ["cause non reconnue a partir de la signature (hypothese a formuler manuellement)"]


def _retry_text(c: Call, default: str) -> str:
    """Conseil principal : corriger la forme de l'entree pour une validation, sinon le conseil de la regle."""
    if cause_kind(c.error_signature, c.error_summary) == "validation":
        return ("Corriger l'entree d'apres le message de validation (parametre manquant, type, valeurs permises) avant de "
                "relancer : la meme entree sera refusee a nouveau.")
    return default


def mcp_tooling(c: Call) -> list[str]:
    """Conseil au serveur MCP selon la nature de l'echec : schema et message pour une validation, reconnexion pour
    une panne de connexion, message explicite sinon."""
    if c.category != S.CAT_MCP:
        return []
    return [_MCP_TOOLING[cause_kind(c.error_signature, c.error_summary) or "other"]]


def is_soft_failure(c: Call) -> bool:
    """Echec probable que le client n'a pas signale : statut non expose (Codex) ou reponse MCP 'reussie' dont le
    texte decrit une erreur (evidence.error_hint), avec une signature d'erreur."""
    if not (c.evidence.get("error_hint") and c.error_signature):
        return False
    return c.status == S.STATUS_UNKNOWN or (c.status == S.STATUS_SUCCESS and c.category == S.CAT_MCP)


def _is_failure(c: Call) -> bool:
    """Echec signale par le client (erreur, delai, refus), ou echec probable (voir is_soft_failure)."""
    return c.status in _FAIL or c.status == S.STATUS_DENIED or is_soft_failure(c)


def _succeeded(c: Call) -> bool:
    """Succes reel : un succes MCP dont le texte decrit une panne n'en est pas un."""
    return c.status == S.STATUS_SUCCESS and not is_soft_failure(c)


def _loop_key(c: Call) -> str:
    return f"{c.agent_key}|{c.tool_name}|{c.target_key}|{c.params_key}|{c.error_signature}"


def _correction_between(a: Call, b: Call, index: B.CallIndex, case_insensitive: bool) -> tuple[list[str], list[str]]:
    """(corrections observees, indices d'effet inconnu) entre deux echecs."""
    observed: list[str] = []
    unknown: list[str] = []
    paths = set()
    if a.target_key and a.target_key.startswith("path:"):
        paths.add(a.target_key[len("path:"):].split("::", 1)[-1])
    for p in a.params.get("shell_paths") or []:
        if isinstance(p, str):
            k = N.path_key(N.normalize_path(p, a.project_dir, a.cwd), case_insensitive)
            if k:
                paths.add(k)
    for w in index.between(a, b):
        if w.agent_key != a.agent_key:
            continue
        if a.category == S.CAT_MCP:
            # * Echec d'un outil MCP (ressource distante) : une ecriture locale ne le corrige pas ;
            #   seul un autre appel MCP non-lecture vers le meme serveur peut avoir agi.
            if w.category == S.CAT_MCP and w.mcp_server == a.mcp_server and w.op != "mcp_read" and w.tool_name != a.tool_name:
                unknown.append(f"#{w.seq} {w.tool_name} (action MCP sur le meme serveur)")
            continue
        if w.is_write_like:
            touched = set()
            if w.target_key and w.target_key.startswith("path:"):
                touched.add(w.target_key[len("path:"):].split("::", 1)[-1])
            for key in ("patch_paths", "shell_paths"):
                for p in w.params.get(key) or []:
                    if isinstance(p, str):
                        k = N.path_key(N.normalize_path(p, w.project_dir, w.cwd), case_insensitive)
                        if k:
                            touched.add(k)
            if paths & touched or (w.category == S.CAT_SHELL and not paths):
                observed.append(f"#{w.seq} {w.tool_name} sur {w.target!r}")
            elif w.category == S.CAT_SHELL:
                unknown.append(f"#{w.seq} commande d'ecriture sans cible reconnue")
        elif w.unknown_effect:
            unknown.append(f"#{w.seq} {w.tool_name} (effet inconnu)")
    return observed, unknown


def _same_failure_different_inputs(index: B.CallIndex, reported: set[str], min_failures: int, window_calls: int,
                                    window_seconds: int) -> list[B.Finding]:
    """Meme outil, meme signature d'erreur, entrees differentes : la meme panne revient (connexion a un service,
    chemins devines). Constate le 2026-09-19 sur Codex : `Remote Python execution failed ... connection aborted`
    5 fois avec 5 scripts differents, invisible pour la regle par operation identique."""
    groups: dict[str, list[list[Call]]] = {}
    for c in index.calls:
        # * Echecs signales (erreur, delai) et echecs MCP « reussis » dont le texte decrit une panne.
        if c.key in reported or not (c.status in _FAIL or is_soft_failure(c)) or not c.error_signature:
            continue
        key = f"{c.agent_key}|{c.tool_name}|{c.error_signature}"
        runs = groups.setdefault(key, [[]])
        if runs[-1] and not B.within_window(runs[-1][-1], c, window_calls, window_seconds):
            runs.append([])
        runs[-1].append(c)
    out: list[B.Finding] = []
    for key, runs in groups.items():
        for run in runs:
            inputs = {(c.target_key, c.params_key) for c in run}
            if len(run) < min_failures or len(inputs) < 2:
                continue
            first = run[0]
            recovered = any(_succeeded(c) and c.tool_name == first.tool_name and c.agent_key == first.agent_key
                            for c in index.span(first, run[-1]))
            soft = sum(1 for c in run if is_soft_failure(c))
            conf = B.CONFIDENCE_LOW if recovered else B.CONFIDENCE_MEDIUM
            out.append(B.Finding(
                rule_id=RULE_ID, rule_version=RULE_VERSION, kind="same_failure_different_inputs",
                title=f"{len(run)} echecs {first.tool_name} de meme signature sur {len(inputs)} entrees differentes",
                confidence=conf,
                confidence_rationale=(f"meme outil et meme signature {len(run)} fois dans la fenetre, avec des entrees differentes : "
                                      "la cause ne tient pas a l'entree" + (" ; l'outil a reussi entre-temps (panne intermittente)"
                                                                            if recovered else "") + ". " + B.LIMIT_HEURISTIC),
                calls=[c.key for c in run], call_refs=B.refs(run),
                evidence={"error_signature": first.error_signature, "error_summary_first": first.error_summary,
                          "distinct_inputs": len(inputs), "exit_codes": [c.exit_code for c in run],
                          "recovered_between": recovered, "statuses": [c.status for c in run], "soft_errors": soft,
                          "cause_kind": cause_kind(first.error_signature, first.error_summary)},
                explanation=(f"{first.tool_name} a echoue {len(run)} fois avec la meme signature {first.error_signature!r} "
                             f"sur {len(inputs)} entrees differentes : changer l'entree n'a pas change l'erreur."),
                counter_indications=[
                    "Des entrees differentes peuvent echouer pour des raisons differentes que la signature normalisee confond.",
                    "Une panne externe (service, reseau) n'est pas une erreur du modele, mais la relancer a l'identique coute des appels.",
                ],
                missing_data=["raisonnement du modele entre les tentatives non observe"],
                observed_cost=B.observed_cost(run),
                proposal={"type": "fix_common_cause", "hypotheses": _hypotheses(first.error_signature, first.error_summary),
                          "text": _retry_text(first, "Traiter la cause commune avant de reessayer (etat du service, chemin reel via "
                                              "un listage ou une recherche) ; pour un service, un outil d'etat ou de reconnexion "
                                              "evite les tentatives a l'aveugle."),
                          "tooling": mcp_tooling(first)},
                validation_protocol=[
                    "Relire les resumes d'erreur masques et confirmer une cause commune.",
                    "Verifier si l'etat du service ou le chemin a ete controle avant les tentatives.",
                    "Marquer le signalement : agentwatch feedback --finding <id> --mark relevant|false-positive.",
                ],
            ))
    return out


def detect(view: SessionView, cfg: dict[str, Any]) -> list[B.Finding]:
    d = cfg.get("detectors", {}).get("error_loops", {})
    min_failures = int(d.get("min_failures", 3))
    window_calls = int(d.get("window_calls", 40))
    window_seconds = int(d.get("window_seconds", 1800))
    case_insensitive = bool(cfg.get("case_insensitive_paths", False))
    calls = view.calls
    index = B.CallIndex(calls)
    chains: dict[str, list[Call]] = {}
    closed: list[tuple[str, list[Call]]] = []
    findings: list[B.Finding] = []

    for c in calls:
        if c.status == S.STATUS_INTERRUPTED:
            continue  # * annulation humaine ou du client : jamais une boucle du modele
        if _is_failure(c):
            key = _loop_key(c)
            chain = chains.get(key)
            if chain:
                prev = chain[-1]
                observed, _ = _correction_between(prev, c, index, case_insensitive)
                if not B.within_window(prev, c, window_calls, window_seconds) or observed:
                    closed.append((key, chain))
                    chains[key] = [c]
                    continue
                chain.append(c)
            else:
                chains[key] = [c]
    closed.extend(chains.items())
    reported: set[str] = {c.key for _, chain in closed if len(chain) >= min_failures for c in chain}
    findings.extend(_same_failure_different_inputs(index, reported, min_failures, window_calls, window_seconds))

    for key, chain in closed:
        if len(chain) < min_failures:
            continue
        first, last = chain[0], chain[-1]
        # ? Succes ulterieur de la meme operation (sans correction) => retry transitoire.
        later_success = next((c for c in index.after(last) if c.agent_key == first.agent_key and c.tool_name == first.tool_name
                              and c.target_key == first.target_key and c.params_key == first.params_key
                              and _succeeded(c) and B.within_window(last, c, window_calls, window_seconds)), None)
        unknown_hints: list[str] = []
        for a, b in zip(chain, chain[1:]):
            _, unk = _correction_between(a, b, index, case_insensitive)
            unknown_hints.extend(unk)
        gaps = [(b.order_ns - a.order_ns) / 1e9 for a, b in zip(chain, chain[1:]) if a.order_ns and b.order_ns]
        backoff = len(gaps) >= 2 and all(g2 >= g1 * 1.5 for g1, g2 in zip(gaps, gaps[1:]))
        denied = first.status == S.STATUS_DENIED
        if later_success:
            kind = "transient_recovered"
            conf = B.CONFIDENCE_LOW
            why = ("la meme operation a fini par reussir sans correction observee : retry transitoire probable"
                   + (" avec backoff croissant" if backoff else ""))
        elif denied:
            kind = "repeated_denial"
            conf = B.CONFIDENCE_MEDIUM
            why = "refus repetes de la meme operation ; un refus n'est pas une erreur d'execution"
        elif unknown_hints:
            kind = "persistent"
            conf = B.CONFIDENCE_MEDIUM
            why = "echecs identiques repetes, mais un appel a effet inconnu s'est intercale (correction possible non observable)"
        else:
            kind = "persistent"
            conf = B.CONFIDENCE_HIGH
            why = f"{len(chain)} echecs de meme signature sans aucune modification observee entre eux"
        if any(c.status == S.STATUS_UNKNOWN for c in chain):
            # ? Codex : le code de sortie n'est pas expose ; l'echec est infere du texte de sortie.
            kind = kind + "_probable" if kind == "persistent" else kind
            if conf == B.CONFIDENCE_HIGH:
                conf = B.CONFIDENCE_MEDIUM
            why += " ; statut d'execution non expose par le client, echec infere du texte de sortie (indice heuristique)"
        elif any(c.status == S.STATUS_SUCCESS and c.evidence.get("error_hint") for c in chain):
            # ? Serveur MCP qui renvoie une panne comme un resultat normal (isError=false).
            kind = kind + "_probable" if kind == "persistent" else kind
            if conf == B.CONFIDENCE_HIGH:
                conf = B.CONFIDENCE_MEDIUM
            why += (" ; le serveur MCP a renvoye ces reponses comme des succes (isError=false) alors que leur texte "
                    "decrit une panne : echec infere du texte (indice heuristique)")
        members = chain + ([later_success] if later_success else [])
        findings.append(B.Finding(
            rule_id=RULE_ID, rule_version=RULE_VERSION, kind=kind,
            title=f"{len(chain)} echecs identiques : {first.tool_name} sur {first.target!r}",
            confidence=conf, confidence_rationale=why + ". " + B.LIMIT_HEURISTIC,
            calls=[c.key for c in members], call_refs=B.refs(members),
            evidence={
                "error_signature": first.error_signature, "error_summary_first": first.error_summary,
                "statuses": [c.status for c in chain], "exit_codes": [c.exit_code for c in chain],
                "gaps_seconds": [round(g, 1) for g in gaps], "backoff_pattern": backoff,
                "unknown_effect_calls_between": unknown_hints, "later_success_seq": later_success.seq if later_success else None,
                "target": first.target, "params": first.params,
                "soft_errors": sum(1 for c in chain if is_soft_failure(c)),
                "cause_kind": cause_kind(first.error_signature, first.error_summary),
            },
            explanation=(f"La meme operation ({first.tool_name}, cible {first.target!r}) a echoue {len(chain)} fois avec la "
                         f"signature {first.error_signature!r}. " +
                         ("Elle a ensuite reussi sans modification observee." if later_success else
                          "Aucun succes ulterieur ni correction observable des preconditions.")),
            counter_indications=[
                "Un test intentionnel (verifier qu'une commande echoue) produirait le meme motif.",
                "Une correction hors des outils observes (edition manuelle, service externe) n'est pas visible.",
                "Les causes proposees sont des hypotheses etayees par la signature, pas des certitudes.",
            ],
            missing_data=[m for m in (
                "code de sortie absent" if all(c.exit_code is None for c in chain) else None,
                "durees inconnues" if all(c.duration_ms is None for c in chain) else None,
            ) if m],
            observed_cost=B.observed_cost(chain),
            proposal={
                "type": "fix_precondition_before_retry",
                "hypotheses": _hypotheses(first.error_signature, first.error_summary),
                "text": _retry_text(first, "Verifier la precondition (chemin, dependance, permission, delai) avant de relancer, "
                                           "ou limiter le nombre de tentatives identiques dans les instructions du projet."),
                "tooling": mcp_tooling(first),
            },
            validation_protocol=[
                "Relire le resume d'erreur masque et confirmer que la signature designe bien la meme cause.",
                "Verifier dans le transcript si une correction a eu lieu hors des outils observes.",
                "Marquer le signalement : agentwatch feedback --finding <id> --mark relevant|false-positive.",
            ],
        ))
    return findings
