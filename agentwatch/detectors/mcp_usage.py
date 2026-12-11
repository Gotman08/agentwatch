"""Detecteur H : usage des outils MCP.

Trois regles, chacune sur des faits observes :
- `pagination_loop` : un meme outil MCP rappele sur une meme cible page apres page (seuls les parametres de position
  changent : page, cursor, offset...), une page par reponse du modele, dans des reponses successives ;
- `serial_in_response` : des appels MCP emis par UNE reponse du modele (requete emettrice connue) ont tourne l'un apres
  l'autre : aucun recouvrement et somme des durees proche de leur etendue. La CAUSE n'est pas observable : dependance
  entre les appels, client ou serveur qui les enchaine, script qui attend chaque resultat. Un signalement par ensemble
  d'outils (les reponses qui repetent le meme enchainement y sont reunies) ;
- `oversized_output` : sorties visibles par le modele au-dela de `warn_tokens` (alerte) ou `high_tokens` (fort) ; tokens
  mesures (croissance du contexte de la requete qui consomme la sortie) sinon ESTIMES (octets visibles / 4).

# * Un appel lance depuis un script en mode code (Codex : `call_identity_basis` = "last_open_exec_in_log") ne rend pas
#   sa sortie au modele : seul ce que le script imprime entre dans le contexte. Il compte dans les series et les appels
#   enchaines, jamais dans les sorties trop grosses.
# ! Une serie (pages, identifiants) ne se lit que dans des reponses SUCCESSIVES de l'agent, une par reponse : une
#   reponse qui fait autre chose entre deux appels peut avoir choisi la suite d'apres ce qu'elle a lu.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from agentwatch.core import normalize as N
from agentwatch.core import schema as S
from agentwatch.core.correlate import _VOLATILE_PARAMS, Call, SessionView
from agentwatch.core.usage import BYTES_PER_TOKEN
from agentwatch.detectors import base as B

RULE_ID = "H.mcp_usage"
RULE_VERSION = "1.0"
DEFAULTS = {"warn_tokens": 10_000, "high_tokens": 25_000, "min_pages": 3, "min_series": 3, "min_serial_calls": 3,
            "min_serial_ms": 3_000, "serial_ratio": 0.8, "overlap_tolerance_ms": 50}
SERIAL_LISTED = 20            # * groupes detailles dans un signalement d'appels enchaines (les autres comptes seulement)
IN_SCRIPT = "last_open_exec_in_log"
_FAILED = {S.STATUS_ERROR, S.STATUS_TIMEOUT, S.STATUS_DENIED, S.STATUS_INTERRUPTED}
# * Cles de parametres comparees sans casse ni separateur (`page_token` = `pageToken` = "pagetoken").
_POSITION_KEYS = {"page", "cursor", "offset", "start", "skip", "after", "before", "marker", "continuation", "pagetoken",
                  "nexttoken", "nextpagetoken", "nextcursor", "startcursor", "pagenumber", "startindex",
                  "continuationtoken", "startat", "startafter", "pageindex"}
_SIZE_KEYS = {"limit", "pagesize", "perpage", "maxresults", "maxitems", "pagelimit"}
_ID_WORDS = {"id", "ids", "uuid", "uuids", "key", "keys", "number", "path", "paths", "file", "files", "name", "names",
             "uri", "uris", "url", "urls", "slug", "ref", "sha", "handle"}
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_WORD_RE = re.compile(r"[a-z0-9]+")


def typed(value: Any, default: Any) -> Any:
    """Valeur de configuration convertie au type de sa valeur par defaut ; absente ou illisible : la valeur par defaut."""
    if value is None or isinstance(value, bool) != isinstance(default, bool):
        return default
    try:
        return type(default)(value)
    except (TypeError, ValueError):
        return default


def settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Seuils du detecteur (`detectors.mcp_usage.*`), valeurs par defaut sinon."""
    user = (((cfg or {}).get("detectors") or {}).get("mcp_usage") or {})
    out = {k: typed(user.get(k), v) for k, v in DEFAULTS.items()}
    out["same_response_gap_ms"] = typed(((((cfg or {}).get("detectors") or {}).get("batchable") or {})
                                         .get("same_response_gap_ms")), 2000)
    return out


# ---------------------------------------------------------------------------------------------- faits par appel
def is_mcp(c: Call) -> bool:
    return bool(c.mcp_server)


def in_script(c: Call) -> bool:
    """Appel lance par un script en mode code : sa sortie va au script, pas au modele."""
    return c.evidence.get("call_identity_basis") == IN_SCRIPT


def failed(c: Call) -> bool:
    return c.status in _FAILED


def visible_bytes(c: Call) -> tuple[int | None, str]:
    """(taille de ce que le modele recoit, base) : `in_script` (rien, la sortie va au script), `visible` (texte rendu
    par l'import, images a leur poids nominal), `serialized` (reponse serialisee : majorant), `unknown`."""
    if in_script(c):
        return None, "in_script"
    text = c.evidence.get("text_chars")
    if isinstance(text, int) and not isinstance(text, bool):
        from agentwatch.collector.rollouts import IMAGE_WEIGHT_CHARS     # * meme poids que le partage des tokens a l'import
        return text + int(c.evidence.get("image_parts") or 0) * IMAGE_WEIGHT_CHARS, "visible"
    if isinstance(c.output_size_bytes, int) and not isinstance(c.output_size_bytes, bool):
        return c.output_size_bytes, "serialized"
    return None, "unknown"


def visible_tokens(c: Call, added: dict[str, float]) -> tuple[int | None, str]:
    """(tokens de la sortie dans le contexte du modele, base) : `measured` (croissance du contexte), sinon estimation
    octets / 4 (`estimate_visible`, `estimate_serialized`) ; `in_script` et `unknown` donnent None."""
    if in_script(c):
        return None, "in_script"
    a = added.get(c.key)
    if a is not None and a > 0:
        return round(a), "measured"
    nbytes, basis = visible_bytes(c)
    if nbytes is None:
        return None, basis
    return round(nbytes / BYTES_PER_TOKEN), f"estimate_{basis}"


def _norm_key(key: str) -> str:
    return key.lower().replace("_", "").replace("-", "")


def _id_like(key: str) -> bool:
    words = _WORD_RE.findall(_CAMEL_RE.sub(r"\1_\2", key).lower())
    return bool(words) and words[-1] in _ID_WORDS


def _flat_params(c: Call) -> dict[str, str]:
    """Parametres comparables : valeurs en clair, ou empreinte pour les cles hors liste autorisee (`_fp`)."""
    out: dict[str, str] = {}
    for k, v in c.params.items():
        if k == "_fp" and isinstance(v, dict):
            out.update({str(kk): f"fp:{vv}" for kk, vv in v.items()})
        elif not k.startswith("_") and k not in _VOLATILE_PARAMS and not N.is_timing_param(k, v):
            out[k] = N.canonical_json(v)
    return out


def param_parts(c: Call) -> tuple[str, str, str]:
    """(base, position, identifiants) : la base ne garde ni la position de page, ni la taille de page, ni les
    identifiants. Deux pages d'une meme cible ont meme base et memes identifiants ; deux identifiants d'un meme outil,
    meme base et meme position."""
    flat = _flat_params(c)
    pos = {k: v for k, v in flat.items() if _norm_key(k) in _POSITION_KEYS}
    ids = {k: v for k, v in flat.items() if k not in pos and _id_like(k)}
    base = {k: v for k, v in flat.items() if k not in pos and k not in ids and _norm_key(k) not in _SIZE_KEYS}
    return N.canonical_json(base), N.canonical_json(pos), N.canonical_json(ids)


# ---------------------------------------------------------------------------------------------- reponses du modele
def agent_responses(view: SessionView, gap_ms: int) -> dict[str, list[list[Call]]]:
    """Agent -> ses reponses du modele qui ont emis des appels, dans l'ordre, chacune avec ses appels. Requete
    emettrice connue (transcript, rollout) : exacte ; sinon ecart entre deux appels sous le seuil (heuristique)."""
    out: dict[str, list[list[Call]]] = defaultdict(list)
    open_by_emitter: dict[tuple[str, str], list[Call]] = {}
    last: dict[str, Call] = {}
    for c in view.calls:
        agent = c.agent_key
        e = B.emitter(c)
        if e:
            group = open_by_emitter.get((agent, e))
            if group is None:
                group = open_by_emitter[(agent, e)] = []
                out[agent].append(group)
            group.append(c)
        else:
            prev = last.get(agent)
            if prev is not None and B.emitter(prev) is None and out[agent] and B.same_response(prev, c, gap_ms)[0]:
                out[agent][-1].append(c)
            else:
                out[agent].append([c])
        last[agent] = c
    return out


# ---------------------------------------------------------------------------------------------- series
def series(view: SessionView, st: dict[str, Any]) -> list[dict[str, Any]]:
    """Series d'un meme outil MCP dans des reponses SUCCESSIVES d'un agent, un appel par reponse : `pagination` (meme
    cible, seule la position de page change) ou `ids` (meme forme, seul un identifiant change). Chaque valeur est
    nouvelle dans la serie (une valeur revue est une reprise : detecteur G). Appels en echec exclus. Calcule une fois
    par vue et par reglages (le detecteur et le rapport MCP le partagent)."""
    cache_key = f"mcp.series|{st['same_response_gap_ms']}|{st['min_pages']}|{st['min_series']}"
    cached = view.cache.get(cache_key)
    if cached is not None:
        return cached
    found: list[dict[str, Any]] = []
    for agent, responses in agent_responses(view, st["same_response_gap_ms"]).items():
        if agent in view.timing_unreliable_agents:
            continue
        active: dict[tuple[str, ...], dict[str, Any]] = {}
        for resp in responses:
            per_tool: dict[str, list[Call]] = defaultdict(list)
            for c in resp:
                if is_mcp(c) and not failed(c):
                    per_tool[str(c.tool_name)].append(c)
            touched: set[tuple[str, ...]] = set()
            for tool, calls in per_tool.items():
                if len(calls) != 1:
                    continue        # * plusieurs appels du meme outil dans une reponse : deja groupes par le modele
                c = calls[0]
                base, pos, ids = param_parts(c)
                for kind, key, value in (("pagination", (tool, "p", str(c.target_key), base, ids), pos),
                                         ("ids", (tool, "i", base, pos), ids)):
                    run = active.get(key)
                    if run is not None and value not in run["values"]:
                        run["calls"].append(c)
                        run["values"].add(value)
                    else:
                        if run is not None:
                            _close(run, found, st)
                        active[key] = {"kind": kind, "agent": agent, "calls": [c], "values": {value}}
                    touched.add(key)
            for key in [k for k in active if k not in touched]:
                _close(active.pop(key), found, st)     # * serie interrompue : la reponse a fait autre chose
        for run in active.values():
            _close(run, found, st)
    view.cache[cache_key] = result = _dedupe_series(found)
    return result


def _close(run: dict[str, Any], found: list[dict[str, Any]], st: dict[str, Any]) -> None:
    need = st["min_pages"] if run["kind"] == "pagination" else st["min_series"]
    if len(run["calls"]) >= need:
        found.append({"kind": run["kind"], "agent": run["agent"], "calls": run["calls"]})


def _dedupe_series(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Un appel appartient a une seule serie : la pagination l'emporte (meme cible) sur la serie d'identifiants."""
    found.sort(key=lambda s: (s["kind"] != "pagination", -len(s["calls"])))
    used: set[str] = set()
    out = []
    for s in found:
        keys = {c.key for c in s["calls"]}
        if keys & used:
            continue
        used |= keys
        out.append(s)
    return sorted(out, key=lambda s: s["calls"][0].order_ns)


# ---------------------------------------------------------------------------------------------- appels enchaines
def serial_groups(view: SessionView, st: dict[str, Any]) -> list[dict[str, Any]]:
    """Appels MCP d'une meme reponse du modele (requete emettrice CONNUE) qui ont tourne l'un apres l'autre : aucun
    recouvrement (tolerance `overlap_tolerance_ms`) et somme des durees >= `serial_ratio` x etendue."""
    groups: dict[tuple[str, str], list[Call]] = defaultdict(list)
    for c in view.calls:
        e = B.emitter(c)
        if (e and is_mcp(c) and c.start_ns is not None and c.end_ns is not None and c.end_ns >= c.start_ns
                and not c.ambiguous and c.agent_key not in view.timing_unreliable_agents):
            groups[(c.agent_key, e)].append(c)
    tol = st["overlap_tolerance_ms"] * 1_000_000
    out = []
    for (agent, emitter_id), calls in groups.items():
        if len(calls) < st["min_serial_calls"]:
            continue
        calls.sort(key=lambda c: (c.start_ns, c.seq))
        if any(cur.start_ns < prev.end_ns - tol for prev, cur in zip(calls, calls[1:])):
            continue
        durations = [round((c.end_ns - c.start_ns) / 1e6) for c in calls]       # * a la milliseconde
        span = round((max(c.end_ns for c in calls) - calls[0].start_ns) / 1e6)
        total = sum(durations)
        if total < st["min_serial_ms"] or span <= 0 or total < st["serial_ratio"] * span:
            continue
        out.append({"agent": agent, "emitter": emitter_id, "calls": calls, "sum_ms": total, "span_ms": span,
                    "max_ms": max(durations), "in_script": sum(1 for c in calls if in_script(c))})
    return sorted(out, key=lambda g: g["calls"][0].order_ns)


# ---------------------------------------------------------------------------------------------- sorties trop grosses
def oversized(view: SessionView, added: dict[str, float], st: dict[str, Any]) -> list[dict[str, Any]]:
    """Par outil MCP : appels dont la sortie visible par le modele depasse `warn_tokens`."""
    per_tool: dict[tuple[str, str], list[tuple[Call, int, str]]] = defaultdict(list)
    for c in view.calls:
        if not is_mcp(c):
            continue
        tokens, basis = visible_tokens(c, added)
        if tokens is not None and tokens > st["warn_tokens"]:
            per_tool[(str(c.mcp_server), str(c.mcp_tool))].append((c, tokens, basis))
    return [{"server": s, "tool": t, "items": items} for (s, t), items in sorted(per_tool.items())]


# ---------------------------------------------------------------------------------------------- signalements
def detect(view: SessionView, cfg: dict[str, Any]) -> list[B.Finding]:
    st = settings(cfg)
    from agentwatch.reports.context import attribute_added     # * mesure partagee, calculee une fois par vue
    findings = [_pagination_finding(s) for s in series(view, st) if s["kind"] == "pagination"]
    findings += [_serial_finding(gs, st) for gs in serial_by_tools(serial_groups(view, st))]
    findings += [_oversized_finding(o, st) for o in oversized(view, attribute_added(view)["added"], st)]
    return findings


def serial_by_tools(groups: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Groupes enchaines reunis par ensemble d'outils : une habitude (meme script, meme suite d'outils) donne un seul
    signalement, quel que soit le nombre de reponses qui l'ont repetee."""
    by: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for g in groups:
        by[tuple(sorted({_label(c) for c in g["calls"]}))].append(g)
    return sorted(by.values(), key=lambda gs: gs[0]["calls"][0].order_ns)


def _label(c: Call) -> str:
    return f"{c.mcp_server}/{c.mcp_tool}"


def _pagination_finding(s: dict[str, Any]) -> B.Finding:
    calls: list[Call] = s["calls"]
    first = calls[0]
    n = len(calls)
    exact = all(B.emitter(c) for c in calls)
    return B.Finding(
        rule_id=RULE_ID, rule_version=RULE_VERSION, kind="pagination_loop",
        title=f"{n} pages de {_label(first)} demandees une par une ({n} reponses du modele)",
        confidence=B.CONFIDENCE_HIGH if exact else B.CONFIDENCE_MEDIUM,
        confidence_rationale=("reponses distinctes : " + ("requetes emettrices connues (transcript ou rollout)" if exact else
                              "ecarts entre appels (heuristique)") + " ; seuls les parametres de position changent. "
                              + B.LIMIT_HEURISTIC),
        calls=[c.key for c in calls], call_refs=B.refs(calls),
        evidence={"server": first.mcp_server, "tool": first.mcp_tool, "target": first.label, "pages": n,
                  "round_trips": n, "in_script": sum(1 for c in calls if in_script(c)),
                  "separation_basis": "requete emettrice" if exact else "ecart entre appels",
                  "durations_ms": [c.duration_ms for c in calls]},
        explanation=(f"{_label(first)} a ete rappele {n} fois sur la meme cible dans {n} reponses successives du modele ; "
                     "seul le parametre de position (page, curseur, decalage) change d'un appel a l'autre."),
        counter_indications=["Si chaque page devait etre lue avant de decider de la suivante, l'enchainement etait voulu.",
                             "Une page plus grande fait entrer plus de contenu dans le contexte d'un coup."],
        missing_data=["contenu des pages non conserve : la necessite de toutes les pages n'est pas observable"],
        observed_cost=B.observed_cost(calls),
        proposal={"type": "mcp_pagination",
                  "text": ("Cote serveur MCP : une taille de page par defaut plus grande, un parametre pour tout rendre en une "
                           "fois (avec plafond), ou un resume ; cote agent : une boucle de pages dans un seul script.")},
        validation_protocol=["Verifier que la cible et les filtres restent les memes d'une page a l'autre.",
                             "Apres modification, compter les reponses du modele pour lire la meme cible.",
                             "Marquer le signalement : agentwatch feedback --finding <id> --mark relevant|false-positive."],
    )


def _serial_finding(groups: list[dict[str, Any]], st: dict[str, Any]) -> B.Finding:
    calls: list[Call] = [c for g in groups for c in g["calls"]]
    n, k = len(calls), len(groups)
    tools = sorted({_label(c) for c in calls})
    total, span = sum(g["sum_ms"] for g in groups), sum(g["span_ms"] for g in groups)
    gain = sum(max(0, g["span_ms"] - g["max_ms"]) for g in groups)
    scripted = sum(g["in_script"] for g in groups)
    where = (f"dont {scripted} lance(s) par un script en mode code" if scripted else "appels directs du modele")
    # * Un seul outil repete : des appels homogenes, plus souvent independants (lot d'envois, de lectures) qu'une
    #   suite d'outils differents, qui ressemble a une chaine ou chaque appel attend le precedent.
    single = len(tools) == 1
    head = f"{tools[0]} : " if single else ""
    return B.Finding(
        rule_id=RULE_ID, rule_version=RULE_VERSION, kind="serial_in_response",
        title=(f"{head}{n} appels MCP lances par {k} reponse(s) du modele executes l'un apres l'autre "
               f"({span / 1000:.1f} s)"),
        confidence=B.CONFIDENCE_MEDIUM if single else B.CONFIDENCE_LOW,
        confidence_rationale=("meme requete emettrice (transcript ou rollout), aucun recouvrement, somme des durees "
                              f"{total} ms pour une etendue de {span} ms ; "
                              + ("un seul outil repete" if single else f"{len(tools)} outils differents (chaine possible)")
                              + " ; la cause n'est pas observable. " + B.LIMIT_HEURISTIC),
        calls=[c.key for c in calls], call_refs=B.refs(calls),
        evidence={"tools": tools, "responses": k, "sum_ms": total, "span_ms": span,
                  "max_ms": max(g["max_ms"] for g in groups), "in_script": scripted, "parallel_gain_ms_high": gain,
                  "cause": "unknown", "min_serial_calls": st["min_serial_calls"], "serial_ratio": st["serial_ratio"],
                  "groups": [{"emitter": g["emitter"], "agent": g["agent"], "calls": len(g["calls"]), "sum_ms": g["sum_ms"],
                              "span_ms": g["span_ms"], "max_ms": g["max_ms"], "in_script": g["in_script"]}
                             for g in groups[:SERIAL_LISTED]],
                  "groups_listed": min(k, SERIAL_LISTED)},
        explanation=(f"{k} reponse(s) du modele ont chacune lance plusieurs appels MCP ({', '.join(tools[:4])} ; {where}) "
                     f"qui ont tourne en serie : {total} ms cumules sur {span} ms d'etendue. Lances ensemble, chaque groupe "
                     f"durerait au mieux son appel le plus long : jusqu'a {gain} ms de moins. Cause inconnue : dependance "
                     "entre appels, client ou serveur qui les enchaine, ou script qui attend chaque resultat."),
        counter_indications=["Un appel peut utiliser le resultat du precedent : l'ordre est alors necessaire.",
                             "Le serveur peut refuser le parallelisme (verrou, quota, connexion unique)."],
        missing_data=["arguments et resultats non conserves : une dependance entre ces appels n'est pas observable",
                      "politique de parallelisme du client et du serveur non observee"],
        observed_cost=B.observed_cost(calls),
        proposal={"type": "mcp_parallel",
                  "text": ("Si les appels sont independants : les lancer ensemble (Promise.all dans un script, appels "
                           "paralleles du client) ; cote serveur, accepter les appels concurrents ou un parametre de lot.")},
        validation_protocol=["Verifier qu'aucun appel n'utilise le resultat d'un autre.",
                             "Mesurer l'etendue des memes appels lances ensemble.",
                             "Marquer le signalement : agentwatch feedback --finding <id> --mark relevant|false-positive."],
    )


_TOKEN_BASIS_FR = {"measured": "mesure (croissance du contexte)", "estimate_visible": "estimation (texte rendu / 4)",
                   "estimate_serialized": "estimation (reponse serialisee / 4, majorant)"}


def _oversized_finding(o: dict[str, Any], st: dict[str, Any]) -> B.Finding:
    items: list[tuple[Call, int, str]] = sorted(o["items"], key=lambda x: -x[1])
    calls = [c for c, _t, _b in items]
    peak = items[0][1]
    level = "high" if peak > st["high_tokens"] else "warn"
    serialized_only = all(b == "estimate_serialized" for _c, _t, b in items)
    if serialized_only:
        confidence = B.CONFIDENCE_LOW
    else:
        confidence = B.CONFIDENCE_HIGH if level == "high" else B.CONFIDENCE_MEDIUM
    bases = sorted({_TOKEN_BASIS_FR.get(b, b) for _c, _t, b in items})
    label = f"{o['server']}/{o['tool']}"
    return B.Finding(
        rule_id=RULE_ID, rule_version=RULE_VERSION, kind="oversized_output",
        title=f"{label} : {len(items)} sortie(s) de plus de {st['warn_tokens']} tokens (jusqu'a {peak})",
        confidence=confidence,
        confidence_rationale=(f"tokens : {', '.join(bases)} ; seuil d'alerte {st['warn_tokens']}, seuil fort {st['high_tokens']}"
                              + (" ; taille serialisee seulement : le modele peut en recevoir moins" if serialized_only else "")
                              + ". " + B.LIMIT_HEURISTIC),
        calls=[c.key for c in calls], call_refs=B.refs(calls),
        evidence={"server": o["server"], "tool": o["tool"], "level": level, "warn_tokens": st["warn_tokens"],
                  "high_tokens": st["high_tokens"], "cap_tokens": st["warn_tokens"], "max_tokens": peak,
                  "outputs": [{"key": c.key, "seq": c.seq, "tokens": t, "basis": b} for c, t, b in items],
                  "token_bases": bases},
        explanation=(f"{len(items)} appel(s) a {label} ont fait entrer chacun plus de {st['warn_tokens']} tokens dans le "
                     f"contexte du modele (le plus gros : {peak}). Chaque requete suivante de la fenetre les relit."),
        counter_indications=["Si tout le contenu etait necessaire, le reduire deplace le cout vers d'autres appels.",
                             "Une estimation depuis des octets peut surestimer ce que le modele recoit."],
        missing_data=["contenu des sorties non conserve : la part utile n'est pas observable"],
        observed_cost=B.observed_cost(calls),
        proposal={"type": "mcp_output_size",
                  "text": ("Cote serveur MCP : pagination, selection des champs, une taille par defaut plus petite ou un "
                           "resume ; cote agent : filtrer dans un script avant de rendre le resultat au modele.")},
        validation_protocol=["Verifier quelle partie de la sortie a servi a la suite du travail.",
                             "Apres modification, comparer les tokens ajoutes au contexte par ces appels.",
                             "Marquer le signalement : agentwatch feedback --finding <id> --mark relevant|false-positive."],
    )
