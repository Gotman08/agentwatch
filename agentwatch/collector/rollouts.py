"""Lecture passive des rollouts Codex : ce que les hooks verraient, et davantage, sans rien executer dans Codex.

# * Pourquoi : les hooks Codex s'executent DANS le client (deux processus par appel d'outil, message d'etat
#   affiche) et n'agissent qu'apres une approbation qui, constate le 2026-09-19, n'a ete enregistree nulle
#   part. Le rollout que Codex ecrit de toute facon contient chaque action d'outil (code de sortie, duree,
#   horodatages), l'usage en tokens de chaque reponse, les tours, les compactions et les sous-agents. Le lire
#   apres coup, en lecture seule, n'a aucun effet sur Codex.
# ! Confidentialite : les actions passent par l'adaptateur Codex et le masquage du hook (memes champs, memes
#   empreintes HMAC). Jamais de sortie, de prompt, de raisonnement ni de message en clair : longueurs et
#   empreintes seulement (paragraphes des messages : empreintes courtes, pour reperer une consigne repetee).
#   Le rollout n'est jamais modifie ni copie.
# * Format observe (codex-cli 0.153.4 a 0.155.0-alpha.9.2, rollouts du 2026-09-14 au 2026-09-19) : une ligne
#   JSON {timestamp, ordinal, type, payload}. Le modele appelle `exec` (code) ou une fonction ; les actions
#   imbriquees d'un `exec` (commande, appel MCP, patch, image, recherche) sont des lignes
#   event_msg/item_completed avec un identifiant `exec-<uuid>`, le meme que `tool_use_id` dans les hooks.
#   Une reponse du modele = un appel au plus ; `token_usage_record` suit les elements de la reponse.
# * Lecture incrementale : etat par rollout (octets lus, contexte en cours) dans <home>/import/ ; seules
#   les lignes completes nouvelles sont lues. Identifiants d'evenement derives du contenu : un reimport est
#   reconnu comme doublon a l'analyse.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from typing import Any

from agentwatch import CLIENT_CODEX
from agentwatch.collector import privacy as P
from agentwatch.collector import rollout_io as RIO
from agentwatch.collector.rollout_io import ZstdUnavailable, iso_to_ns, open_rollout, state_key, zstd_support  # noqa: F401
from agentwatch.collector.store import EventStore, atomic_write_json, longpath, session_key
from agentwatch.core import normalize as N
from agentwatch.core import schema as S

SOURCE = "codex:rollout"
STATE_DIRNAME = "import"
STATE_FILENAME = "codex-rollouts.json"
# * Version du lecteur, gardee dans l'etat de chaque fichier lu depuis son debut (`reader`). Un fichier lu par une
#   version anterieure (etat sans `reader`) garde ses anciens evenements : le dedoublonnage garde le PREMIER evenement
#   d'un identifiant, une relecture sur place ne corrige rien. `agentwatch reimport` met ses segments de cote et le
#   relit (collector/reimport.py). A augmenter quand une correction change les evenements de lignes deja lues.
#   2 : pages d'un long fil, echecs d'exec, ancien format (`shell`, `apply_patch`), origine du fil, messages JSON,
#   liens des sous-agents.
READER_VERSION = 2
TOOL_ITEMS = ("CommandExecution", "McpToolCall", "FileChange", "ImageView", "Extension", "WebSearch", "FunctionCallOutput")
MESSAGE_ARGS = ("message", "task", "prompt", "instructions")
_PARAGRAPH_MIN_CHARS = 40
_MAX_PARAGRAPHS = 200


# --------------------------------------------------------------------------- utilitaires
def _ms_to_ns(v: Any) -> int | None:
    return int(v) * 1_000_000 if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def clean_path(p: Any) -> str | None:
    """Chemin tel que Codex l'ecrit -> chemin simple : prefixe \\\\?\\ retire, URL file:/// convertie."""
    if not isinstance(p, str) or not p:
        return None
    if p.startswith("\\\\?\\"):
        p = p[4:]
    if p.lower().startswith("file://"):
        from urllib.parse import unquote
        p = unquote(p[7:])
        if re.match(r"^/[A-Za-z]:", p):
            p = p[1:]
    return p


# * Ligne au format inattendu (champ d'un autre type, nombre infini) : comptee et sautee, jamais fatale ; sinon le
#   fichier entier echouait, etait relu et echouait de nouveau a chaque passage.
_LINE_ERRORS = (TypeError, ValueError, KeyError, AttributeError, IndexError, OverflowError, RecursionError)
CHUNK_BYTES = 16 * 1024 * 1024    # * import sans borne : lu et ecrit par tranches (memoire bornee)


def _as_int(v: Any, default: int = 0) -> int:
    """Entier d'un champ numerique du journal ; `default` pour tout autre type (texte non numerique, booleen, NaN,
    infini, objet) : jamais d'exception."""
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if math.isfinite(v) else default
    if isinstance(v, str):
        try:
            return int(v.strip())
        except ValueError:
            return default
    return default


def _duration_ms(d: Any) -> int | None:
    if isinstance(d, dict) and isinstance(d.get("secs"), (int, float)) and not isinstance(d.get("secs"), bool):
        return _as_int(d["secs"]) * 1000 + _as_int(d.get("nanos")) // 1_000_000
    return None


# * Nom d'un rollout : `rollout-<date>-<fil>.jsonl[.zst]`, ou `rollout-<date>-<fil>_<page>.jsonl[.zst]` pour une PAGE.
#   Constate le 2026-12-11 (3 fichiers sur 251) : Codex continue un long fil dans un nouveau fichier dont le session_meta
#   porte `history_mode: paginated` et `history_base` (fil ou page de base, `end_ordinal_exclusive`) ; son `id` et son
#   `session_id` sont ceux du FIL, et ses ordinaux reprennent a `end_ordinal_exclusive` (rien n'est recopie). Le second
#   identifiant ne nomme que le fichier : pris pour le fil, il faisait de chaque page une session fantome.
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_IDS_RE = re.compile(rf"({_UUID})(?:_({_UUID}))?\.jsonl(?:\.zst)?$")


def rollout_ids(path: str) -> tuple[str | None, str | None]:
    """(fil, page) lus dans le nom d'un rollout : le premier identifiant apres la date, puis celui de la page (None pour
    le premier fichier d'un fil)."""
    m = _IDS_RE.search(path)
    return (m.group(1), m.group(2)) if m else (None, None)


def _thread_id_from_path(path: str) -> str | None:
    return rollout_ids(path)[0]


def _file_identity(path: str) -> str | None:
    """Identite d'un fichier de rollout (fil, et page s'il y en a une) : stable quand le fichier change de dossier."""
    tid, page = rollout_ids(path)
    return f"{tid}_{page}" if tid and page else tid


# * Signature de similarite d'un paragraphe (detecteur F, consignes reformulees) : MinHash sur l'ensemble de ses
#   mots de 3 lettres ou plus, sans accents, tronques a 6 lettres (racine grossiere : touche, toucher, touchez), hors
#   mots vides. Chaque mot passe par un hachage CLE (blake2b, cle derivee de la cle HMAC locale) : la signature ne
#   revele rien du texte sans la cle ; avec la cle, on ne peut que verifier une hypothese, comme pour les empreintes.
#   32 valeurs de 16 bits : estimation de la similarite de Jaccard a +/- 0,09 pres.
SIG_K = 32
_SIG_P = (1 << 61) - 1
_WORD_RE = re.compile(r"[a-z0-9_]{3,}")
_STOP = frozenset("""les des une pour dans avec que qui pas par sur est sont aux ces cet cette mais tout tous
toutes plus moins son ses leur leurs nous vous ils elles elle lui eux the and for with that this are you not but
from have has was were will can your our its all any into then than there their them they what when which who
etre avoir fait faire comme aussi donc alors ainsi tres bien""".split())


def signature_params(key: bytes) -> tuple[bytes, list[tuple[int, int]]]:
    """(cle de hachage des mots, 32 permutations (a, b)) derivees de la cle locale."""
    import hashlib
    wkey = hashlib.blake2b(key, digest_size=32, person=b"aw-minhash-words").digest()
    params = []
    for i in range(SIG_K):
        h = hashlib.blake2b(key + i.to_bytes(2, "big"), digest_size=16, person=b"aw-minhash-perm").digest()
        params.append((int.from_bytes(h[:8], "big") % (_SIG_P - 1) + 1, int.from_bytes(h[8:], "big") % _SIG_P))
    return wkey, params


# * Les 32 valeurs permutees d'un mot ne dependent que de (cle, mot) : gardees par cle, bornees a `_SIG_CACHE_WORDS`
#   mots (les premiers rencontres ; au-dela, calculees sans etre gardees). array('Q') : 32 x 8 octets par mot, environ
#   8 Mo pour 20 000 mots (30 Mo en tuples d'entiers). Mesure sur 334 paragraphes reels : 2,30 -> 1,33 s, memes signatures.
_SIG_CACHE_WORDS = 20_000
_SIG_CACHE_KEYS = 4
_SIG_CACHE: dict[bytes, tuple[list[tuple[int, int]], dict[str, Any]]] = {}


def _word_rows(wkey: bytes, params: list[tuple[int, int]]) -> dict[str, Any]:
    """Cache des valeurs permutees des mots pour une cle (vide de nouveau si les permutations different)."""
    entry = _SIG_CACHE.get(wkey)
    if entry is not None and (entry[0] is params or entry[0] == params):
        return entry[1]
    if len(_SIG_CACHE) >= _SIG_CACHE_KEYS:
        _SIG_CACHE.clear()
    rows: dict[str, Any] = {}
    _SIG_CACHE[wkey] = (params, rows)
    return rows


def paragraph_signature(norm: str, sig: tuple[bytes, list[tuple[int, int]]]) -> str | None:
    """Signature MinHash (128 caracteres hexadecimaux) d'un paragraphe normalise ; None s'il a moins de 4 mots utiles."""
    import hashlib
    from array import array
    if norm.isascii():
        plain = norm                # * NFKD laisse l'ASCII inchange et n'y trouve aucun accent a retirer
    else:
        import unicodedata
        plain = "".join(ch for ch in unicodedata.normalize("NFKD", norm) if not unicodedata.combining(ch))
    words = {w[:6] for w in _WORD_RE.findall(plain) if w not in _STOP}
    if len(words) < 4:
        return None
    wkey, params = sig
    cache = _word_rows(wkey, params)
    rows = []
    for w in words:
        row = cache.get(w)
        if row is None:
            h = int.from_bytes(hashlib.blake2b(w.encode("utf-8"), key=wkey, digest_size=8).digest(), "big")
            row = array("Q", [(a * h + b) % _SIG_P for a, b in params])
            if len(cache) < _SIG_CACHE_WORDS:
                cache[w] = row
        rows.append(row)
    # * Minimum par permutation (colonne) sur les mots, puis ses 16 bits de poids faible : comme avant le cache.
    return "".join(f"{min(col) & 0xFFFF:04x}" for col in zip(*rows))


def is_json_object(text: str) -> bool:
    """Message fait d'un seul objet JSON : un etat structure envoye par un programme (pilote d'agents, `codex exec`),
    pas une consigne ecrite. Seul le resultat est garde (un drapeau), jamais le texte."""
    t = text.strip() if isinstance(text, str) else ""
    if not (t.startswith("{") and t.endswith("}")):
        return False
    try:
        return isinstance(json.loads(t), dict)
    except ValueError:
        return False


def signature_similarity(s1: str, s2: str) -> float:
    """Part des valeurs egales entre deux signatures : estimation de la similarite de Jaccard des mots."""
    n = len(s1) // 4
    if not n or len(s2) != len(s1):
        return 0.0
    return sum(1 for i in range(n) if s1[4 * i:4 * i + 4] == s2[4 * i:4 * i + 4]) / n


def paragraph_fingerprints(text: str, fp: Any, sig: tuple[bytes, list[tuple[int, int]]] | None = None,
                           sigs_out: list[str | None] | None = None) -> tuple[list[str], int, list[int]]:
    """Empreintes courtes des paragraphes (>= 40 caracteres, espaces normalises, casse ignoree), bornees,
    avec la longueur de chacun (un nombre, jamais le texte)."""
    out: list[str] = []
    sizes: list[int] = []
    for para in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        norm = " ".join(para.split()).lower()
        if norm.startswith("#") and "\n" not in para.strip():
            continue    # * un titre seul (ex. en-tete ajoute par l'application autour de fichiers colles) n'est pas une consigne
        if len(norm) >= _PARAGRAPH_MIN_CHARS:
            out.append(fp(norm)[:16])
            sizes.append(len(norm))
            if sig is not None and sigs_out is not None:
                sigs_out.append(paragraph_signature(norm, sig))
            if len(out) >= _MAX_PARAGRAPHS:
                break
    return out, len(text), sizes


# * Raison qu'un agent annonce dans ses commentaires ("Romeo n'est pas encore actif, je retente dans 30 s") :
#   des categories fixes, reconnues par motifs ; le texte n'est jamais conserve.
_DECLARED = (
    ("retry", re.compile(r"(?i)r[ée]essa|retent|relanc|nouvelle tentative|\bre-?try|try again|once more|encore une fois|"
                         r"[àa] nouveau|de nouveau|\bagain\b")),
    ("wait", re.compile(r"(?i)\battend(?:re|s|ons|ez|ant)\b|j'attends|patient|\bwait|\bpoll|\bsond|surveill|monitor|"
                        r"toutes les \d|every \d+|"
                        r"dans \d+ ?(?:s|sec|min)|in \d+ ?(?:s|sec|min)|en attendant|meanwhile|\bsleep")),
    ("unavailable", re.compile(r"(?i)pas (?:encore )?(?:actif|active|disponible|pr[êe]t|joignable|lanc[ée]|d[ée]marr[ée]|up\b)|"
                               r"indisponible|injoignable|not (?:yet )?(?:available|ready|running|up|reachable|responding)|"
                               r"unavailable|unreachable|offline|hors ligne|ne r[ée]pond pas|\bdown\b|connexion refus|"
                               r"connection refused")),
    ("in_progress", re.compile(r"(?i)(?:toujours|encore|est|sont|reste|restent) en cours|en cours d'ex[ée]cution|"
                               r"en cours de (?:compil|build|trait|charg|lanc|d[ée]marr|calcul|g[ée]n[ée]r|mesure|ex[ée]cution)|"
                               r"still (?:running|pending|queued|building|compiling|in progress)|"
                               r"pas (?:encore )?(?:fini|termin)|\bpending\b|\bqueued\b|en file")),
    ("verify", re.compile(r"(?i)v[ée]rifi|contr[ôo]l|confirm|\bcheck|valid|m'assurer|s'assurer|make sure|ensure|double-check")),
    ("after_change", re.compile(r"(?i)maintenant que|now that|apr[èe]s (?:avoir|la|le|ma|mon|ces|cette|ce) "
                                r"(?:modif|correct|chang|patch|[ée]dit|appliqu)|after (?:the|my|this) (?:change|fix|edit|patch)")),
    ("fix", re.compile(r"(?i)corrig|r[ée]par|\bfix|\bpatch")),
    ("explore", re.compile(r"(?i)regard|explor|cherch|inspect|examin|\blook|\bsearch|investig")),
)


def declared_intents(text: str) -> list[str]:
    """Categories de raison annoncees dans un message de l'agent (liste fixe, triee), jamais le texte."""
    probe = text[:4000]
    return sorted(label for label, rx in _DECLARED if rx.search(probe))


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = [c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)]
        return "\n\n".join(parts)
    return ""


_WS_RE = re.compile(r"\s+")


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


# * Messages entre agents. Constate le 2026-09-21 (session 01a0bf95, codex-cli 0.155) : le texte est chiffre par le
#   fournisseur du modele (jeton « gAAAA... ») et le MEME jeton est ecrit a l'envoi (argument `message` de l'appel
#   de collaboration) et a la reception (`encrypted_content` de la ligne `agent_message`) : 1 139 receptions sur
#   1 139 retrouvent leur envoi par egalite du jeton. L'ordre, lui, se trompe (107 fois sur 1 139 par file
#   emetteur -> destinataire, 17 fois en separant les nouvelles taches) : seul le contenu rapproche sans deviner.
_ENCRYPTED_RE = re.compile(r"^gAAAA[A-Za-z0-9_\-]{40,}={0,2}$")
_KIND_RE = re.compile(r"^Message Type:[ \t]*([A-Z_]{3,24})[ \t]*$", re.M)
_PAYLOAD_MARK = "Payload:\n"


def payload_facts(text: str, fp: Any) -> dict[str, Any]:
    """Empreinte et taille du contenu transmis : identiques chez l'emetteur et le destinataire."""
    norm = _norm_ws(text)
    if not norm:
        return {}
    out: dict[str, Any] = {"payload_fp": fp(norm)[:16], "payload_chars": len(norm)}
    if _ENCRYPTED_RE.match(norm):
        out["encrypted"] = True
    return out


def received_payload(content: Any, fp: Any) -> dict[str, Any]:
    """Ligne `agent_message` : nature du message (MESSAGE, NEW_TASK, FINAL_ANSWER) et contenu transmis, chiffre
    (`encrypted_content`) ou en clair apres « Payload: »."""
    out: dict[str, Any] = {}
    parts = content if isinstance(content, list) else []
    head = "\n".join(c["text"] for c in parts if isinstance(c, dict) and isinstance(c.get("text"), str))
    m = _KIND_RE.search(head)
    if m:
        out["message_kind"] = m.group(1)
    enc = [c["encrypted_content"] for c in parts if isinstance(c, dict) and isinstance(c.get("encrypted_content"), str)]
    if len(enc) == 1:
        out.update(payload_facts(enc[0], fp))
        out["encrypted"] = True
    elif not enc and _PAYLOAD_MARK in head:
        out.update(payload_facts(head.split(_PAYLOAD_MARK, 1)[1], fp))
    return out


_INJECTED_PREFIXES = ("<", "# agents.md instructions", "# agents.md")


def split_injected(content: Any) -> tuple[list[str], list[str]]:
    """(blocs ecrits par l'utilisateur, blocs injectes par le client) d'un message "user" Codex.

    # * Observe (rollouts du 2026-09-15 au 2026-09-19) : le premier message d'un fil et celui d'une reprise
    #   portent, en blocs separes, les instructions AGENTS.md ("# AGENTS.md instructions for ...") et le contexte
    #   d'environnement (<environment_context>...). Ils se repetent par construction : ce ne sont pas des rappels.
    """
    human: list[str] = []
    injected: list[str] = []
    blocks = [content] if isinstance(content, str) else [c.get("text") for c in content or [] if isinstance(c, dict)]
    for b in blocks:
        if not isinstance(b, str) or not b.strip():
            continue
        head = b.lstrip()[:40].lower()
        (injected if head.startswith(_INJECTED_PREFIXES) or "<instructions>" in b[:400].lower() else human).append(b)
    return human, injected


def split_exact(total: int, weights: list[int]) -> list[int]:
    """Parts entieres proportionnelles aux poids dont la somme vaut exactement `total` (plus forts restes)."""
    if not weights:
        return []
    w = [max(0, int(x)) for x in weights]
    tw = sum(w)
    if tw == 0:
        w, tw = [1] * len(w), len(w)
    raw = [total * x / tw for x in w]
    parts = [int(r) for r in raw]
    for i in sorted(range(len(raw)), key=lambda i: raw[i] - parts[i], reverse=True)[: total - sum(parts)]:
        parts[i] += 1
    return parts


def _usage_numbers(u: Any) -> dict[str, int]:
    keys = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")
    return {k: _as_int(u.get(k)) for k in keys} if isinstance(u, dict) else {k: 0 for k in keys}


# * Ce que le modele RECOIT n'est pas ce que l'outil a produit. Constate le 2026-09-21 (session 01a0bf95) : Codex
#   coupe la sortie d'une commande (`formatted_output` commence par cet avertissement, avec le compte de tokens
#   d'origine), puis coupe au milieu la sortie entiere d'un exec au-dela de 12 000 tokens ("…N tokens truncated…") ;
#   une image rendue par un outil MCP pese 1 Mo dans le rollout et 1 088 a 2 265 tokens dans le contexte (4 mesures).
_CMD_TRUNC_RE = re.compile(r"\AWarning: truncated output \(original token count: (\d+)\)")
_EXEC_TRUNC_RE = re.compile(r"…(\d+) tokens truncated…")
IMAGE_WEIGHT_CHARS = 6000      # * poids nominal d'une image dans le partage des tokens d'une reponse (pas une mesure)


def command_delivery(item: dict[str, Any]) -> tuple[int | None, int | None]:
    """(caracteres rendus au script par exec_command, tokens d'origine si Codex a coupe la sortie) d'une commande."""
    fo = item.get("formatted_output")
    if not isinstance(fo, str):
        return None, None
    m = _CMD_TRUNC_RE.match(fo)
    return len(fo), int(m.group(1)) if m else None


def mcp_delivery(content: Any) -> tuple[int, int]:
    """(caracteres de texte, images) d'un resultat MCP. Une image encodee, directe ou dans le JSON d'un bloc de
    texte (connecteurs qui enveloppent leur resultat), n'entre pas dans le contexte comme du texte."""
    chars = images = 0
    stack = list(content) if isinstance(content, list) else []
    while stack:
        part = stack.pop()
        if not isinstance(part, dict):
            continue
        if part.get("type") == "image":
            images += 1
            continue
        text = part.get("text")
        if not isinstance(text, str):
            continue
        if text.startswith("{") and ('"type":"image"' in text or '"type": "image"' in text):
            try:
                inner = json.loads(text)
            except ValueError:
                inner = None
            if isinstance(inner, dict) and isinstance(inner.get("content"), list):
                stack.extend(inner["content"])
                continue
        chars += len(text)
    return chars, images


# --------------------------------------------------------------------------- decouverte
def sessions_dir(cfg: dict[str, Any]) -> str:
    from agentwatch.collector.health import codex_sessions_dir
    return str(codex_sessions_dir(cfg))


MAX_SOURCE_LINE_BYTES = 4 * 1024 * 1024      # * garde-fou : une ligne de rollout plus longue n'est pas relue
_OUTPUT_KEYS = ("aggregated_output", "stdout", "output", "text")


def find_rollout(cfg: dict[str, Any], file_name: str) -> str | None:
    """Chemin d'un rollout a partir du nom de fichier enregistre dans la source d'un evenement.

    Le nom porte sa date (`rollout-2026-09-20T18-11-09-<id>.jsonl`), qui donne le dossier `AAAA/MM/JJ`.
    Repli sur une recherche si le rangement differe. Rien n'est ecrit : lecture seule.
    # * `.jsonl` ou `.jsonl.zst`, quel que soit le nom enregistre : une source ecrite avant la compression par Codex
    #   designe le fichier compresse, et son offset (octets du contenu decompresse) la meme ligne.
    """
    base = sessions_dir(cfg)
    if not file_name or os.path.basename(file_name) != file_name:
        return None
    m = re.match(r"rollout-(\d{4})-(\d{2})-(\d{2})T", file_name)
    if m:
        p = RIO.existing(os.path.join(base, m.group(1), m.group(2), m.group(3), file_name))
        if p:
            return p
    names = RIO.variants(file_name)
    try:
        for root, _dirs, files in os.walk(base):
            for n in names:
                if n in files:
                    return os.path.join(root, n)
    except OSError:
        return None
    return None


def read_source_line(path: str, offset: int, max_bytes: int = MAX_SOURCE_LINE_BYTES) -> bytes | None:
    """Ligne brute d'un rollout qui commence a `offset` (octets du contenu decompresse), `.jsonl` ou `.jsonl.zst`.
    None si le fichier est absent ou illisible, l'offset hors du contenu, ou la ligne plus longue que `max_bytes`."""
    real = RIO.existing(path)
    if real is None or offset < 0:
        return None
    try:
        raw = RIO.read_line_at(real, offset, max_bytes)
    except OSError:
        return None
    return raw if raw and len(raw) < max_bytes else None


def read_source_output(path: str, offset: int, key: bytes, cfg: dict[str, Any],
                       max_chars: int = 2000) -> tuple[str | None, bool]:
    """Debut de la sortie d'un appel, relu dans la ligne du rollout qui l'a produit (secrets masques, texte borne).

    # * Le resume d'erreur conserve la FIN de la sortie (`max_error_chars`). Quand l'echec s'affiche au DEBUT d'une
    #   longue sortie (une commande qui echoue puis d'autres qui reussissent), la cause n'est pas dans ce resume.
    #   Cette relecture sert a la retrouver a l'analyse, sans rien reimporter ni reexecuter.
    Rend `(texte, complet)` : `complet` dit si le texte rendu est la sortie ENTIERE, et non un extrait. Sans cette
    information, l'absence d'erreur dans le texte ne prouve rien.

    # ! Lecture seule, bornee, tolerante : fichier absent, deplace, tronque ou ligne trop longue -> (None, False).
    """
    return _source_output(read_source_line(path, offset), key, max_chars)


def _source_output(raw: bytes | None, key: bytes, max_chars: int) -> tuple[str | None, bool]:
    """(debut de la sortie masque, complet) lu dans une ligne brute de rollout ; (None, False) si elle n'en a pas."""
    try:
        o = json.loads(raw) if raw else None
    except ValueError:
        return None, False
    if not isinstance(o, dict):
        return None, False
    p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
    item = p.get("item") if isinstance(p.get("item"), dict) else {}
    text: Any = None
    for src in (item, p):
        for k in _OUTPUT_KEYS:
            v = src.get(k)
            if isinstance(v, str) and v:
                text = v
                break
        if text is not None:
            break
    if text is None:
        return None, False
    return P.mask_secrets(text[:max_chars], key), len(text) <= max_chars


def source_key(cfg: dict[str, Any] | None) -> bytes | None:
    """Cle de masquage du dossier de donnees, sans jamais en creer une : None si elle n'existe pas deja."""
    if not cfg:
        return None
    home = os.path.dirname(str(cfg.get("_config_path") or ""))
    if not home or not os.path.isdir(os.path.join(home, "keys")):
        return None
    try:
        return P.ensure_key(home)
    except Exception:      # noqa: BLE001 - une relecture facultative ne doit jamais faire echouer un rapport
        return None


def read_call_source(cfg: dict[str, Any] | None, src: Any, key: bytes | None,
                     cache: dict[str, Any] | None = None, max_chars: int = 2000) -> tuple[str | None, bool]:
    """Debut de la sortie d'un appel a partir de la source enregistree sur son evenement (`evidence.source_end`).

    Rend `(texte, complet)`, ou `(None, False)` sans jamais lever : source absente ou incomplete, rollout introuvable,
    offset perime, ligne trop longue. `cache` evite de rechercher plusieurs fois le meme fichier et garde ouverts les
    flux des rollouts compresses (deux au plus) : des sources relues dans l'ordre ne decompressent chaque fichier
    qu'une fois (constate le 2026-12-07 : 190 ms par relecture isolee en moyenne, plusieurs secondes dans un rollout
    de 900 Mo). Les flux se ferment avec le cache.
    """
    if key is None or not isinstance(src, dict) or not src.get("file") or not isinstance(src.get("offset"), int):
        return None, False
    name = str(src["file"])
    store = cache if cache is not None else {}
    if name not in store:
        try:
            store[name] = find_rollout(cfg or {}, name)
        except Exception:  # noqa: BLE001
            store[name] = None
    path = store[name]
    if not path:
        return None, False
    try:
        if cache is None or not RIO.is_compressed(path):
            return read_source_output(path, int(src["offset"]), key, cfg or {}, max_chars)
        raw = _cursor(cache, path).line_at(int(src["offset"]), MAX_SOURCE_LINE_BYTES)
        return _source_output(raw if len(raw) < MAX_SOURCE_LINE_BYTES else None, key, max_chars)
    except Exception:      # noqa: BLE001
        return None, False


_CURSORS = "<curseurs de rollouts compresses>"     # * cle reservee du cache : jamais un nom de fichier


def _cursor(cache: dict[str, Any], path: str) -> RIO.LineCursor:
    cursors = cache.setdefault(_CURSORS, {})
    if path not in cursors:
        while len(cursors) >= 2:
            cursors.pop(next(iter(cursors))).close()
        cursors[path] = RIO.LineCursor(path)
    return cursors[path]


def last_line_ns(path: str) -> int | None:
    """Horodatage de la derniere ligne complete ecrite dans un rollout (`.jsonl` : fin du fichier seulement ;
    `.jsonl.zst` : flux entier, une fois tant que le fichier ne change pas)."""
    return RIO.last_line_ns(path)


def discover_rollouts(cfg: dict[str, Any]) -> list[str]:
    """Tous les rollouts du dossier des sessions, un fichier par fil (`.jsonl`, sinon `.jsonl.zst`)."""
    return RIO.rollouts_in(sessions_dir(cfg), os.path.join("*", "*", "*", "rollout-*"))


def file_changed(st: dict[str, Any] | None, path: str, sig: list[int] | None = None) -> bool:
    """Le rollout a-t-il change depuis sa derniere lecture complete ? Signature (taille, date) enregistree a la lecture ;
    a defaut (etat d'une version precedente), un `.jsonl` dont la taille differe de l'octet lu, et un `.jsonl.zst`
    toujours (une fois : la lecture enregistre sa signature). Une page lue par une version anterieure comme un fil a
    part (`phantom_of`) est a relire."""
    if st is None or phantom_of(path, st):
        return True
    sig = sig or RIO.signature(path)
    if st.get("sig"):
        return list(st["sig"]) != sig
    return RIO.is_compressed(path) or sig[0] != int(st.get("offset", -1))


def phantom_of(path: str, st: dict[str, Any] | None) -> str | None:
    """Session fantome d'une page de fil lue par une version anterieure (son etat prend la page pour le fil) :
    l'identifiant de cette session, sinon None."""
    _tid, page = rollout_ids(path)
    meta = st.get("meta") if isinstance(st, dict) else None
    if not page or not isinstance(meta, dict) or meta.get("thread_id") != page:
        return None
    return str(meta.get("root_id") or page)


def _page_base(path: str) -> str | None:
    """Fichier dont une page continue le fil (`history_base.thread_id` : le fil, ou la page precedente) ; None sinon."""
    base = (((read_thread_meta(path) or {}).get("page")) or {}).get("base_thread_id")
    return base if isinstance(base, str) and base else None


def _page_seed(files: dict[str, Any], path: str) -> tuple[bool, dict[str, Any] | None]:
    """(prete, etat initial) d'une page jamais lue : la numerotation de sa base (fichier ou page nommee par
    `history_base`) continue. Rangs des reponses (`index_base`) et fenetre de contexte en cours : Codex numerote ses
    fenetres pour le fil entier (`window_number` 3, 4, 5 dans la page dont la base finit a 2, constate le 2026-12-11),
    pas ses reponses ; sans cela les releves de la page reprenaient au rang 0 de la fenetre 0, ceux de la base.
    Base en cours de lecture (par tranches) : pas prete, la page attend le passage suivant."""
    tid, page = rollout_ids(path)
    base = _page_base(path) if tid and page else None
    if not base:
        return True, None
    for k, st in files.items():
        t, p = rollout_ids(k)
        if t != tid or (p or t) != base or not isinstance(st, dict) or phantom_of(k, st):
            continue
        if st.get("sig"):
            window = _as_int(st.get("window"))
            return True, {"index_base": _as_int(st.get("responses")) + _as_int(st.get("index_base")),
                          "window": window, "window_base": window}
        return RIO.existing(k) is None, None    # * base encore lisible et lue en partie : attendre sa fin
    return True, None     # ? base jamais lue (hors fenetre) : la page numerote depuis 0, comme avant


def _needs_seed(st: dict[str, Any] | None) -> bool:
    """Page sans rang de depart et sans reponse lue : jamais lue, relue depuis le debut (`reimport`), ou vue avant que
    son session_meta soit ecrit (fichier cree vide : sa base etait alors inconnue)."""
    return st is None or (isinstance(st, dict) and "index_base" not in st and not _as_int(st.get("responses")))


def _with_seed(st: dict[str, Any] | None, seed: dict[str, Any] | None) -> dict[str, Any] | None:
    """Etat de depart d'une page : sa numerotation (`_page_seed`) tant qu'aucune reponse n'est lue."""
    if not seed or not _needs_seed(st):
        return st
    return {**(st or {}), **seed}


def _restart_state(st: dict[str, Any]) -> dict[str, Any]:
    """Etat d'un fichier relu depuis le debut parce qu'il a ete tronque ou remplace : seuls restent le rang de depart
    d'une page (`index_base`, fenetre `window_base`) et la version du lecteur qui a ecrit ses premiers evenements (le
    premier evenement d'un identifiant gagne : une relecture sur place ne les remplace pas)."""
    out = {k: st[k] for k in ("index_base", "window_base", "reader") if k in st}
    if "window_base" in out:
        out["window"] = out["window_base"]
    return out


def _bases_first(paths: list[str]) -> list[str]:
    """Ordre de lecture ou chaque page suit sa base quand les deux sont a lire (le rattrapage lit le plus recent
    d'abord) : la page reprend alors la numerotation de sa base (`_page_seed`). Autres fichiers : ordre inchange."""
    if not any(rollout_ids(p)[1] for p in paths):
        return paths
    where: dict[tuple[str, str], int] = {}
    for i, p in enumerate(paths):
        t, pg = rollout_ids(p)
        if t:
            where[(t, pg or t)] = i
    out: list[str] = []
    waiting: dict[tuple[str, str], list[str]] = {}
    done: set[tuple[str, str]] = set()

    def emit(p: str) -> None:
        out.append(p)
        t, pg = rollout_ids(p)
        if t:
            ident = (t, pg or t)
            done.add(ident)
            for q in waiting.pop(ident, []):
                emit(q)

    for i, p in enumerate(paths):
        t, pg = rollout_ids(p)
        if t and pg:
            base = _page_base(p)
            b = (t, base) if base else None
            if b is not None and b not in done and where.get(b, -1) > i:
                waiting.setdefault(b, []).append(p)
                continue
        emit(p)
    for qs in waiting.values():
        out.extend(qs)     # ? base jamais rencontree : ordre d'origine
    return out


RETIRED_DIRNAME = "retired-sessions"
_ROLLOUT_SEGMENT_RE = re.compile(r"\Asegment-[0-9]+-[0-9]+-rollout\.jsonl\Z")


def retire_phantom_session(store: EventStore, session_id: str) -> tuple[str, str | None]:
    """Retire du store la session fantome d'une page, juste avant que la page soit relue sous son fil : son dossier de
    segments est DEPLACE (jamais supprime) sous `<home>/import/retired-sessions/codex/`. Rend (issue, chemin) : `moved`,
    `absent` (rien a deplacer), `kept` (le dossier contient autre chose que des segments d'import de rollout : laisse en
    place), `failed` (deplacement impossible pour l'instant : la page attend, retente au prochain import)."""
    skey = session_key(session_id)
    seg = os.path.join(store.segments_s, CLIENT_CODEX, skey)
    spool = os.path.join(store.spool_s, CLIENT_CODEX, skey)
    try:
        names = os.listdir(longpath(seg))
    except FileNotFoundError:
        names = None
    except OSError:
        return "failed", None
    try:
        spooled = os.listdir(longpath(spool))
    except FileNotFoundError:
        spooled = []
    except OSError:
        return "failed", None
    if spooled or (names is not None and any(n != "_index.json" and not _ROLLOUT_SEGMENT_RE.match(n) for n in names)):
        return "kept", seg        # ! autre chose qu'un import de cette page (evenement de hook...) : rien n'est touche
    dest = None
    if names is not None:
        root = os.path.join(store.home_s, STATE_DIRNAME, RETIRED_DIRNAME, CLIENT_CODEX)
        dest = os.path.join(root, skey)
        if os.path.exists(longpath(dest)):
            dest = f"{dest}-{time.time_ns()}"
        try:
            os.makedirs(longpath(root), exist_ok=True)
            os.replace(longpath(seg), longpath(dest))
        except OSError:
            return "failed", None
    try:
        os.rmdir(longpath(spool))     # * dossier du spool VIDE : sinon la session resterait listee
    except OSError:
        pass
    return ("moved", dest) if dest else ("absent", None)


def unretire_phantom_session(store: EventStore, session_id: str) -> str | None:
    """Annulation d'une relecture (`undo_reimport`) : la session fantome d'une page, retiree avant que la page soit relue
    sous son fil (`retire_phantom_session`), est remise en place (son dernier dossier retire), avec l'etat de la page
    d'avant la marque. Deja en place, ou rien de retire : rien a faire. Rend None, ou le motif d'un echec."""
    skey = session_key(session_id)
    seg = os.path.join(store.segments_s, CLIENT_CODEX, skey)
    if os.path.isdir(longpath(seg)):
        return None
    root = os.path.join(store.home_s, STATE_DIRNAME, RETIRED_DIRNAME, CLIENT_CODEX)
    try:
        names = [n for n in os.listdir(longpath(root))
                 if n == skey or (n.startswith(skey + "-") and n[len(skey) + 1:].isdigit())]
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    if not names:
        return None
    # * nom sans suffixe : le premier retrait ; les suivants portent leur heure (`retire_phantom_session`)
    last = max(names, key=lambda n: (n != skey, int(n[len(skey) + 1:] or 0) if n != skey else 0))
    try:
        os.makedirs(longpath(os.path.dirname(seg)), exist_ok=True)
        os.replace(longpath(os.path.join(root, last)), longpath(seg))
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def first_seen_active(path: str, sig: list[int], cutoff_ns: int) -> tuple[bool, int | None]:
    """(actif depuis `cutoff_ns`, heure de la derniere ligne si elle a ete lue) d'un rollout jamais lu.

    # * Date de modification recente : actif. `.jsonl.zst` cree (compresse) avant la fenetre : inactif, sans rien
    #   decompresser (son contenu etait complet). Sinon la derniere ligne ecrite fait foi (date figee sous Windows).
    """
    if sig[1] >= cutoff_ns:
        return True, None
    born = RIO.compressed_at_ns(path)
    if born is not None and born < cutoff_ns:
        return False, None
    ts = last_line_ns(path)
    return ts is not None and ts >= cutoff_ns, ts


def list_rollouts(cfg: dict[str, Any], days: float | None = None, whole_sessions: bool = True,
                  state: dict[str, Any] | None = None) -> list[str]:
    """Rollouts actifs dans les `days` derniers jours (tous si None), du plus ancien au plus recent.

    # * Une session longue garde ses premiers sous-agents, termines, dans des fichiers plus anciens que la
    #   fenetre : constate le 2026-09-19, session commencee le 10, 41 fils sur 71 hors d'une fenetre de 7 jours.
    #   Une session touchee dans la fenetre est donc lue en entier (`whole_sessions`) ; on lit pour cela
    #   l'en-tete de chaque fichier (0,1 s pour 561 rollouts).
    # ! Sous Windows, la date de modification d'un rollout que Codex garde ouvert reste celle de sa creation
    #   (constate le 2026-09-19 : 16:36:20 alors que Codex ecrivait a 17:18:49, meme lue par un descripteur ouvert).
    #   Un fichier ancien compte donc comme actif s'il a change depuis la derniere lecture (`state`), si sa derniere
    #   ligne lue est recente, ou, jamais lu, si sa derniere ligne ecrite est recente (`first_seen_active`).
    """
    rows = []
    for p in discover_rollouts(cfg):
        try:
            rows.append((RIO.signature(p), p))
        except OSError:
            continue
    rows.sort(key=lambda r: (r[0][1], r[1]))
    if not days:
        return [p for _, p in rows]
    cutoff_ns = int((time.time() - days * 86400) * 1e9)
    tracked = (state or {}).get("files") or {}
    seen = (state or {}).get("seen") or {}
    chosen = set()
    for sig, p in rows:
        k = state_key(p)
        st = tracked.get(k)
        if sig[1] >= cutoff_ns:
            chosen.add(p)
        elif st is not None:
            if file_changed(st, p, sig) or int(st.get("last_ns") or 0) >= cutoff_ns:
                chosen.add(p)      # * a change depuis la derniere lecture, ou derniere ligne lue recente
        elif (seen.get(k) or {}).get("sig") == sig and seen[k].get("last_ns") is not None:
            if int(seen[k]["last_ns"]) >= cutoff_ns:
                chosen.add(p)      # * jamais lu, deja examine : sa derniere ligne est connue
        elif first_seen_active(p, sig, cutoff_ns)[0]:
            chosen.add(p)          # * jamais lu, date figee : le contenu dit quand il a ete ecrit
    if whole_sessions and chosen:
        roots = {_root_of(p, state) for p in chosen} - {None}
        chosen |= {p for _, p in rows if p not in chosen and _root_of(p, state) in roots}
    return [p for _, p in rows if p in chosen]


def _root_of(path: str, state: dict[str, Any] | None = None) -> str | None:
    """Session (fil racine) d'un rollout : connue de l'etat d'import, sinon lue dans son session_meta ; a defaut, le
    fil du nom de fichier."""
    k = state_key(path)
    st = ((state or {}).get("files") or {}).get(k)
    # * page lue par une version anterieure comme un fil a part : son etat nomme une session fantome
    known = ((st or {}).get("meta") or {}) if not phantom_of(path, st) else {}
    root = known.get("root_id") or (((state or {}).get("seen") or {}).get(k) or {}).get("root")
    if root:
        return str(root)
    meta = read_thread_meta(path) or {}
    if meta.get("root_id"):
        return meta["root_id"]
    tid = _thread_id_from_path(path)
    # * page illisible (fantome : son etat ne dit rien) : session du fil d'apres un autre fichier du meme fil
    return _thread_roots((state or {}).get("files") or {}).get(str(tid), tid) if tid else tid


def _thread_roots(files: dict[str, Any]) -> dict[str, str]:
    """{fil: session} d'apres les etats de lecture qui ne sont pas ceux d'une page fantome (meta.root_id)."""
    out: dict[str, str] = {}
    for k, st in files.items():
        if isinstance(st, dict) and not phantom_of(k, st):
            root = (st.get("meta") or {}).get("root_id")
            if root:
                out.setdefault(str(rollout_ids(k)[0]), str(root))
    return out


def read_thread_meta(path: str, max_lines: int = 40) -> dict[str, Any] | None:
    """Premier session_meta du fil lui-meme (un sous-agent recopie aussi celui de son parent). Page d'un fil : son
    session_meta porte l'identifiant du fil, jamais celui de la page."""
    tid, page = rollout_ids(path)
    try:
        with open_rollout(path) as fh:
            for i, line in enumerate(fh):
                if i >= max_lines:
                    break
                if b'"session_meta"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
                if o.get("type") == "session_meta" and (tid is None or p.get("id") == tid):
                    return _meta_from_payload(p, tid, page, o.get("ordinal"))
    except OSError:
        return None
    return None


def _page_of(p: dict[str, Any], page: str, ordinal: Any) -> dict[str, Any]:
    """Page d'un fil (`history_mode: paginated`) : identifiant du fichier, page ou fil de base, et premier ordinal propre.

    # * `history_start_ordinal` seulement si le session_meta de la page porte lui-meme `end_ordinal_exclusive` (constate
    #   sur les 3 pages : les ordinaux continuent ceux de la base). Une ligne ulterieure d'ordinal inferieur serait alors
    #   recopiee de la base (deja lue dans son propre fichier) : `_replayed`. Autre numerotation : rien n'est presume.
    """
    hb = p.get("history_base") if isinstance(p.get("history_base"), dict) else {}
    end = hb.get("end_ordinal_exclusive")
    known = isinstance(end, int) and not isinstance(end, bool) and isinstance(ordinal, int) and ordinal == end
    return {"page_id": page, "base_thread_id": str(hb["thread_id"])[:80] if isinstance(hb.get("thread_id"), str) else None,
            "base_end_ordinal": end if isinstance(end, int) and not isinstance(end, bool) else None,
            "history_start_ordinal": end if known else None}


def _meta_from_payload(p: dict[str, Any], tid: str | None, page: str | None = None, ordinal: Any = None) -> dict[str, Any]:
    src = p.get("source")
    # * Origine du fil en clair (`exec` : `codex exec`, non interactif ; `vscode`, `cli`...) ; un sous-agent porte un objet.
    session_source = src if isinstance(src, str) and not src.startswith("{") else None
    spawn: dict[str, Any] = {}
    if isinstance(src, str) and src.startswith("{"):
        try:
            src = json.loads(src)
        except ValueError:
            pass
    if isinstance(src, dict):
        spawn = ((src.get("subagent") or {}).get("thread_spawn") or {}) if isinstance(src.get("subagent"), dict) else {}
    # * Depuis codex-cli 0.16x, le session_meta porte aussi ces champs a plat (parent_thread_id, agent_nickname...).
    spawn = {**{k: p[k] for k in ("parent_thread_id", "agent_role", "agent_nickname", "agent_path") if p.get(k)}, **spawn}
    thread_id = p.get("id") if isinstance(p.get("id"), str) else tid
    parent = spawn.get("parent_thread_id") if isinstance(spawn.get("parent_thread_id"), str) else None
    root = p.get("session_id") if isinstance(p.get("session_id"), str) and p.get("session_id") else (parent or thread_id)
    meta = {"thread_id": thread_id, "root_id": root, "parent_id": parent,
            "depth": spawn.get("depth") if isinstance(spawn.get("depth"), int) else (0 if not parent else None),
            "agent_role": spawn.get("agent_role") if isinstance(spawn.get("agent_role"), str) else None,
            "agent_nickname": spawn.get("agent_nickname") if isinstance(spawn.get("agent_nickname"), str) else None,
            "agent_path": str(spawn.get("agent_path"))[:120] if spawn.get("agent_path") else None,
            "cwd": clean_path(p.get("cwd")), "cli_version": p.get("cli_version") if isinstance(p.get("cli_version"), str) else None,
            "originator": p.get("originator") if isinstance(p.get("originator"), str) else None,
            "thread_source": p.get("thread_source") if isinstance(p.get("thread_source"), str) else None,
            "session_source": session_source[:40] if session_source else None,
            "started": p.get("timestamp") if isinstance(p.get("timestamp"), str) else None}
    if page:
        # * Une page continue un fil : l'historique rejoue d'un fil fourche est en tete de son PREMIER fichier.
        meta["page"] = _page_of(p, page, ordinal)
        return meta
    fork = _fork_of(p)
    if fork:
        meta["fork"] = fork
    return meta


def _fork_of(p: dict[str, Any]) -> dict[str, Any] | None:
    """Fil fourche (contrat C7) : le rollout de l'enfant commence par l'historique REJOUE de son parent.

    # * Constate le 2026-12-07 (26 rollouts fourches sur 251) : un sous-agent fourche porte `forked_from_id` et
    #   `subagent_history_start_ordinal` ; ses lignes d'ordinal 1 a N-1 (session_meta du parent, messages, appels,
    #   compactions) sont celles du parent, recopiees d'un bloc ; les siennes commencent a l'ordinal N. Un fil fourche
    #   par l'utilisateur ne porte que `forked_from_id` : l'historique rejoue est alors le bloc ecrit d'un trait juste
    #   apres son session_meta (lignes a moins de REPLAY_GAP_NS l'une de l'autre).
    # ! Sans `forked_from_id`, rien n'est rejoue d'un parent (ex. `guardian_review` porte un ordinal mais aucun parent).
    """
    parent = p.get("forked_from_id")
    if not isinstance(parent, str) or not parent:
        return None
    start = p.get("subagent_history_start_ordinal")
    return {"forked_from_id": parent[:80],
            "history_start_ordinal": start if isinstance(start, int) and not isinstance(start, bool) else None}


# --------------------------------------------------------------------------- analyse d'un rollout
class RolloutReader:
    """Transforme les lignes d'un rollout en evenements AgentWatch. Etat serialisable entre deux lectures."""

    def __init__(self, path: str, store: EventStore, cfg: dict[str, Any], key: bytes, state: dict[str, Any] | None = None) -> None:
        from agentwatch.adapters import AdapterContext, get_adapter
        self.path = path
        self.store = store
        self.cfg = cfg
        self.key = key
        self.fp = lambda s: P.fingerprint(key, s)
        st = dict(state or {})
        st.setdefault("offset", 0)
        st.setdefault("meta", None)
        st.setdefault("model", None)
        st.setdefault("cwd", None)
        st.setdefault("turn_id", None)
        st.setdefault("window", 0)
        st.setdefault("responses", 0)
        st.setdefault("open_execs", {})        # call_id -> {"emitter": response_id|None, "actions": [[item_id, size], ...]}
        st.setdefault("open_calls", {})        # call_id -> {"tool": str, "emitter": response_id|None}
        st.setdefault("pending_emit", [])      # appels emis depuis le dernier token_usage_record
        st.setdefault("to_consume", [])        # [[call_id, taille de sortie, "exec"|"fn"]] depuis la derniere reponse
        st.setdefault("done_execs", {})        # exec ferme en attente de sa reponse consommatrice : call_id -> actions
        st.setdefault("emitters", {})          # appel de haut niveau -> reponse emettrice
        st.setdefault("emit_tokens", {})       # appel de haut niveau -> tokens de sortie de sa reponse emettrice
        st.setdefault("emit_input", {})        # appel de haut niveau -> [entree totale, dont cache] de sa reponse emettrice
        st.setdefault("emit_provenance", {})   # references explicites ; distinctes de la regle d'allocation
        st.setdefault("output_provenance", {})  # sortie de fonction (meme quand un item a deja fourni la fin)
        st.setdefault("totals", _usage_numbers(None))
        st.setdefault("messages", 0)
        st.setdefault("execs_without_actions", 0)
        st.setdefault("uninterpreted", {})    # type de ligne ou d'element -> lignes lues mais pas traduites en evenements
        st.setdefault("duplicates", {})       # doublons reconnus (meme fait deja importe sous une autre forme) -> nombre
        st.setdefault("recent_msg_fps", [])   # empreintes des derniers textes de messages lus dans des lignes response_item
        st.setdefault("pending_items", [])    # elements AgentMessage/UserMessage en attente de rapprochement (10 lignes)
        st.setdefault("inherited_calls", [])  # appels rejoues de l'historique du parent (fil fourche)
        self.st = st
        self._inherited = False                 # * ligne en cours rejouee depuis l'historique du parent (contrat C7)
        self._inherited_ids = set(st["inherited_calls"])
        self._src: dict[str, Any] | None = None
        self._src_identity: dict[str, Any] | None = None
        self._recent_texts: list[str] = []      # * textes des derniers messages : en memoire seulement, jamais dans l'etat
        self._pending_texts: dict[str, str] = {}
        self.events: list[dict[str, Any]] = []
        self.adapter = get_adapter(CLIENT_CODEX)
        self._ctx_cls = AdapterContext
        self._args_cache: dict[str, Any] = {}
        self._sig: tuple[bytes, list[tuple[int, int]]] | None = None
        self.new_bad_lines = 0                  # * lignes au format inattendu sautees pendant cette lecture
        self._page = rollout_ids(path)[1]       # * page d'un fil (fichier `<fil>_<page>`), None pour son premier fichier
        self._last_end: dict[str, Any] | None = None   # * dernier evenement de fin fabrique (statut d'une action d'exec)

    # ------------------------------------------------------------------ identite du fil
    @property
    def meta(self) -> dict[str, Any]:
        m = self.st.get("meta")
        if not m:
            tid = _thread_id_from_path(self.path)
            m = {"thread_id": tid, "root_id": tid, "parent_id": None, "depth": 0, "agent_role": None,
                 "agent_nickname": None, "agent_path": None, "cwd": None}
            self.st["meta"] = m
        return m

    @property
    def session_id(self) -> str | None:
        return self.meta.get("root_id") or self.meta.get("thread_id")

    @property
    def agent_id(self) -> str | None:
        m = self.meta
        return m.get("thread_id") if m.get("root_id") and m.get("thread_id") != m.get("root_id") else None

    @property
    def agent_type(self) -> str | None:
        m = self.meta
        return (m.get("agent_role") or "subagent") if self.agent_id else None

    # ------------------------------------------------------------------ fabrication d'evenements
    def _event_id(self, *parts: Any) -> str:
        head = ["rollout", str(self.meta.get("thread_id"))]
        if self._page:
            # * Page d'un fil : ses rangs de reponse et ses octets repartent de zero ; l'identifiant de la page evite qu'un
            #   evenement de la page prenne celui d'un evenement d'une autre page du meme fil (doublon ecarte a tort).
            head.append(f"page:{self._page}")
        return P.sha256_hex("|".join([*head, *[str(x) for x in parts]]).encode("utf-8"))[:32]

    def _rank_id(self, prefix: str, idx: int) -> str:
        """Identifiant fabrique d'une reponse sans identifiant ecrit : son rang dans le fichier (et la page)."""
        return f"{prefix}-{self._page}-{idx}" if self._page else f"{prefix}-{idx}"

    def _finish(self, ev: dict[str, Any], ns: int | None, eid: str) -> None:
        from agentwatch.collector.ingest import sanitize_event
        ev["source"] = S.SOURCE_IMPORT
        ev["event_id"] = eid
        # * Toujours l'heure du rollout (jamais celle de l'import) : a defaut, celle de la derniere ligne lue.
        ns = ns if ns is not None else self.st.get("last_ns")
        if ns is not None:
            ev["received_time_ns"] = ns
            ev["received_time"] = S.now_iso(ns / 1e9)
        ev["evidence"]["import_source"] = SOURCE
        if self._src is not None:
            ev["evidence"]["source"] = dict(self._src)
        if self._src_identity and (ev.get("call_id") or ev.get("phase") == S.PHASE_USAGE):
            ev["evidence"]["source_identity"] = dict(self._src_identity)
        if self.agent_id and not ev.get("agent_id"):
            ev["agent_id"], ev["agent_type"] = self.agent_id, self.agent_type
        if self._inherited or (ev.get("call_id") and ev["call_id"] in self._inherited_ids):
            ev["evidence"]["inherited_from_parent"] = True
        ev = sanitize_event(ev, self.key, self.cfg)
        self.events.append(ev)

    def _marker(self, phase: str, ns: int | None, eid_parts: tuple[Any, ...], meta: dict[str, Any] | None = None,
                hook_name: str | None = None) -> None:
        ev = S.empty_event()
        ev.update({"client": CLIENT_CODEX, "phase": phase, "session_id": self.session_id, "turn_id": self.st.get("turn_id"),
                   "model": self.st.get("model"), "cwd": self.st.get("cwd"), "project_dir": self._project(),
                   "hook_event_name": hook_name or f"rollout:{phase}"})
        if meta is not None:
            ev["session_meta"] = meta
        self._finish(ev, ns, self._event_id(phase, *eid_parts))

    def _project(self) -> str | None:
        return self.meta.get("cwd") or self.st.get("cwd")

    def _tool_events(self, call_id: str, tool: str, tool_input: Any, response: Any, start_ns: int | None, end_ns: int | None,
                     cwd: str | None, evidence: dict[str, Any], with_start: bool = True,
                     synthetic: bool = False) -> dict[str, Any] | None:
        """Un debut et une fin, fabriques comme des payloads de hook puis passes par l'adaptateur Codex.

        # ! `synthetic` : la reponse est fabriquee (image vue, patch) ; ses empreintes ne diraient rien du contenu
        #   reel et feraient passer deux resultats differents pour identiques. Elles sont retirees.
        """
        ctx = self._ctx_cls(self.cfg, self.fp, self._project())
        base = {"session_id": self.session_id, "turn_id": self.st.get("turn_id"), "cwd": cwd or self.st.get("cwd"),
                "model": self.st.get("model"), "tool_name": tool, "tool_use_id": call_id, "tool_input": tool_input}
        end_ev = None
        if with_start:
            ev = self.adapter.parse_hook_payload(dict(base, hook_event_name="PreToolUse"), ctx)
            ev["warnings"] = [w for w in ev["warnings"] if w != "tool_input missing"]
            ev["evidence"].pop("payload_keys", None)
            self._finish(ev, start_ns, self._event_id("start", call_id))
        if response is not _NO_END:
            ev = self.adapter.parse_hook_payload(dict(base, hook_event_name="PostToolUse", tool_response=response), ctx)
            ev["warnings"] = [w for w in ev["warnings"] if w not in ("tool_input missing",)]
            ev["evidence"].pop("payload_keys", None)
            ev["evidence"].update(evidence)
            if synthetic:
                ev["result_fingerprint"] = None
                ev["content_fingerprint"] = None
                ev["output_size_bytes"] = None
                ev["output_size_source"] = None
                ev["evidence"].pop("state_fp", None)
            self._finish(ev, end_ns, self._event_id("end", call_id))
            end_ev = ev
        self._last_end = end_ev
        return end_ev

    # ------------------------------------------------------------------ lecture
    def _skip(self, key: str) -> None:
        """Ligne lue mais pas (encore) traduite en evenement : comptee, jamais perdue en silence."""
        self.st["uninterpreted"][key] = self.st["uninterpreted"].get(key, 0) + 1

    def _dup(self, key: str) -> None:
        self.st["duplicates"][key] = self.st["duplicates"].get(key, 0) + 1

    def _replayed(self, o: dict[str, Any], ns: int | None) -> bool:
        """La ligne vient-elle de l'historique du parent, rejoue en tete du rollout d'un fil fourche (`_fork_of`), ou de
        la base d'une page (`_page_of`) ?"""
        page = self.meta.get("page")
        if isinstance(page, dict):
            start, ordinal = page.get("history_start_ordinal"), o.get("ordinal")
            # * Ordinal ecrit seulement (jamais le rang de la ligne : une page ne commence pas a l'ordinal 0).
            return (isinstance(start, int) and isinstance(ordinal, int) and not isinstance(ordinal, bool)
                    and ordinal < start)
        fork = self.meta.get("fork")
        if not isinstance(fork, dict):
            return False
        ordinal = o.get("ordinal")
        if not isinstance(ordinal, int) or isinstance(ordinal, bool):
            ordinal = int(self.st.get("line_no", 1)) - 1
        if ordinal <= 0:
            return False                   # * session_meta du fil lui-meme (il ouvre le bloc rejoue : `_on_session_meta`)
        if isinstance(fork.get("history_start_ordinal"), int):
            return ordinal < fork["history_start_ordinal"]
        last = fork.get("burst_ns")
        if last is None or ns is None or ns - last > REPLAY_GAP_NS:
            fork["burst_ns"] = None        # * premier ecart : le bloc rejoue est fini, il ne reprend jamais
            return False
        fork["burst_ns"] = ns
        return True

    def _consume(self, call_id: str, size: int, kind: str) -> bool:
        """Sortie lue par la prochaine reponse du fil (`to_consume`). Une sortie rejouee de l'historique du parent a ete
        consommee par une reponse du parent, pas par celle de ce fil : elle n'y entre pas (rend False)."""
        if self._inherited:
            return False
        self.st["to_consume"].append([call_id, size, kind])
        return True

    def _note_inherited_call(self, call_id: str) -> None:
        """Appel ouvert par une ligne rejouee : ses evenements suivants (fin, allocation de tokens) le restent aussi."""
        if self._inherited and call_id not in self._inherited_ids:
            self._inherited_ids.add(call_id)
            self.st["inherited_calls"].append(call_id)
            del self.st["inherited_calls"][:-500]

    def _activity(self, ns: int | None, eid_parts: tuple[Any, ...], kind: str, meta: dict[str, Any]) -> None:
        self._marker(S.PHASE_ACTIVITY, ns, eid_parts, {"kind": kind, **{k: v for k, v in meta.items() if v is not None}},
                     f"rollout:{kind}")

    def feed(self, raw: bytes, offset: int) -> None:
        """Traite une ligne complete (octets) situee a `offset` dans le fichier. Une ligne au format inattendu est
        comptee (`bad_lines`, la premiere notee dans `bad_line`) et sautee : jamais fatale pour le fichier."""
        try:
            self._feed(raw, offset)
        except _LINE_ERRORS as exc:
            self.st["bad_lines"] = _as_int(self.st.get("bad_lines")) + 1
            self.new_bad_lines += 1
            self._skip("<ligne au format inattendu, ignoree>")
            if not self.st.get("bad_line"):
                self.st["bad_line"] = {"line": self.st.get("line_no"), "error": type(exc).__name__}

    def _feed(self, raw: bytes, offset: int) -> None:
        self.st["line_no"] = _as_int(self.st.get("line_no")) + 1
        self._inherited = False
        if self.st["pending_items"]:
            self.flush_items()
        # * Source de chaque evenement : fichier, ligne et octet dans le rollout (`inspect` montre les memes lignes). Nom
        #   logique `.jsonl` et octet du contenu decompresse, que Codex ait compresse le fichier ou non.
        self._src = {"file": RIO.logical_name(os.path.basename(self.path)), "line": self.st["line_no"], "offset": offset}
        self._src_identity = None
        try:
            o = json.loads(raw)
        except ValueError:
            self.st["invalid_lines"] = self.st.get("invalid_lines", 0) + 1
            self._skip("<ligne JSON invalide>")
            return
        if not isinstance(o, dict):
            self._skip("<ligne JSON non objet>")
            return
        t = o.get("type")
        raw_p = o.get("payload")
        p: dict[str, Any] = raw_p if isinstance(raw_p, dict) else {}
        pt = p.get("type")
        if t in ("response_item", "event_msg", "token_usage_record"):
            # Champs observes du journal uniquement. Un turn_id commun n'est pas
            # un lien appel -> reponse ; ne jamais le promouvoir en correlation.
            self._src_identity = {"record_type": t, **{k: p[k] for k in
                ("id", "call_id", "response_id", "session_id", "thread_id", "turn_id")
                if isinstance(p.get(k), str) and 0 < len(p[k]) <= 160}}
            it = p.get("item")
            if isinstance(it, dict) and isinstance(it.get("id"), str) and 0 < len(it["id"]) <= 160:
                self._src_identity["item_id"] = it["id"]
        ns = iso_to_ns(o.get("timestamp"))
        if ns is not None:
            self.st["last_ns"] = ns
            if pt != "thread_settings_applied":
                # * Reglages de fil appliques apres coup (jusqu'a 1 226 h plus tard) : ils ne datent pas l'activite.
                self.st["activity_ns"] = ns
        self._inherited = self._replayed(o, ns)
        if self._inherited:
            inh = self.st.setdefault("inherited", {"lines": 0, "usage_records": 0})
            inh["lines"] += 1
        if t == "session_meta":
            self._on_session_meta(p, ns, o.get("ordinal"))
        elif t == "turn_context":
            self.st["turn_id"] = p.get("turn_id") if isinstance(p.get("turn_id"), str) else self.st.get("turn_id")
            self.st["model"] = p.get("model") if isinstance(p.get("model"), str) else self.st.get("model")
            self.st["cwd"] = clean_path(p.get("cwd")) or self.st.get("cwd")
        elif t == "token_usage_record":
            self._on_usage(p, ns)
        elif t == "compacted":
            self.st["window"] = _as_int(p.get("window_number")) or _as_int(self.st.get("window")) + 1
            self._marker(S.PHASE_COMPACT_END, ns, ("compacted", offset),
                         {"compact_type": "codex", "window": self.st["window"],
                          "response_index": self.st["responses"] + _as_int(self.st.get("index_base")),
                          "input_tokens_before": self.st.get("last_input"),
                          "replacement_items": len(p["replacement_history"]) if isinstance(p.get("replacement_history"), list) else None,
                          # * messages d'autres agents que la compaction GARDE tels quels (constate le 2026-09-21 : un
                          #   sous-agent les garde tous, 24 sur 24 ; le fil principal aucun, 0 sur 95) : un fait, pas une correlation
                          "replacement_agent_messages": (sum(1 for h in p["replacement_history"]
                                                             if isinstance(h, dict) and h.get("type") == "agent_message")
                                                         if isinstance(p.get("replacement_history"), list) else None),
                          "compaction_response_id": p.get("compaction_response_id") if isinstance(p.get("compaction_response_id"), str) else None})
            self._on_compacted_tools(p.get("replacement_history"), ns)
        elif t == "world_state":
            self._on_world_state(p, ns, offset)
        elif t == "event_msg":
            self._on_event_msg(p, pt, ns, offset)
        elif t == "response_item":
            self._on_response_item(p, pt, ns, offset)
        elif t == "inter_agent_communication_metadata":
            self.st["trigger_turn"] = p.get("trigger_turn") if isinstance(p.get("trigger_turn"), bool) else None
        elif t == "realtime_item":
            text = p.get("text") if isinstance(p.get("text"), str) else None
            # * Mode vocal : segments de transcription, element promu dans la conversation, ouverture et fermeture.
            self._activity(ns, ("realtime", p.get("id") or offset), "realtime",
                           {"type": str(p.get("type") or "")[:60] or None, "item_id": str(p.get("id") or "")[:80] or None,
                            "realtime_session_id": str(p.get("realtime_session_id") or "")[:80] or None,
                            "role": str(p.get("role") or "")[:20] or None, "outcome": str(p.get("outcome") or "")[:40] or None,
                            "promoted_item_id": str(p.get("item_id") or "")[:80] or None,
                            "text_chars": len(text) if text is not None else None})
        else:
            self._skip(f"ligne {t}")

    def _on_session_meta(self, p: dict[str, Any], ns: int | None, ordinal: Any = None) -> None:
        tid = _thread_id_from_path(self.path)
        if self.st.get("meta_seen") or (tid and p.get("id") != tid):
            return    # * copie du session_meta du parent dans un sous-agent : ignoree
        self.st["meta"] = _meta_from_payload(p, tid, self._page, ordinal)
        self.st["meta_seen"] = True
        m = self.meta
        if isinstance(m.get("fork"), dict):
            m["fork"]["burst_ns"] = ns     # * le bloc rejoue du parent suit immediatement ce session_meta
        self.st["cwd"] = self.st.get("cwd") or m.get("cwd")
        info = {k: m.get(k) for k in ("cli_version", "originator", "thread_source", "session_source")}
        if isinstance(m.get("page"), dict):
            # * Page : le fil continue (meme contexte, meme agent) ; ni debut de session ni nouveau debut de sous-agent,
            #   qui compteraient une epoque de contexte ou une reprise de plus.
            page = m["page"]
            self._activity(ns, ("page_meta",), "history_page",
                           {**info, "page_id": page.get("page_id"), "base_thread_id": page.get("base_thread_id"),
                            "base_end_ordinal": page.get("base_end_ordinal")})
            return
        if self.agent_id:
            info.update({"agent_id": self.agent_id, "agent_type": self.agent_type, "agent_nickname": m.get("agent_nickname"),
                         "agent_path": m.get("agent_path"), "parent_thread_id": m.get("parent_id"), "depth": m.get("depth")})
            self._marker(S.PHASE_SUBAGENT_START, ns, ("meta",), info, "rollout:thread_spawn")
        else:
            info["start_type"] = m.get("thread_source") or "rollout"
            self._marker(S.PHASE_SESSION_START, ns, ("meta",), info, "rollout:session_meta")

    def _on_world_state(self, p: dict[str, Any], ns: int | None, offset: int) -> None:
        state = p.get("state") if isinstance(p.get("state"), dict) else {}
        agents_md = (state.get("agents_md") or {}).get("text") if isinstance(state.get("agents_md"), dict) else None
        skills = (state.get("host_skills") or {}).get("body") if isinstance(state.get("host_skills"), dict) else None
        meta: dict[str, Any] = {"role": "context", "full": bool(p.get("full"))}
        if isinstance(agents_md, str):
            meta["agents_md_chars"] = len(agents_md)
            meta["agents_md_fp"] = self.fp(agents_md)[:16]
        if isinstance(skills, str):
            meta["skills_chars"] = len(skills)
        meta["chars"] = len(json.dumps(state, ensure_ascii=False))
        self._marker(S.PHASE_MESSAGE, ns, ("world_state", offset), meta, "rollout:world_state")

    def _on_tool_inventory(self, kind: str, namespaces: Any, ns: int | None, replace: bool = False) -> None:
        """Definitions d'outils presentes dans le contexte (contrat C6), par serveur MCP : `additional_tools`
        (definitions), `tool_search_output` (outils charges a la demande), ou liste complete gardee par une compaction
        (`replace`). Une ligne ulterieure met a jour des outils par leur nom (`inventory.codex_entries`) ; un marqueur
        seulement quand l'inventaire du fil change."""
        from agentwatch.collector import inventory as INV
        entries = INV.codex_entries(namespaces)
        if not entries:
            return
        cur = self.st.setdefault("inventory", {}).setdefault(kind, {})
        known = cur.setdefault("entries", {})
        if replace:
            known.clear()
        known.update(entries)
        inv = INV.summarize(kind, SOURCE, known.values())
        fp = INV.fingerprint(inv)
        if fp == cur.get("fp"):
            return
        cur["fp"] = fp
        self._marker(S.PHASE_CONTEXT_INVENTORY, ns, ("inventory", kind, (self._src or {}).get("offset")), {"inventory": inv},
                     "rollout:context_inventory")

    def _on_compacted_tools(self, history: Any, ns: int | None) -> None:
        """Compaction : son historique de remplacement garde les definitions `additional_tools` a jour (204 fois sur 204
        dans un fil qui en avait, constate le 2026-12-07), qui remplacent l'inventaire ; sans elles, rien ne change."""
        kept = [h for h in history if isinstance(h, dict) and h.get("type") == "additional_tools"] if isinstance(history, list) else []
        if kept:
            namespaces = [n for h in kept if isinstance(h.get("tools"), list) for n in h["tools"]]
            self._on_tool_inventory("tool_definitions", namespaces, ns, replace=True)

    def _on_event_msg(self, p: dict[str, Any], pt: Any, ns: int | None, offset: int) -> None:
        if pt == "task_started":
            self.st["turn_id"] = p.get("turn_id") if isinstance(p.get("turn_id"), str) else self.st.get("turn_id")
            self._marker(S.PHASE_TURN_START, ns, ("turn", p.get("turn_id")),
                         {"model_context_window": p.get("model_context_window"), "mode": p.get("collaboration_mode_kind")})
        elif pt == "task_complete":
            self._reasoning_rest(ns, offset)
            meta = {"duration_ms": p.get("duration_ms"), "time_to_first_token_ms": p.get("time_to_first_token_ms")}
            err = p.get("error")
            if isinstance(err, dict):
                # ! Un tour coupe par Codex (quota epuise, serveur sature...) porte aussi `task_complete` : ce n'est pas
                #   un travail termine. Seule la categorie ecrite par Codex est gardee, jamais le message.
                kind = err.get("codex_error_info")
                meta["error_kind"] = (kind if isinstance(kind, str) else "other")[:60]
            self._marker(S.PHASE_TURN_END, ns, ("turn_end", p.get("turn_id"), offset), meta)
        elif pt == "turn_aborted":
            self._reasoning_rest(ns, offset)
            self._marker(S.PHASE_INTERRUPT, ns, ("abort", p.get("turn_id"), offset),
                         {"reason": p.get("reason") if isinstance(p.get("reason"), str) else None, "duration_ms": p.get("duration_ms")})
        elif pt == "thread_settings_applied":
            s = p.get("thread_settings") if isinstance(p.get("thread_settings"), dict) else {}
            if isinstance(s.get("model"), str) and s["model"]:
                self.st["model"] = s["model"]
            cm = s.get("collaboration_mode") if isinstance(s.get("collaboration_mode"), dict) else {}
            self._activity(ns, ("settings", offset), "settings",
                           {**{k: s.get(k) for k in ("model", "model_provider_id", "service_tier", "reasoning_effort",
                                                     "reasoning_summary", "approval_policy", "approvals_reviewer", "personality")
                               if isinstance(s.get(k), (str, int, float, bool))},
                            "collaboration_mode": cm.get("mode") if isinstance(cm.get("mode"), str) else
                            (cm.get("kind") if isinstance(cm.get("kind"), str) else None)})
        elif pt == "token_count":
            self._on_token_count(p, ns)
        elif pt == "item_completed":
            item = p.get("item") if isinstance(p.get("item"), dict) else {}
            ty = item.get("type")
            if ty == "CollabAgentToolCall":
                self._on_collab_item(item, p, ns)
            elif ty in TOOL_ITEMS:
                self._on_tool_item(item, p, ns)
            elif ty == "SubAgentActivity" and item.get("kind") in ("completed", "interrupted"):
                child = item.get("agent_thread_id")
                self._marker(S.PHASE_SUBAGENT_STOP, ns, ("subagent", child, item.get("id")),
                             {"agent_id": child, "kind": item.get("kind"), "agent_path": str(item.get("agent_path") or "")[:120] or None},
                             "rollout:subagent_activity")
            elif ty == "SubAgentActivity":
                # * "started", "interacted" : le fil parent lance un sous-agent ou echange avec lui (vue du parent).
                self._activity(ns, ("subagent_activity", item.get("id") or offset), "subagent_activity",
                               {"child": item.get("agent_thread_id"), "activity": str(item.get("kind") or "")[:40] or None,
                                "agent_path": str(item.get("agent_path") or "")[:120] or None})
            elif ty == "Reasoning":
                summary = sum(len(str(x.get("text") if isinstance(x, dict) else x)) for x in item.get("summary_text") or [])
                raw = sum(len(str(x.get("text") if isinstance(x, dict) else x)) for x in item.get("raw_content") or [])
                self._acc_reasoning("item", summary, raw)
            elif ty in ("AgentMessage", "UserMessage"):
                self._on_message_item(item, ty, ns)
            elif ty == "ContextCompaction":
                self._activity(ns, ("compaction_item", item.get("id") or offset), "compaction_item",
                               {"item_id": str(item.get("id") or "")[:80] or None})
            else:
                self._skip(f"element {ty}")
        else:
            self._skip(f"event_msg {pt}")

    def _on_response_item(self, p: dict[str, Any], pt: Any, ns: int | None, offset: int) -> None:
        if pt == "custom_tool_call":
            cid = p.get("call_id")
            name = p.get("name") if isinstance(p.get("name"), str) and p.get("name") else "exec"
            if isinstance(cid, str) and name != "exec":
                # * Outil personnalise autre qu'`exec` (constate : `apply_patch` des rollouts de 2025, 16 appels) : un
                #   appel ordinaire, ferme par sa sortie. Seul `exec` est un conteneur d'actions imbriquees.
                inp = p.get("input")
                self._on_function_call({"call_id": cid, "name": name,
                                        "arguments": json.dumps({"input": inp} if isinstance(inp, str) else {})}, ns)
            elif isinstance(cid, str):
                script = p.get("input") if isinstance(p.get("input"), str) else None
                self.st["open_execs"][cid] = {"emitter": None, "actions": [], "tool": name,
                                             "source": self._src, "source_identity": self._src_identity, "start_ns": ns,
                                             # * empreinte et taille du script (jamais le texte) : entree d'un echec d'exec
                                             "script_fp": self.fp(script)[:16] if script else None,
                                             "script_chars": len(script) if script is not None else None}
                self._note_inherited_call(cid)
                if not self._inherited:
                    self.st["pending_emit"].append(cid)     # * un appel rejoue a ete emis par le parent, pas par ce fil
        elif pt == "custom_tool_call_output":
            cid = p.get("call_id")
            if isinstance(cid, str) and cid in self.st["open_calls"]:
                out = p.get("output")
                self._on_function_output({"call_id": cid, "output": out if isinstance(out, str) else _content_text(out)}, ns,
                                         extra={"rollout_item": "custom_tool_call"})
                return
            ex = self.st["open_execs"].pop(cid, None) if isinstance(cid, str) else None
            text = _content_text(p.get("output"))
            size = len(text)
            if ex is not None:
                ex["output_provenance"] = {"source": self._src, "source_identity": self._src_identity}
                if not ex["actions"]:
                    self.st["execs_without_actions"] += 1
                failure = exec_failure(text)
                if failure is not None and not ex.get("failed_actions"):
                    self._exec_failure_call(cid, ex, failure, text, ns)
                # * Ce que le modele recoit de l'exec entier : taille livree, images, et coupe au milieu par Codex.
                out = p.get("output")
                cut = _EXEC_TRUNC_RE.search(text)
                ex["delivery"] = {"exec_delivered_chars": size,
                                  "exec_images": sum(1 for c in out if isinstance(c, dict) and c.get("type") == "input_image")
                                  if isinstance(out, list) else 0,
                                  "exec_truncated_tokens": int(cut.group(1)) if cut else None}
                self._image_fingerprints(ex, p.get("output"), ns)
                if self._consume(cid, size, "exec"):
                    self.st["done_execs"][cid] = ex
        elif pt == "function_call":
            self._on_function_call(p, ns)
        elif pt == "function_call_output":
            self._on_function_output(p, ns)
        elif pt == "message":
            role = p.get("role") if isinstance(p.get("role"), str) else "?"
            extra: dict[str, Any] = {"phase": p.get("phase"), "message_id": p.get("id")}
            if role == "user":
                # * Codex glisse dans des messages "user" du contexte qu'il injecte lui-meme (environnement, AGENTS.md) :
                #   seuls les blocs ecrits par l'utilisateur sont empreints ; les autres sont comptes a part.
                human, injected = split_injected(p.get("content"))
                text = "\n\n".join(human)
                extra.update({"injected_chars": sum(len(b) for b in injected), "injected_blocks": len(injected)})
            else:
                text = _content_text(p.get("content"))
            self._message(role, text, ns, ("message", p.get("id") or offset), extra)
            self._note_line_text(_content_text(p.get("content")), text)
        elif pt == "agent_message":
            text = _content_text(p.get("content"))
            trigger = self.st.pop("trigger_turn", None)
            self._message("agent", text, ns, ("agent_message", p.get("id") or offset),
                          {"message_id": p.get("id"), "author": str(p.get("author") or "")[:120] or None,
                           "recipient": str(p.get("recipient") or "")[:120] or None, "trigger_turn": trigger,
                           **received_payload(p.get("content"), self.fp)})
            self._note_line_text(text)
        elif pt == "reasoning":
            # * Un bloc par reponse du modele (50 058 fois sur 50 080 suivi de son releve de tokens) : rattache au releve
            #   de la reponse plutot qu'un evenement par bloc (100 000 blocs, +110 Mo pour des tailles seulement).
            summary = sum(len(str(x.get("text") if isinstance(x, dict) else x)) for x in p.get("summary") or [])
            enc = p.get("encrypted_content")
            self._acc_reasoning("line", summary, len(enc) if isinstance(enc, str) else 0)
        elif pt == "tool_search_call":
            args = p.get("arguments") if isinstance(p.get("arguments"), dict) else {}
            self._on_function_call({"call_id": p.get("call_id"), "name": "tool_search", "arguments": json.dumps(args)}, ns)
        elif pt == "tool_search_output":
            # * Groupes d'outils (espace de noms, description, outils) ajoutes au contexte : leur taille entiere compte.
            tools = p.get("tools") if isinstance(p.get("tools"), list) else []
            nested = sum(len(t.get("tools") or []) for t in tools if isinstance(t, dict) and isinstance(t.get("tools"), list))
            self._on_function_output({"call_id": p.get("call_id"), "output": json.dumps({"tools": tools}, ensure_ascii=False)}, ns,
                                     extra={"result_count": len(tools), "result_tools": nested})
            self._on_tool_inventory("deferred_tools", tools, ns)
        elif pt == "additional_tools":
            self._on_tool_inventory("tool_definitions", p.get("tools"), ns)
        elif pt in ("web_search_call", "image_generation_call"):
            # * Outils heberges par le fournisseur du modele : pas de ligne de sortie, resultat consomme dans la meme
            #   reponse ; statut dans l'element ("generating" pour une image rendue : pas un echec).
            pid = p.get("id") if isinstance(p.get("id"), str) else f"{pt}-{offset}"
            if pid in self.st.setdefault("item_call_ids", []):
                # * Meme appel que l'element (WebSearch, Extension image_gen) de meme identifiant, ecrit juste avant
                #   (32 fois sur 32 au 2026-09-19) : pas un second appel.
                self._dup(f"response_item {pt} (meme appel que l'element de meme identifiant)")
                return
            self._note_ids("hosted_ids", pid)
            self._note_inherited_call(pid)
            code = 1 if p.get("status") in ("failed", "incomplete", "cancelled") else 0
            if pt == "web_search_call":
                action = p.get("action") if isinstance(p.get("action"), dict) else {}
                self._tool_events(pid, "web_search", {k: action.get(k) for k in ("query", "queries", "url", "pattern")
                                                      if action.get(k) is not None},
                                  {"output": "", "exit_code": code}, ns, ns, None,
                                  {"rollout_item": pt, "item_status": p.get("status"),
                                   "web_action": action.get("type") if isinstance(action.get("type"), str) else None})
            else:
                res = p.get("result")
                self._tool_events(pid, "image_generation", {"revised_prompt": p.get("revised_prompt")},
                                  {"output": "", "exit_code": code}, ns, ns, None,
                                  {"rollout_item": pt, "item_status": p.get("status"),
                                   "image_chars": len(res) if isinstance(res, str) else None})
        elif pt not in ("custom_tool_call", "custom_tool_call_output", "function_call", "function_call_output", "message"):
            self._skip(f"response_item {pt}")

    def _image_fingerprints(self, ex: dict[str, Any], output: Any, ns: int | None) -> None:
        """Empreinte du contenu de chaque image vue, si l'exec rend exactement une image par vue (dans l'ordre)."""
        views = ex.get("images") or []
        if not views or not isinstance(output, list):
            return
        images = [c.get("image_url") for c in output if isinstance(c, dict) and c.get("type") == "input_image"]
        if len(images) != len(views) or not all(isinstance(u, str) for u in images):
            return     # ? association incertaine : pas d'empreinte plutot qu'une empreinte fausse
        for iid, url in zip(views, images):
            ev = S.empty_event()
            ev.update({"client": CLIENT_CODEX, "phase": S.PHASE_OBSERVATION, "session_id": self.session_id, "call_id": iid,
                       "hook_event_name": "rollout_image", "tool_name": "view_image",
                       "content_fingerprint": {"method": "hmac-sha256-image", "value": self.fp(url), "chars": len(url)}})
            self._finish(ev, ns, self._event_id("image", iid))

    def _message_meta(self, role: str, text: str, extra: dict[str, Any]) -> dict[str, Any]:
        sigs: list[str | None] = []
        # * Un contenu chiffre n'a ni paragraphes ni mots : sa signature de similarite ne dirait rien.
        with_sig = role in ("user", "agent_instruction", "agent") and not extra.get("encrypted")
        if with_sig and self._sig is None:
            self._sig = signature_params(self.key)
        paras, chars, sizes = paragraph_fingerprints(text, self.fp, self._sig if with_sig else None, sigs)
        meta = {"role": role, "chars": chars, "paragraphs": paras, "paragraph_chars": sizes, "turn_id": self.st.get("turn_id"),
                **{k: v for k, v in extra.items() if v is not None}}
        if with_sig and any(sigs):
            meta["paragraph_sigs"] = sigs
        if with_sig and is_json_object(text):
            meta["json_object"] = True
        if role == "assistant" and text:
            meta["declared"] = declared_intents(text)
        return meta

    def _message(self, role: str, text: str, ns: int | None, eid: tuple[Any, ...], extra: dict[str, Any]) -> None:
        self.st["messages"] += 1
        self._marker(S.PHASE_MESSAGE, ns, eid, self._message_meta(role, text, extra), "rollout:message")

    def _note_line_text(self, *texts: str) -> None:
        """Texte d'un message lu dans une ligne response_item. Un element AgentMessage/UserMessage de meme texte (ou dont
        le texte y est inclus) est le meme message, pas un second."""
        fps = self.st["recent_msg_fps"]
        for t in {_norm_ws(x) for x in texts if x}:
            if not t:
                continue
            fp = self.fp(t)[:16]
            fps.append(fp)
            self._recent_texts.append(t)
            for e in list(self.st["pending_items"]):
                if e["fp"] == fp:
                    how = "meme texte qu'une ligne response_item"
                elif self._pending_texts.get(e["fp"], "\x00") in t:
                    how = "texte inclus dans un message deja importe"
                else:
                    continue
                self.st["pending_items"].remove(e)
                self._pending_texts.pop(e["fp"], None)
                self._dup(f"element {e['type']} ({how})")
        del fps[:-20]
        del self._recent_texts[:-20]

    def _on_message_item(self, item: dict[str, Any], ty: str, ns: int | None) -> None:
        """Element AgentMessage/UserMessage : le plus souvent le meme message qu'une ligne response_item voisine
        (27 991 fois sur 29 705 au 2026-09-19, 3 lignes d'ecart au plus, avant ou apres). Sinon, seule trace du message
        (1 279 messages d'agent, dont 1 221 de sous-agents) : importe apres 10 lignes sans ligne de meme texte."""
        text = _content_text(item.get("content"))
        t = _norm_ws(text)
        if not t:
            self._dup(f"element {ty} vide")
            return
        fp = self.fp(t)[:16]
        if fp in self.st["recent_msg_fps"]:
            self._dup(f"element {ty} (meme texte qu'une ligne response_item)")
            return
        if any(t in r for r in self._recent_texts):
            self._dup(f"element {ty} (texte inclus dans un message deja importe)")
            return
        role = "assistant" if ty == "AgentMessage" else "user"
        extra: dict[str, Any] = {"message_id": item.get("id"), "phase": item.get("phase"), "origin": f"element {ty}"}
        body = text
        if role == "user":
            human, injected = split_injected(item.get("content"))
            body = "\n\n".join(human)
            extra.update({"injected_chars": sum(len(b) for b in injected), "injected_blocks": len(injected)})
        self.st["pending_items"].append({"fp": fp, "type": ty, "line": self.st.get("line_no", 0), "ns": ns, "id": item.get("id"),
                                         "src": dict(self._src or {}), "meta": self._message_meta(role, body, extra),
                                         **({"inherited": True} if self._inherited else {})})
        self._pending_texts[fp] = t

    def flush_items(self, force: bool = False) -> None:
        """Elements sans ligne de meme texte dans les 10 lignes qui suivent (ou fil inactif) : importes comme messages,
        rattaches a leur propre ligne source."""
        keep = []
        for e in self.st["pending_items"]:
            if not force and self.st.get("line_no", 0) - int(e.get("line") or 0) <= ITEM_MATCH_LINES:
                keep.append(e)
                continue
            saved, self._src = self._src, (e.get("src") or None)
            saved_inh, self._inherited = self._inherited, bool(e.get("inherited"))
            self.st["messages"] += 1
            ev = S.empty_event()
            ev.update({"client": CLIENT_CODEX, "phase": S.PHASE_MESSAGE, "session_id": self.session_id,
                       "turn_id": e["meta"].get("turn_id"), "model": self.st.get("model"), "cwd": self.st.get("cwd"),
                       "project_dir": self._project(), "hook_event_name": "rollout:message_item", "session_meta": e["meta"]})
            self._finish(ev, e.get("ns"), self._event_id(S.PHASE_MESSAGE, "item_message", e.get("id") or e["fp"]))
            self._src, self._inherited = saved, saved_inh
            self._pending_texts.pop(e["fp"], None)
        self.st["pending_items"] = keep

    def _acc_reasoning(self, kind: str, summary: int, other: int) -> None:
        """Raisonnement (tailles seulement) rattache au releve de tokens de la reponse qui suit : lignes response_item
        (resume, contenu chiffre) et elements Reasoning (resume, texte brut), comptes separement. Le raisonnement rejoue
        d'un parent (fil fourche) n'est pas celui de la reponse qui suit : il n'est pas rattache."""
        if self._inherited:
            return
        acc = self.st.get("reasoning_acc") or {}
        if kind == "line":
            acc["blocks"] = acc.get("blocks", 0) + 1
            acc["summary_chars"] = acc.get("summary_chars", 0) + summary
            acc["encrypted_chars"] = acc.get("encrypted_chars", 0) + other
        else:
            acc["item_blocks"] = acc.get("item_blocks", 0) + 1
            acc["item_summary_chars"] = acc.get("item_summary_chars", 0) + summary
            acc["item_raw_chars"] = acc.get("item_raw_chars", 0) + other
        lines = acc.setdefault("lines", [])
        if len(lines) < 20:
            lines.append(self.st.get("line_no"))
        else:
            acc["lines_more"] = acc.get("lines_more", 0) + 1
        self.st["reasoning_acc"] = acc

    def _reasoning_rest(self, ns: int | None, offset: int) -> None:
        """Fin de tour : raisonnement sans releve de tokens apres lui (tour interrompu, element ecrit apres le releve)."""
        acc = self.st.pop("reasoning_acc", None)
        if acc:
            self._activity(ns, ("reasoning_rest", offset), "reasoning", {**acc, "note": "sans releve de tokens apres lui dans le tour"})

    # ------------------------------------------------------------------ appels
    def _parent_exec(self) -> str | None:
        opened = list(self.st["open_execs"])
        return opened[-1] if opened else None

    def _note_ids(self, key: str, iid: str) -> None:
        ids = self.st.setdefault(key, [])
        ids.append(iid)
        del ids[:-50]

    def _add_action(self, parent: str, iid: str, size: int) -> None:
        """Action imbriquee d'un exec ouvert ; une action en echec (ou interrompue) porte l'echec de l'exec."""
        ex = self.st["open_execs"][parent]
        ex["actions"].append([iid, size])
        end = self._last_end
        if end is not None and end.get("call_id") == iid and end.get("status") in (S.STATUS_ERROR, S.STATUS_INTERRUPTED):
            ex["failed_actions"] = _as_int(ex.get("failed_actions")) + 1

    def _on_tool_item(self, item: dict[str, Any], p: dict[str, Any], ns: int | None) -> None:
        iid = item.get("id")
        if not isinstance(iid, str):
            return
        self._last_end = None
        self._note_inherited_call(iid)
        start_ns = _ms_to_ns(p.get("started_at_ms")) or ns
        end_ns = _ms_to_ns(p.get("completed_at_ms")) or ns
        ty = item.get("type")
        if iid in self.st.setdefault("hosted_ids", []):
            self._dup(f"element {ty} (meme appel que la ligne response_item de meme identifiant)")
            return
        if ty == "WebSearch" and (iid in self.st["open_calls"] or iid in self.st.setdefault("fn_closed", [])):
            # * Fonction `web.run` (210 fois sur 210, element avant ou apres sa sortie) : la fonction donne le debut, la
            #   fin et le statut ; l'element la complete (action, nombre de resultats) sans rien changer d'autre.
            action = item.get("action") if isinstance(item.get("action"), dict) else {}
            ev = S.empty_event()
            ev.update({"client": CLIENT_CODEX, "phase": S.PHASE_OBSERVATION, "session_id": self.session_id, "call_id": iid,
                       "hook_event_name": "rollout_web", "tool_name": "web_search"})
            ev["evidence"].update({"web_action": action.get("type") if isinstance(action.get("type"), str) else None,
                                   "web_results": len(item["results"]) if isinstance(item.get("results"), list) else None})
            self._finish(ev, end_ns, self._event_id("web", iid))
            return
        self._note_ids("item_call_ids", iid)
        # * Un appel de fonction MCP (ex. mcp__cua_repl.js) produit AUSSI un item McpToolCall de meme identifiant :
        #   un seul appel. Son debut vient de function_call ; sa fin vient de l'item (statut et duree), la sortie
        #   de la fonction ne sert plus qu'a la consommation des tokens.
        fn = self.st["open_calls"].get(iid)
        if fn is not None:
            fn["item_end"] = True
        elif iid in self.st.setdefault("fn_closed", []):
            return
        parent = None if fn is not None else self._parent_exec()
        evidence: dict[str, Any] = {"rollout_item": ty, "exec_call_id": parent, "item_status": item.get("status"),
                                   "call_identity_basis": "matching_function_call_id" if fn is not None else
                                   "last_open_exec_in_log" if parent is not None else "standalone_item_id"}
        cwd = clean_path(item.get("cwd"))
        dur = _duration_ms(item.get("duration"))
        size = 0
        if ty == "CommandExecution":
            cmd = item.get("command")
            script = cmd[-1] if isinstance(cmd, list) and cmd else cmd
            output = item.get("aggregated_output") if isinstance(item.get("aggregated_output"), str) else ""
            resp: dict[str, Any] = {"output": output}
            code = item.get("exit_code")
            if isinstance(code, int) and not isinstance(code, bool):
                resp["exit_code"] = code
            elif item.get("status") in ("failed", "declined"):
                resp["exit_code"] = 1
            if dur is not None:
                resp["duration_ms"] = dur
            if isinstance(cmd, list) and cmd:
                evidence["shell"] = os.path.basename(str(cmd[0]))[:40]
            # * Partage des tokens au prorata de ce qui est RENDU (sortie coupee par Codex), pas de la sortie brute :
            #   828 Ko bruts coupes a 40 000 caracteres pesaient 20 fois trop face aux autres actions du meme exec.
            delivered, original_tokens = command_delivery(item)
            size = delivered if delivered is not None else len(output)
            if delivered is not None:
                evidence["delivered_chars"] = delivered
            if original_tokens is not None:
                evidence["original_token_count"] = original_tokens
            end_ev = self._tool_events(iid, "Bash", {"command": script if isinstance(script, str) else None, "workdir": cwd},
                                       resp, start_ns, end_ns, cwd, evidence, with_start=fn is None)
            if end_ev is not None and delivered is not None:
                # ! Hors de `resp` : l'empreinte du resultat reste celle des imports precedents.
                end_ev["output_truncated"] = original_tokens is not None
        elif ty == "McpToolCall":
            server, tool = str(item.get("server") or "?"), str(item.get("tool") or "?")
            result = item.get("result")
            resp = dict(result) if isinstance(result, dict) else {}
            if item.get("status") == "failed" and "isError" not in resp:
                resp["isError"] = True
                err = item.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    resp.setdefault("content", [{"type": "text", "text": err["message"]}])
            if dur is not None:
                resp["duration_ms"] = dur
            evidence["read_only_hint"] = item.get("readOnlyHint")
            # * Origine du serveur quand Codex la donne (greffon, connecteur, application) : des identifiants, pas du contenu.
            evidence.update({dst: item[src][:120] for src, dst in _MCP_ORIGIN_KEYS if isinstance(item.get(src), str) and item[src]})
            text_chars, images = mcp_delivery(resp.get("content"))
            if images:
                # * Une image n'entre pas dans le contexte au poids de son encodage : poids nominal, texte a part.
                evidence["image_parts"], evidence["text_chars"] = images, text_chars
                size = text_chars + images * IMAGE_WEIGHT_CHARS
            else:
                size = len(json.dumps(resp.get("content"), ensure_ascii=False)) if resp.get("content") is not None else 0
            self._tool_events(iid, f"mcp__{server}__{tool}", item.get("arguments"), resp, start_ns, end_ns, cwd, evidence, with_start=fn is None)
        elif ty == "FileChange":
            changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
            headers = []
            diffs = []
            kinds: dict[str, int] = {}
            for path, ch in list(changes.items())[:50]:
                kind = (ch or {}).get("type") if isinstance(ch, dict) else None
                kinds[str(kind)] = kinds.get(str(kind), 0) + 1
                verb = {"add": "Add", "delete": "Delete"}.get(str(kind), "Update")
                headers.append(f"*** {verb} File: {clean_path(path)}")
                if isinstance(ch, dict) and isinstance(ch.get("unified_diff"), str):
                    diffs.append(ch["unified_diff"])
            patch = "*** Begin Patch\n" + "\n".join(headers) + "\n*** End Patch"
            resp = {"output": "", "exit_code": 0 if item.get("status") in ("completed", None) else 1}
            evidence["change_kinds"] = kinds
            self._tool_events(iid, "apply_patch", {"input": patch}, resp, start_ns, end_ns, cwd, evidence, with_start=fn is None,
                              synthetic=True)
            # * Taille et empreinte des diffs reels, pas de l'en-tete synthetique ci-dessus.
            diff_text = "\n".join(diffs)
            for ev in self.events[-2:]:
                if ev.get("call_id") == iid and isinstance(ev.get("params"), dict):
                    ev["params"]["patch_chars"] = len(diff_text)
                    ev["params"]["patch_fp"] = self.fp(diff_text)[:10] if diff_text else None
        elif ty == "ImageView":
            resp = {"output": "", "exit_code": 0}
            size = IMAGE_WEIGHT_CHARS
            self._tool_events(iid, "view_image", {"path": clean_path(item.get("path"))}, resp, start_ns, end_ns, cwd, evidence,
                              with_start=fn is None, synthetic=True)
            if parent is not None and parent in self.st["open_execs"]:
                self.st["open_execs"][parent].setdefault("images", []).append(iid)
        elif ty == "WebSearch":
            # * Recherche web (element) : requete, action (search, open_page, find_in_page, other) et resultats quand
            #   Codex les ecrit (436 fois sur 515).
            action = item.get("action") if isinstance(item.get("action"), dict) else {}
            results = item.get("results")
            resp = {"output": json.dumps(results, ensure_ascii=False) if results is not None else "", "exit_code": 0}
            evidence["web_action"] = action.get("type") if isinstance(action.get("type"), str) else None
            size = len(resp["output"])
            self._tool_events(iid, "web_search", {"query": item.get("query"), **{k: action.get(k) for k in ("queries", "url", "pattern")
                                                                                if action.get(k) is not None}},
                              resp, start_ns, end_ns, cwd, evidence, with_start=fn is None)
        elif ty == "FunctionCallOutput":
            # * Fonction de l'application Codex (codex_app : send_message_to_thread, automation_update, create_thread)
            #   sans ligne function_call : l'element ne porte que sa sortie, pas ses arguments.
            ns_name, name = item.get("namespace"), str(item.get("name") or "?")
            tool = ((f"{ns_name}__{name}" if str(ns_name).startswith("mcp__") else f"{ns_name}.{name}") if ns_name else name)
            out = item.get("output")
            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            err, _j = _function_error(text, tool)
            resp_f: dict[str, Any] = {"output": text, "success": err is None}
            if err is not None:
                resp_f["error"] = err
            evidence["status_basis"] = "function output (no exit status): error text or none"
            size = len(text)
            self._tool_events(iid, tool, None, resp_f, start_ns, end_ns, cwd, evidence, with_start=fn is None)
        elif ty == "Extension":
            kind = str(item.get("kind") or "extension")
            action = item.get("action") if isinstance(item.get("action"), dict) else {}
            tool = "web_search" if kind.startswith("web.") else kind
            results = item.get("results")
            resp = {"output": json.dumps(results, ensure_ascii=False) if results is not None else "", "exit_code": 0}
            evidence["extension_action"] = action.get("type") if isinstance(action.get("type"), str) else None
            size = len(resp["output"])
            self._tool_events(iid, tool, {"query": item.get("query")}, resp, start_ns, end_ns, cwd, evidence, with_start=fn is None)
        if fn is not None:
            return     # * consommation comptee a la sortie de la fonction
        if parent is not None and parent in self.st["open_execs"]:
            self._add_action(parent, iid, size)
        elif parent is None:
            # * Action sans exec ouvert (fin differee d'un processus, appel direct) : consommee avec la reponse suivante.
            self._consume(iid, size, "item")

    def _on_collab_item(self, item: dict[str, Any], p: dict[str, Any], ns: int | None) -> None:
        """Element CollabAgentToolCall : 818 fois sur 831, meme identifiant qu'un appel de fonction de collaboration deja
        importe ; il le complete (destinataires, statut). Sinon, appel de collaboration fait depuis un script."""
        iid = item.get("id")
        if not isinstance(iid, str):
            self._skip("element CollabAgentToolCall sans identifiant")
            return
        self._note_inherited_call(iid)
        receivers = [str(x) for x in (item.get("receiver_thread_ids") or [])][:20]
        known = iid in self.st["open_calls"] or iid in self.st.setdefault("fn_closed", [])
        if known:
            ev = S.empty_event()
            ev.update({"client": CLIENT_CODEX, "phase": S.PHASE_OBSERVATION, "session_id": self.session_id, "call_id": iid,
                       "hook_event_name": "rollout_collab", "tool_name": f"collaboration.{item.get('tool')}"})
            ev["evidence"].update({"collab_receivers": receivers, "collab_status": str(item.get("status") or "")[:40] or None,
                                   "collab_sender": item.get("sender_thread_id")})
            self._finish(ev, ns, self._event_id("collab", iid))
            return
        parent = self._parent_exec()
        tool = f"collaboration.{item.get('tool')}"
        resp = {"output": json.dumps({"status": item.get("status"), "receivers": receivers}),
                "success": item.get("status") in (None, "completed")}
        tin = {"receiver_thread_ids": receivers, **{k: item.get(k) for k in ("model", "reasoning_effort", "prompt")
                                                    if isinstance(item.get(k), str)}}
        self._last_end = None
        self._tool_events(iid, tool, tin, resp, ns, ns, None,
                          {"rollout_item": "CollabAgentToolCall", "exec_call_id": parent, "collab_receivers": receivers,
                           "collab_sender": item.get("sender_thread_id"), "collab_status": str(item.get("status") or "")[:40] or None})
        if isinstance(item.get("prompt"), str) and item["prompt"].strip():
            self._message("agent_instruction", item["prompt"], ns, ("instruction", iid, "prompt"),
                          {"message_id": iid, "tool": tool, "target": ",".join(receivers)[:120] or None,
                           **payload_facts(item["prompt"], self.fp)})
        if parent is not None and parent in self.st["open_execs"]:
            self._add_action(parent, iid, len(resp["output"]))
        elif parent is None:
            self._consume(iid, len(resp["output"]), "item")

    def _on_function_call(self, p: dict[str, Any], ns: int | None) -> None:
        cid = p.get("call_id")
        if not isinstance(cid, str):
            return
        name = p.get("name") if isinstance(p.get("name"), str) else "?"
        ns_name = p.get("namespace") if isinstance(p.get("namespace"), str) else None
        tool = (f"{ns_name}__{name}" if ns_name.startswith("mcp__") else f"{ns_name}.{name}") if ns_name else name
        try:
            args = json.loads(p.get("arguments") or "{}")
        except (ValueError, TypeError):
            args = {"_raw_chars": len(str(p.get("arguments") or ""))}
        self._args_cache[cid] = args
        self.st["open_calls"][cid] = {"tool": tool, "emitter": None}
        self._note_inherited_call(cid)
        if not self._inherited:
            self.st["pending_emit"].append(cid)
        self._tool_events(cid, tool, args, _NO_END, ns, None, None, {})
        if isinstance(args, dict):
            for k in MESSAGE_ARGS:
                if isinstance(args.get(k), str) and args[k].strip():
                    self._message("agent_instruction", args[k], ns, ("instruction", cid, k),
                                  {"message_id": cid, "tool": tool, "target": str(args.get("target") or args.get("task_name") or "")[:120] or None,
                                   **payload_facts(args[k], self.fp)})
                    break

    def _on_function_output(self, p: dict[str, Any], ns: int | None, extra: dict[str, Any] | None = None) -> None:
        cid = p.get("call_id")
        if not isinstance(cid, str):
            return
        info = self.st["open_calls"].pop(cid, None) or {"tool": "?"}
        closed = self.st.setdefault("fn_closed", [])
        closed.append(cid)
        del closed[:-50]
        output = p.get("output")
        text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        self._consume(cid, len(text), "fn")
        self.st["output_provenance"][cid] = {"source": self._src, "source_identity": self._src_identity}
        if info.get("item_end"):
            return     # * fin deja donnee par l'item MCP de meme identifiant (statut, duree)
        # * Fonctions de collaboration et d'attente : sortie vide ou JSON, aucun code de sortie. Sans indice
        #   d'erreur, l'appel a abouti ; un texte d'erreur court (agent inconnu, cible invalide) en est un.
        err, j = _function_error(text, info["tool"])
        meta = j.get("metadata") if isinstance(j, dict) and isinstance(j.get("metadata"), dict) else {}
        code = meta.get("exit_code")
        evidence: dict[str, Any]
        resp: dict[str, Any]
        if isinstance(code, int) and not isinstance(code, bool) and info["tool"] != "wait":
            # * Ancien format (rollouts de 2025 : fonction `shell`, `apply_patch` personnalise) : la sortie est
            #   {"output": ..., "metadata": {"exit_code": N, "duration_seconds": x}}. Le code de sortie decide du statut
            #   et la duree vient du client ; l'appel et sa sortie y portent le meme horodatage (duree reconstruite nulle).
            resp = {"output": j["output"] if isinstance(j.get("output"), str) else text, "exit_code": code}
            secs = meta.get("duration_seconds")
            if isinstance(secs, (int, float)) and not isinstance(secs, bool) and math.isfinite(secs) and secs >= 0:
                resp["duration_ms"] = int(round(secs * 1000))
            evidence = {"rollout_item": "function_call", "status_basis": "function output metadata.exit_code"}
        else:
            resp = {"output": text, "success": err is None}
            if err is not None:
                resp["error"] = err
            evidence = {"rollout_item": "function_call", "status_basis": "function output (no exit status): error text or none"}
        if isinstance(j, dict) and j.get("timed_out") is True:
            evidence["timed_out"] = True   # * attente arrivee a echeance : normal, pas un echec
        evidence.update(extra or {})
        self._tool_events(cid, info["tool"], self._args_cache.pop(cid, None), resp, None, ns, None, evidence, with_start=False)

    def _exec_failure_call(self, cid: str, ex: dict[str, Any], failure: tuple[str, str], text: str, ns: int | None) -> None:
        """Exec en echec ou interrompu dont aucune action imbriquee ne porte l'echec : un appel `exec` (debut a sa ligne
        d'appel, fin a sa sortie, statut lu en tete de la sortie : `status_basis` = `exec_output`). Sans lui, l'echec
        n'apparaissait nulle part (appels, erreurs, detecteurs). Un exec qui aboutit, ou dont une action porte l'echec,
        reste un conteneur : ses actions sont les appels, rien n'est compte deux fois."""
        status, outcome = failure
        resp: dict[str, Any] = {"output": text}
        if status == S.STATUS_INTERRUPTED:
            resp["interrupted"] = True
        else:
            max_err = _as_int(self.cfg.get("max_error_chars"), 400) or 400
            resp.update(success=False, error=text.strip()[-max_err:])    # * la fin de la sortie porte le diagnostic
        # * Entree : l'empreinte du script seulement (sa taille va dans l'evidence ; un parametre non autorise y serait
        #   remplace par une empreinte).
        tin = {"script_fp": ex["script_fp"]} if ex.get("script_fp") else {}
        saved = self._src, self._src_identity
        self._src, self._src_identity = ex.get("source"), ex.get("source_identity")     # * debut : ligne de l'appel
        try:
            self._tool_events(cid, "exec", tin, _NO_END, ex.get("start_ns"), None, None, {})
        finally:
            self._src, self._src_identity = saved
        self._tool_events(cid, "exec", tin, resp, None, ns, None,
                          {"rollout_item": "custom_tool_call", "status_basis": "exec_output", "exec_outcome": outcome,
                           "exec_actions": len(ex.get("actions") or []), "exec_script_chars": ex.get("script_chars")},
                          with_start=False)
        ex["failure_call"] = True

    # ------------------------------------------------------------------ tokens
    def _on_token_count(self, p: dict[str, Any], ns: int | None) -> None:
        """Releve `token_count` : seule mesure des tokens dans les anciens rollouts (juin a aout). Quand le fil a des
        `token_usage_record` (qui viennent toujours en premier : 189 fichiers sur 189), c'est la meme mesure : doublon.
        Un releve dont le cumul n'a pas bouge (quota seulement) n'est pas une reponse nouvelle. Le quota du compte
        est lu sur chaque releve, doublon ou non (`_on_quota`)."""
        info = p.get("info") if isinstance(p.get("info"), dict) else {}
        self._on_quota(p.get("rate_limits"), ns)
        if not isinstance(info.get("last_token_usage"), dict):
            self._dup("token_count sans usage (quota seulement)")
            return
        if self._inherited:
            self.st["inherited"]["usage_records"] += 1
            return
        if self.st.get("record_seen"):
            self._dup("token_count (meme mesure que token_usage_record)")
            return
        total = _usage_numbers(info.get("total_token_usage"))
        key = [total[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens")]
        if key == self.st.get("tc_last_total"):
            self._dup("token_count repete (cumul inchange)")
            return
        self.st["tc_last_total"] = key
        self.st["usage_format"] = "token_count"
        self._on_usage({"usage": info.get("last_token_usage"), "response_id": self._rank_id("tc", self.st["responses"])}, ns,
                       fmt="token_count")

    def _on_quota(self, limits: Any, ns: int | None) -> None:
        """Quota du compte ecrit par Codex a chaque reponse (`rate_limits.primary`) : un marqueur quand le pourcentage
        consomme change d'au moins un point. Des nombres seulement ; c'est la contrainte reelle d'un forfait (constate
        le 2026-09-21 : une session de 12 h 27 a porte le quota hebdomadaire de 19 a 100 %, puis Codex l'a coupee)."""
        primary = limits.get("primary") if isinstance(limits, dict) else None
        used = primary.get("used_percent") if isinstance(primary, dict) else None
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            return
        if self.st.get("quota_used") is not None and abs(used - self.st["quota_used"]) < 1:
            return
        self.st["quota_used"] = used
        self._activity(ns, ("quota", int(used), primary.get("resets_at")), "quota",
                       {"used_percent": used, "window_minutes": primary.get("window_minutes"),
                        "resets_at": primary.get("resets_at"), "limit_id": str(limits.get("limit_id") or "")[:40] or None})

    def _on_usage(self, p: dict[str, Any], ns: int | None, fmt: str = "token_usage_record") -> None:
        if self._inherited:
            # * Releve rejoue de l'historique du parent : mesure d'une reponse du parent, deja comptee dans son fil.
            self.st["inherited"]["usage_records"] += 1
            return
        if fmt == "token_usage_record":
            self.st["record_seen"] = True
            if self.st.get("usage_format") == "token_count":
                # ! Releves token_count comptes avant le premier token_usage_record : jamais vu (189 fichiers sur 189
                #   commencent par un token_usage_record) ; le total du fil est marque "mixte" pour verification.
                self.st["usage_format"] = "mixte"
        u = _usage_numbers(p.get("usage"))
        rid = p.get("response_id") if isinstance(p.get("response_id"), str) else self._rank_id("resp", self.st["responses"])
        response_ref = {"response_id": rid, "source": self._src, "source_identity": self._src_identity,
                        "id_origin": "source_field" if (self._src_identity or {}).get("response_id") == rid else "generated"}
        idx = self.st["responses"]
        self.st["responses"] += 1
        # * Rang dans le FIL : une page continue la numerotation de sa base (`index_base`, `_page_seed`).
        gidx = idx + _as_int(self.st.get("index_base"))
        self.st["last_input"] = u["input_tokens"]
        # * Une ligne par reponse du modele : entree (dont cache), sortie, fenetre de contexte. Chaque reponse relit
        #   tout le contexte : c'est ce qui permet d'attribuer ce cout aux sorties d'outils qui y resident.
        rev = S.empty_event()
        rev.update({"client": CLIENT_CODEX, "phase": S.PHASE_USAGE, "session_id": self.session_id, "turn_id": self.st.get("turn_id"),
                    "hook_event_name": "rollout_response_usage", "model": self.st.get("model"),
                    "usage": {"scope": "response", "source": SOURCE, "thread_id": self.meta.get("thread_id"), "agent_id": self.agent_id,
                              "format": fmt, "index": gidx, "response_id": rid, "window": self.st.get("window", 0),
                              "consumed_outputs": len(self.st["to_consume"]), "emitted_calls": len(self.st["pending_emit"]),
                              **{k: u[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")},
                              # * contrat C1 : ecriture en cache quand Codex la donne (codex-cli 0.16x), sinon None
                              "cache_write_input_tokens": _raw_int(p.get("usage"), "cache_write_input_tokens")}})
        reasoning = self.st.pop("reasoning_acc", None)
        if reasoning:
            rev["usage"]["reasoning"] = reasoning
        self._finish(rev, ns, self._event_id("response-usage", idx, rid))
        for k, v in u.items():
            self.st["totals"][k] = self.st["totals"].get(k, 0) + v
        # * Consommation : l'entree non mise en cache de cette reponse contient les sorties apparues depuis la
        #   precedente ; elle est partagee entre elles au prorata de leur taille (au moins 1).
        uncached = max(0, u["input_tokens"] - u["cached_input_tokens"])
        consumed = self.st["to_consume"]
        shares = split_exact(uncached, [max(1, int(size)) for _, size, _ in consumed])
        for (cid, _size, kind), share in zip(consumed, shares):
            if kind == "exec":
                # * Un exec n'est pas un appel AgentWatch : sa part (entree consommee, sortie emettrice) est repartie
                #   sur ses actions imbriquees au prorata de la taille de leurs sorties. Exception : un exec en echec sans
                #   action (`_exec_failure_call`) est lui-meme un appel.
                ex = self.st["done_execs"].pop(cid, None) or {"actions": [], "emitter": None, "out_tokens": None}
                acts = ex.get("actions") or []
                alone = not acts and bool(ex.get("failure_call"))
                if alone:
                    acts = [[cid, _size]]     # * exec en echec sans action : l'appel `exec` lui-meme recoit sa part
                aw = [max(1, int(s)) for _, s in acts]
                out_tok = ex.get("out_tokens")
                in_parts = split_exact(share, aw)
                out_parts = split_exact(out_tok, aw) if isinstance(out_tok, int) else [None] * len(acts)
                for (iid, _s), a_in, a_out in zip(acts, in_parts, out_parts):
                    self._usage_obs(iid, a_in, a_out, ex.get("emitter"), rid, gidx, ns, len(acts), ex.get("in_tokens"),
                                    ex.get("delivery"), {"operation_to_emitter": "custom_tool_call_id" if alone else
                                    "last_open_exec_in_log", "parent_call_id": None if alone else cid,
                                    "parent_source": ex.get("source"),
                                    "parent_source_identity": ex.get("source_identity"),
                                    "emitter": ex.get("emitter_provenance"), "consumer": response_ref,
                                    "output": ex.get("output_provenance")})
            else:
                self._usage_obs(cid, share, self.st["emit_tokens"].pop(cid, None), self.st["emitters"].pop(cid, None),
                                rid, gidx, ns, 1, self.st.setdefault("emit_input", {}).pop(cid, None),
                                correlation={"operation_to_emitter": "function_call_id" if kind == "fn" else "unlinked_item",
                                             "emitter": self.st["emit_provenance"].pop(cid, None), "consumer": response_ref,
                                             "output": self.st["output_provenance"].pop(cid, None)})
        self.st["to_consume"] = []
        # * Emission : la sortie de cette reponse est l'appel qu'elle vient d'emettre (un appel par reponse observe).
        pend = self.st["pending_emit"]
        for cid in pend:
            if cid in self.st["open_execs"]:
                self.st["open_execs"][cid]["emitter"] = rid
                self.st["open_execs"][cid]["out_tokens"] = u["output_tokens"] // max(1, len(pend))
                self.st["open_execs"][cid]["in_tokens"] = [u["input_tokens"], u["cached_input_tokens"]]
                self.st["open_execs"][cid]["emitter_provenance"] = response_ref
            else:
                self.st["emitters"][cid] = rid
                self.st["emit_tokens"][cid] = u["output_tokens"] // max(1, len(pend))
                self.st.setdefault("emit_input", {})[cid] = [u["input_tokens"], u["cached_input_tokens"]]
                self.st["emit_provenance"][cid] = response_ref
        self.st["pending_emit"] = []

    def _usage_obs(self, call_id: str, uncached: int, out_tok: int | None, emitter: str | None, consumer: str, idx: int,
                   ns: int | None, siblings: int, emit_in: list[int] | None = None,
                   delivery: dict[str, Any] | None = None, correlation: dict[str, Any] | None = None) -> None:
        emit_in = emit_in if isinstance(emit_in, list) and len(emit_in) == 2 else [None, None]
        ev = S.empty_event()
        if isinstance(delivery, dict):
            # * Faits de l'exec entier (partages par ses actions) : a lire une fois par `exec_call_id`.
            ev["evidence"].update({k: v for k, v in delivery.items() if v is not None})
        if correlation is not None:
            ev["evidence"]["allocation_correlation"] = {**correlation,
                "emission_rule": "pending_calls_at_usage_record", "consumption_rule": "outputs_since_previous_usage_record",
                "semantics": "rule_based_allocation_not_tool_marginal_cost"}
        ev.update({"client": CLIENT_CODEX, "phase": S.PHASE_OBSERVATION, "session_id": self.session_id, "call_id": call_id,
                   "hook_event_name": "rollout_usage", "model": self.st.get("model"),
                   "usage": {"scope": "call", "source": SOURCE, "uncached_input_tokens": uncached, "output_tokens": out_tok,
                             "emitter_request_id": emitter, "consumer_request_id": consumer, "consumer_index": idx,
                             "window": self.st.get("window", 0), "siblings": siblings,
                             # * Entree totale de la reponse EMETTRICE (non partagee, dont cache) : le contexte relu pour
                             #   decider cet appel. A compter une fois par reponse (emitter_request_id).
                             "emitter_input_tokens": emit_in[0], "emitter_cached_input_tokens": emit_in[1],
                             "method": ("part de l'entree non mise en cache de la reponse qui a consomme la sortie (prorata des tailles) "
                                        "+ part de la sortie de la reponse emettrice (appels de haut niveau)")}})
        self._finish(ev, ns, self._event_id("usage", call_id, consumer))

    def session_usage_event(self) -> None:
        self._src = None     # * total du fil : aucune ligne source unique
        self._src_identity = None
        t = dict(self.st["totals"])
        if not self.st["responses"]:
            return
        ev = S.empty_event()
        ev.update({"client": CLIENT_CODEX, "phase": S.PHASE_USAGE, "session_id": self.session_id, "hook_event_name": "rollout_usage",
                   "model": self.st.get("model"),
                   "usage": {"scope": "thread", "source": SOURCE, "thread_id": self.meta.get("thread_id"), "agent_id": self.agent_id,
                             "format": self.st.get("usage_format") or "token_usage_record",
                             "requests": self.st["responses"], "windows": self.st.get("window", 0) + 1,
                             "messages": self.st.get("messages", 0), "execs_without_actions": self.st.get("execs_without_actions", 0),
                             **t}})
        if self._page:
            # * Total de CE fichier seulement : celui du fil entier vient de ses releves par reponse, toutes pages comprises.
            ev["usage"]["page_id"] = self._page
        if self.st.get("inherited"):
            ev["usage"]["inherited"] = dict(self.st["inherited"])     # * lignes rejouees du parent, hors totaux
        eid = self._event_id("thread-usage", self.st["responses"], t.get("total_tokens"), self.st.get("messages", 0))
        if eid == self.st.get("usage_eid"):
            return      # * rien de nouveau depuis le dernier releve : pas de doublon
        self.st["usage_eid"] = eid
        self._finish(ev, self.st.get("activity_ns"), eid)


_NO_END = object()
_FN_ERROR_RE = re.compile(r"(?i)\b(?:error|erreur|failed|echec|unknown agent|no such agent|not found|invalid|refused|denied)\b")
ITEM_MATCH_LINES = 10          # * element et ligne de meme texte : 3 lignes d'ecart au plus (27 991 paires, 2026-09-19)
ITEM_IDLE_NS = 600_000_000_000  # * fil sans ligne nouvelle depuis 10 min : un element encore en attente n'aura pas de double
REPLAY_GAP_NS = 50_000_000      # * fil fourche sans ordinal : bloc rejoue = lignes a moins de 50 ms (constate : 102 en 4 ms)
_MCP_ORIGIN_KEYS = (("pluginId", "plugin_id"), ("connectorId", "connector_id"), ("appName", "app_name"))


def _raw_int(usage: Any, key: str) -> int | None:
    """Nombre ecrit tel quel par Codex dans un releve d'usage ; None s'il n'y figure pas (jamais un zero suppose)."""
    v = usage.get(key) if isinstance(usage, dict) else None
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


# * Echec d'un `exec` entier, lu en tete de sa sortie. Constate le 2026-12-11 sur 251 rollouts (17 512 execs) : "Script
#   failed" 151 fois (104 sans action imbriquee), "code-mode host is disabled" 70 fois (aucune action), "aborted by user
#   after N s" 4 fois. "Script running with cell ID N" (exec rendu avant sa fin, suivi par `wait`) n'est pas un echec.
_EXEC_FAILURES = ((re.compile(r"\AScript failed\b"), S.STATUS_ERROR, "script_failed"),
                  (re.compile(r"\Acode-mode host is disabled\b"), S.STATUS_ERROR, "code_mode_disabled"),
                  (re.compile(r"\A(?:Script aborted|aborted by user)\b"), S.STATUS_INTERRUPTED, "aborted"))


def exec_failure(text: str) -> tuple[str, str] | None:
    """(statut, issue) d'un exec en echec ou interrompu d'apres la tete de sa sortie ; None sinon."""
    head = text.lstrip()[:80]
    for rx, status, outcome in _EXEC_FAILURES:
        if rx.match(head):
            return status, outcome
    return None


def _function_error(text: str, tool: str) -> tuple[str | None, Any]:
    """(erreur, objet JSON) d'une sortie de fonction sans code de sortie : champ `error` d'un objet JSON, sinon texte
    d'erreur court. `wait` rend la sortie d'une cellule exec encore en cours : un mot d'erreur y vient de la commande
    attendue, pas de l'attente ; son statut reste celui de l'attente (aboutie)."""
    try:
        j = json.loads(text) if text.lstrip().startswith("{") else None
    except ValueError:
        j = None
    if isinstance(j, dict) and isinstance(j.get("error"), str):
        return j["error"], j
    if j is None and tool != "wait" and _FN_ERROR_RE.search(text[:300]):
        return text, j
    return None, j


# --------------------------------------------------------------------------- import
def state_path(home: str) -> str:
    return os.path.join(home, STATE_DIRNAME, STATE_FILENAME)


# * Etat garde en memoire par le collecteur continu entre deux passages (`import_changed_rollouts(reuse_state=True)`) :
#   relu seulement si le fichier a change sur disque (date, taille, inode) depuis. A pleine echelle (251 rollouts
#   suivis, 1 Mo de JSON), la relecture coutait 25 a 40 ms a chaque passage, meme sans rien a lire.
_KEPT_STATE: dict[str, tuple[tuple[int, int, int] | None, dict[str, Any]]] = {}


def _state_stamp(home: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(longpath(state_path(home)))
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size, st.st_ino


def load_state(home: str, reuse: bool = False) -> dict[str, Any]:
    """Etat de l'import. `reuse` : l'etat garde par `keep_state` s'il n'a pas change sur disque depuis ; il est retire
    de la memoire (un passage interrompu par une exception ne laisse pas un etat a moitie modifie)."""
    if reuse:
        kept = _KEPT_STATE.pop(home, None)
        if kept is not None and kept[0] is not None and kept[0] == _state_stamp(home):
            return kept[1]
    try:
        with open(longpath(state_path(home)), encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def keep_state(home: str, state: dict[str, Any]) -> None:
    """Garde `state`, identique au fichier sur disque, pour le prochain `load_state(home, reuse=True)`."""
    _KEPT_STATE[home] = (_state_stamp(home), state)


def save_state(home: str, state: dict[str, Any]) -> None:
    os.makedirs(longpath(os.path.join(home, STATE_DIRNAME)), exist_ok=True)
    atomic_write_json(state_path(home), state)
    from agentwatch.collector import reimport as RI
    RI.note(home, CLIENT_CODEX, RI.codex_readers(state))     # * sessions lues par un lecteur anterieur (`sessions`)


def import_rollout(store: EventStore, cfg: dict[str, Any], key: bytes, path: str, prev: dict[str, Any] | None,
                   max_bytes: int = 0) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Lit les lignes completes nouvelles d'un rollout (`.jsonl` ou `.jsonl.zst`). Retourne (nouvel etat, evenements,
    resume). Un fichier dont la signature (taille, date) n'a pas change depuis sa derniere lecture complete n'est pas
    ouvert. Leve ZstdUnavailable pour un `.jsonl.zst` illisible ici."""
    summary: dict[str, Any] = {"path": path, "bytes": 0, "lines": 0, "events": 0, "reset": False}
    try:
        sig = RIO.signature(path)
    except OSError as exc:
        summary["error"] = f"{type(exc).__name__}: {exc}"
        return prev or {}, [], summary
    state = dict(prev or {})
    state.pop("reimport", None)          # * marque de relecture (`reimport`) : l'etat repart de l'octet 0
    state.pop("prev", None)
    complete = True
    if state.get("sig") and list(state["sig"]) == sig:
        reader = RolloutReader(path, store, cfg, key, state)
    else:
        try:
            reader = _read_new_lines(store, cfg, key, path, state, max_bytes, summary, sig)
        except RIO.ZstdCorrupt as exc:
            # * Endommage avant l'octet deja lu (reouverture) : rien de nouveau, signature gardee (pas d'echec a chaque
            #   passage) ; relu seulement si le fichier change.
            state.update(sig=sig, damaged={"error": str(exc)[:300], "offset": state.get("offset")})
            summary.update(warning=str(exc), more=False, session_id=None, agent_id=None)
            return state, [], summary
        complete = summary.pop("complete")
        reader.st["sig"] = sig if complete else None
    summary["more"] = not complete       # * borne `max_bytes` atteinte : la suite au prochain passage
    if reader.st.get("pending_items"):
        # * Fichier lu jusqu'au bout et sans ligne nouvelle depuis 10 min : l'element n'aura pas de double. Une tranche
        #   d'un rattrapage n'est pas la fin du fichier : son double peut suivre.
        idle = (complete and not reader.st.get("tail_partial")
                and time.time_ns() - int(reader.st.get("last_ns") or 0) > ITEM_IDLE_NS)
        reader.flush_items(force=idle)
    if summary["lines"]:
        reader.session_usage_event()
    if reader.new_bad_lines and _as_int(reader.st.get("bad_lines")) == reader.new_bad_lines:
        bad = reader.st.get("bad_line") or {}          # * premieres lignes au format inattendu du fichier : un incident
        store.write_diagnostic("rollout_bad_line", {"client": CLIENT_CODEX, "source": SOURCE,
                                                    "file": RIO.logical_name(os.path.basename(path)), "line": bad.get("line"),
                                                    "error": bad.get("error"), "count": reader.new_bad_lines})
    summary["bad_lines"] = reader.new_bad_lines
    summary["events"] = len(reader.events)
    summary["session_id"] = reader.session_id
    summary["agent_id"] = reader.agent_id
    return reader.st, reader.events, summary


def _open_from(path: str, start: int, sig: list[int] | None, summary: dict[str, Any]) -> tuple[Any, int]:
    """(flux positionne, octet de depart). Reprend le flux d'une tranche precedente s'il attend a cet octet ; un
    contenu plus court que l'octet deja lu (fichier tronque ou remplace) est relu depuis le debut (`reset`)."""
    fh = RIO.resume_at(path, start, sig) if start and sig is not None else None
    if fh is not None:
        return fh, start
    fh, reached = RIO.open_at(path, start)
    if reached < start:
        fh.close()
        summary["reset"] = True
        fh, _ = RIO.open_at(path, 0)
        return fh, 0
    return fh, start


def _read_new_lines(store: EventStore, cfg: dict[str, Any], key: bytes, path: str, state: dict[str, Any], max_bytes: int,
                    summary: dict[str, Any], sig: list[int] | None = None) -> RolloutReader:
    """Lignes completes apres l'octet deja lu (octets du contenu decompresse). Un contenu plus court que cet octet
    (fichier tronque ou remplace) est relu en entier : identifiants stables, pas de doublon utile. Un `.jsonl.zst` lu
    par tranches (`max_bytes`) garde son flux ouvert pour la tranche suivante (`RIO.park`)."""
    start = int(state.get("offset", 0) or 0)
    fh, begin = _open_from(path, start, sig, summary)
    if begin != start:
        state, start = _restart_state(state), begin
    elif not start:
        state = {**state, "reader": READER_VERSION}     # * lu depuis son debut par ce lecteur
    pos, complete, partial, damaged = start, True, False, None
    try:
        reader = RolloutReader(path, store, cfg, key, state)
        if start == 0 and not reader.st.get("meta_seen"):
            meta = read_thread_meta(path)
            if meta:
                reader.st["meta"] = meta
        if start and "line_no" not in reader.st:
            reader.st["line_no"] = _count_lines(path, start)    # * etat anterieur a la source par ligne : compte une fois
        while True:
            if max_bytes and pos >= start + max_bytes:
                complete = False      # * borne d'un passage atteinte : la suite au prochain
                break
            try:
                line = fh.readline()
            except RIO.ZstdCorrupt as exc:
                # * `.jsonl.zst` corrompu ou tronque : les lignes deja lues restent acquises ; le fichier n'est relu que
                #   s'il change (signature gardee), l'incident est signale une fois.
                damaged = str(exc)
                break
            if not line:
                break
            if not line.endswith(b"\n"):
                partial = True        # * ligne en cours d'ecriture : relue la prochaine fois
                break
            reader.feed(line, pos)
            pos += len(line)
            summary["lines"] += 1
    except BaseException:
        fh.close()
        raise
    if not complete and damaged is None and sig is not None and RIO.is_compressed(path):
        RIO.park(path, sig, pos, fh)
    else:
        fh.close()
    if damaged is not None:
        complete = True
        reader.st["damaged"] = {"error": damaged[:300], "offset": pos}
        summary["warning"] = damaged
    reader.st["offset"] = pos
    reader.st["tail_partial"] = partial
    summary["bytes"] = pos - start
    summary["complete"] = complete
    return reader


def _count_lines(path: str, limit: int) -> int:
    n = 0
    with open_rollout(path) as fh:
        remaining = limit
        while remaining > 0:
            chunk = fh.read(min(remaining, 8_388_608))
            if not chunk:
                break
            n += chunk.count(b"\n")
            remaining -= len(chunk)
    return n


def write_events(store: EventStore, session_id: str | None, events: list[dict[str, Any]]) -> str | None:
    """Ecrit un lot d'evenements importes dans un segment JSONL de la session (bornes du store, voir
    EventStore.write_import_events)."""
    return store.write_import_events(CLIENT_CODEX, session_id, events, "-rollout")["path"]


def _flush_due(st: dict[str, Any]) -> bool:
    """Elements de message en attente d'un fil inactif depuis 10 min : a importer sans rien relire."""
    if not st.get("pending_items") or st.get("tail_partial"):
        return False
    return time.time_ns() - int(st.get("last_ns") or 0) > ITEM_IDLE_NS


def pending_with_sizes(state: dict[str, Any], paths: list[str]) -> list[tuple[str, int]]:
    """(rollout, taille sur disque) des fichiers modifies depuis leur derniere lecture complete (ou jamais lus), plus
    ceux dont un element de message attend d'etre importe (`_flush_due`)."""
    files = state.get("files", {}) or {}
    out = []
    for p in paths:
        try:
            sig = RIO.signature(p)
        except OSError:
            continue
        st = files.get(state_key(p))
        if st is None or file_changed(st, p, sig) or _flush_due(st):
            out.append((p, sig[0]))
    return out


def pending_rollouts(home: str, paths: list[str]) -> list[str]:
    """Rollouts modifies depuis leur derniere lecture (ou jamais lus)."""
    return [p for p, _ in pending_with_sizes(load_state(home), paths)]


def merge_segments(store: EventStore, session_id: str | None, max_segments: int = 30) -> int:
    """Fusionne les segments d'import d'une session au-dela de `max_segments` (le suivi en cree un par cycle)."""
    return store.merge_import_segments(CLIENT_CODEX, session_id, "-rollout", max_segments)


class background_priority:
    """Priorite d'arriere-plan le temps de l'import : processeur ET disque sous Windows
    (PROCESS_MODE_BACKGROUND_BEGIN), `nice` ailleurs. L'import ne dispute pas la machine a Codex."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.active = False

    def __enter__(self) -> background_priority:
        if not self.enabled:
            return self
        try:
            if os.name == "nt":
                import ctypes
                k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                self.active = bool(k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00100000))
            else:
                os.nice(10)
        except Exception:  # noqa: BLE001 - une priorite non modifiable n'empeche pas l'import
            self.active = False
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.active and os.name == "nt":
            try:
                import ctypes
                k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00200000)   # PROCESS_MODE_BACKGROUND_END
            except Exception:  # noqa: BLE001
                pass


def _token_key(thread_id: str, page: Any) -> str:
    return f"{thread_id}_{page}" if isinstance(page, str) and page else thread_id


class LiveDigest:
    """Resume de ce que Codex vient de faire, a partir des evenements d'une lecture (suivi en direct)."""

    def __init__(self, home: str) -> None:
        self.names: dict[str, str] = {}
        for st in (load_state(home).get("files") or {}).values():
            m = (st or {}).get("meta") or {}
            if m.get("thread_id"):
                self.names[m["thread_id"]] = (m.get("agent_nickname") or "principal") if m.get("parent_id") else "principal"
        # * Base des tokens : totaux deja lus de chaque fichier de fil (seul l'accroissement est ensuite affiche). Les
        #   pages d'un fil ont chacune leur total : la cle porte la page.
        self.tokens: dict[str, int] = {}
        for st in (load_state(home).get("files") or {}).values():
            m = (st or {}).get("meta") or {}
            if m.get("thread_id"):
                page = (m.get("page") or {}).get("page_id") if isinstance(m.get("page"), dict) else None
                self.tokens[_token_key(m["thread_id"], page)] = int(((st or {}).get("totals") or {}).get("total_tokens") or 0)
        self.reset()

    def reset(self) -> None:
        self.calls: dict[str, int] = {}
        self.failures = 0
        self.token_delta = 0
        self.turns_ended = 0
        self.interrupts = 0
        self.compactions = 0
        self.spawned: list[str] = []
        self.user_messages = 0

    def _who(self, ev: dict[str, Any]) -> str:
        aid = ev.get("agent_id")
        if not aid:
            return "principal"
        return self.names.get(aid) or str(aid)[:8]

    def feed(self, summ: dict[str, Any], events: list[dict[str, Any]]) -> None:
        for ev in events:
            ph = ev.get("phase")
            if ph == S.PHASE_END:
                who = self._who(ev)
                self.calls[who] = self.calls.get(who, 0) + 1
                if ev.get("status") == S.STATUS_ERROR:
                    self.failures += 1
            elif ph == S.PHASE_TURN_END:
                self.turns_ended += 1
            elif ph == S.PHASE_INTERRUPT:
                self.interrupts += 1
            elif ph == S.PHASE_COMPACT_END:
                self.compactions += 1
            elif ph == S.PHASE_SUBAGENT_START:
                meta = ev.get("session_meta") or {}
                if meta.get("agent_id"):
                    self.names[meta["agent_id"]] = meta.get("agent_nickname") or str(meta["agent_id"])[:8]
                self.spawned.append(str(meta.get("agent_nickname") or meta.get("agent_id") or "?"))
            elif ph == S.PHASE_MESSAGE and (ev.get("session_meta") or {}).get("role") == "user":
                self.user_messages += 1
            elif ph == S.PHASE_USAGE and (ev.get("usage") or {}).get("scope") != "response":
                u = ev.get("usage") or {}
                tid = _token_key(str(u.get("thread_id") or "?"), u.get("page_id"))
                total = int(u.get("total_tokens") or 0)
                if tid in self.tokens:
                    self.token_delta += max(0, total - self.tokens[tid])
                self.tokens[tid] = max(total, self.tokens.get(tid, 0))

    def active(self) -> bool:
        return bool(self.calls or self.turns_ended or self.interrupts or self.compactions or self.spawned or self.user_messages)

    def line(self) -> str:
        n = sum(self.calls.values())
        parts = [f"+{n} appel(s)" + (f" dont {self.failures} en echec brut" if self.failures else ""),
                 f"+{self.token_delta} tokens"]
        if self.calls:
            parts.append(", ".join(f"{who} +{k}" for who, k in sorted(self.calls.items(), key=lambda kv: -kv[1])))
        for count, label in ((self.user_messages, "message(s) de l'utilisateur"), (self.turns_ended, "tour(s) termine(s)"),
                             (self.interrupts, "interruption(s)"),
                             (self.compactions, "ligne(s) compacted (historique remplace)")):
            if count:
                parts.append(f"{count} {label}")
        if self.spawned:
            parts.append("sous-agent(s) lance(s) : " + ", ".join(self.spawned))
        return "Codex : " + " ; ".join(parts)


def adopt_moved(files: dict[str, Any], found: list[str]) -> int:
    """Etat d'un fil suivi dont le fichier a change de chemin (meme fil, autre dossier) : repris sous sa nouvelle cle,
    au meme octet. La compression par Codex ne change pas la cle (`state_key`) ; un deplacement, si. Le fichier est
    reconnu a son nom (fil, et page : les pages d'un fil partagent son identifiant)."""
    keys = {state_key(p): p for p in found}
    lost: dict[str, str] = {}
    for k, st in files.items():
        if k not in keys:
            fid = _file_identity(k) or ((st or {}).get("meta") or {}).get("thread_id")
            if fid:
                lost[fid] = k
    moved = 0
    for k, p in keys.items():
        fid = _file_identity(p) if lost and k not in files else None
        if fid and fid in lost:
            files[k] = files.pop(lost.pop(fid))
            moved += 1
    return moved


def plan_rollouts(cfg: dict[str, Any], state: dict[str, Any], days: float | None = None) -> tuple[list[str], dict[str, Any]]:
    """Rollouts a lire lors d'un passage incremental, sans ouvrir un fichier inchange. Met a jour `state["seen"]`.

    # * Fil suivi (deja lu) : relu si sa signature (taille, date) a change, quelle que soit la fenetre.
    # * Fil jamais lu : la fenetre `days` ne borne que sa PREMIERE decouverte. Hors fenetre, sa signature est notee
    #   (`seen`, avec sa session) et il n'est lu que s'il change, ou si sa session est lue (session entiere).
    #   Sans fenetre (days=None) : tout fil jamais lu est lu.
    # * `.jsonl.zst` sans decompresseur : ignore et compte (`skipped_zstd`), jamais note comme vu.
    """
    files = state.setdefault("files", {})
    seen = state.setdefault("seen", {})
    found = discover_rollouts(cfg)
    stats: dict[str, Any] = {"files_checked": 0, "skipped_unchanged": 0, "outside_window": 0, "skipped_zstd": 0,
                             "moved": adopt_moved(files, found), "seen_changed": False}
    cutoff_ns = int((time.time() - days * 86400) * 1e9) if days else None
    zst_ok = zstd_support()[0]
    by_key = {state_key(p): p for p in found}
    todo: list[str] = []
    waiting: list[str] = []          # * fils jamais lus, hors fenetre et inchanges : notes dans `seen`
    for k, p in by_key.items():
        if not zst_ok and RIO.is_compressed(p):
            stats["skipped_zstd"] += 1
            continue
        try:
            sig = RIO.signature(p)
        except OSError:
            continue
        stats["files_checked"] += 1
        st = files.get(k)
        if st is not None:
            if file_changed(st, p, sig) or _flush_due(st):
                todo.append(p)
            else:
                stats["skipped_unchanged"] += 1
            continue
        old = seen.get(k)
        if old is not None and old.get("sig") == sig:
            waiting.append(k)
        elif old is not None or cutoff_ns is None:
            todo.append(p)           # * change depuis qu'il a ete vu, ou import complet
        else:
            active, last = first_seen_active(p, sig, cutoff_ns)
            if active:
                todo.append(p)
            else:
                seen[k] = {"sig": sig, "last_ns": last, "root": _root_of(p)}
                waiting.append(k)
                stats["seen_changed"] = True
    for k in [k for k in seen if k not in by_key or k in files]:
        del seen[k]                  # * fichier disparu, ou fil lu depuis
        stats["seen_changed"] = True
    if waiting and todo:
        roots = {_root_of(p, state) for p in todo} - {None}
        siblings = {k for k in waiting if seen[k].get("root") in roots}
        todo += [by_key[k] for k in waiting if k in siblings]     # * session lue en entier : ses fils anciens la rejoignent
        waiting = [k for k in waiting if k not in siblings]
    stats["outside_window"] = len(waiting)
    return todo, stats


LIVE_NS = 600 * 1_000_000_000         # * fichier jamais lu modifie depuis moins de 10 min : un fil en cours


def live_first(paths: list[str], state: dict[str, Any], now_ns: int | None = None) -> list[str]:
    """Ordre d'un passage du collecteur continu : d'abord le direct (fils suivis lus jusqu'au bout qui ont grandi, fils
    nouveaux modifies depuis moins de 10 min), puis les fils suivis lus par tranches, puis les fils jamais lus, le plus
    recent d'abord (rattrapage : l'historique recent apparait en premier). Les fichiers sont independants : l'ordre ne
    change pas les evenements."""
    files = state.get("files") or {}
    recent = (time.time_ns() if now_ns is None else now_ns) - LIVE_NS
    live: list[str] = []
    sliced: list[str] = []
    new: list[str] = []
    for p in paths:
        st = files.get(state_key(p))
        if st is not None:
            (live if st.get("sig") else sliced).append(p)
            continue
        try:
            fresh = RIO.signature(p)[1] >= recent
        except OSError:
            fresh = False
        (live if fresh else new).append(p)
    new.sort(key=os.path.basename, reverse=True)       # * `rollout-<date>-<fil>` : le plus recent d'abord
    return live + sliced + new


def import_changed_rollouts(store: EventStore, cfg: dict[str, Any], days: float | None = None, sink: Any = None,
                            deadline: float | None = None, max_bytes: int | None = None,
                            reuse_state: bool = False) -> dict[str, Any]:
    """Passage incremental : rollouts nouveaux ou modifies seulement (`plan_rollouts`), dans l'ordre `live_first`, puis
    import. Un passage sans changement n'ouvre aucun rollout et ne reecrit pas l'etat. `deadline` et `max_bytes` :
    voir `import_rollouts`. `reuse_state` (collecteur continu) : l'etat reste en memoire d'un passage au suivant, relu
    seulement s'il a change sur disque. Resultat : celui d'`import_rollouts`, plus files_checked, skipped_unchanged,
    outside_window, skipped_zstd, duration_ms."""
    t0 = time.perf_counter()
    home = store.home_s
    state = load_state(home, reuse=reuse_state)
    todo, stats = plan_rollouts(cfg, state, days)
    settled: dict[str, Any] = {"errors": []}
    if state.get("reimport") and _settle_reimports(store, state, cfg, settled):
        stats["seen_changed"] = True     # * relecture annulee (deja enregistree) : rien d'autre a noter
    if todo:
        out = import_rollouts(store, cfg, live_first(todo, state), sink=sink, state=state, deadline=deadline,
                              max_bytes=max_bytes)
    else:
        out = {"files": 0, "lines": 0, "events": 0, "bytes": 0, "sessions": {}, "errors": [], "skipped_zstd": 0,
               "deferred": 0, "more": 0, "read_paths": []}
        # * Session fantome d'une page deja relue, dont le deplacement a echoue (ou laissee en attente par une version
        #   precedente) : retentee meme si aucun rollout n'a change. Sans attente, rien n'est ouvert ni reecrit.
        retired = _retire_pending(store, state, out) if state.get("phantom_pages") else False
        if stats["seen_changed"] or stats["moved"] or retired:
            save_state(home, state)
        else:
            from agentwatch.collector import reimport as RI
            RI.note_once(home, CLIENT_CODEX, lambda: RI.codex_readers(state))    # * store d'une version anterieure
    stats.pop("seen_changed")
    out["errors"] = settled["errors"] + out["errors"]
    out.update(stats, skipped_zstd=stats["skipped_zstd"] + out.get("skipped_zstd", 0), files_read=out["files"],
               duration_ms=round((time.perf_counter() - t0) * 1000, 1))
    if reuse_state and not out["errors"]:
        keep_state(home, state)     # * passage sans erreur : l'etat en memoire est celui du disque
    return out


def _retire(store: EventStore, state: dict[str, Any], norm: str, out: dict[str, Any], root: str | None = None) -> bool:
    """Retire la session fantome en attente de la page `norm` (`state["phantom_pages"]`) : False si le deplacement est
    refuse pour l'instant (la page attend), True sinon (deplacee, rien a deplacer, ou dossier garde en place parce
    qu'il contient d'autres evenements). `root` : session de la page lue dans son session_meta."""
    pending = state.get("phantom_pages") or {}
    phantom = pending.get(norm)
    if phantom is None:
        return True
    if phantom == root:
        pending.pop(norm)          # ? jamais vu : la page porte l'identifiant de sa propre session, rien a retirer
        if not pending:
            state.pop("phantom_pages", None)
        return True
    outcome, where = retire_phantom_session(store, phantom)
    if outcome == "failed":
        return False
    pending.pop(norm)
    if not pending:
        state.pop("phantom_pages", None)
    out.setdefault("retired_sessions", []).append(phantom)
    store.write_diagnostic("rollout_page_session_retired", {
        "client": CLIENT_CODEX, "source": SOURCE, "session": phantom, "outcome": outcome,
        "file": RIO.logical_name(os.path.basename(norm)), "moved_to": where,
        "note": ("page d'un fil lue par une version anterieure comme une session a part ; relue sous son fil"
                 + (" ; dossier laisse en place : il contient d'autres evenements" if outcome == "kept" else ""))})
    return True


def _retire_pending(store: EventStore, state: dict[str, Any], out: dict[str, Any]) -> bool:
    """Sessions fantomes en attente dont la page est deja relue sous son fil (son etat n'est plus celui d'une version
    anterieure) : retirees maintenant. Une page encore a relire retire la sienne juste avant sa relecture
    (`import_rollouts`). True si l'attente a change (etat a enregistrer)."""
    files = state.get("files") or {}
    before = dict(state.get("phantom_pages") or {})
    for norm in list(before):
        st = files.get(norm)
        # * page marquee (`reimport`) : pas encore relue, sa session fantome reste jusqu'a sa relecture
        if isinstance(st, dict) and not st.get("reimport") and not phantom_of(norm, st):
            _retire(store, state, norm, out, (st.get("meta") or {}).get("root_id"))
    if not state.get("phantom_pages"):
        state.pop("phantom_pages", None)
    return before != (state.get("phantom_pages") or {})


def _waiting_jobs(state: dict[str, Any]) -> bool:
    """Relecture dont les anciens segments ne sont pas encore mis de cote, ou dont l'annulation n'est pas finie."""
    return any(isinstance(j, dict) and (not j.get("moved") or j.get("undo")) for j in (state.get("reimport") or {}).values())


def _marked(files: dict[str, Any], sid: str) -> list[str]:
    return [k for k, st in files.items() if isinstance(st, dict) and st.get("reimport") and str(st["reimport"]) == sid]


def _unreadable_marked(files: dict[str, Any], sid: str) -> list[str]:
    """Fichiers marques d'une session qui ne pourront pas etre relus ici : disparus, ou compresses par Codex (fil
    inactif) sans decompresseur (Python 3.11 a 3.13 sans le paquet zstandard, collecteur lance par un autre
    interpreteur). L'import les saute : la relecture attendrait pour toujours, leurs anciens evenements absents du
    store actif. A n'appeler que si le dossier des rollouts existe."""
    zst_ok = None
    out = []
    for k in _marked(files, sid):
        path = RIO.existing(k)
        if path is not None and RIO.is_compressed(path):
            zst_ok = zstd_support()[0] if zst_ok is None else zst_ok
            if zst_ok:
                continue
        elif path is not None:
            continue
        out.append(k)
    return out


def _set_aside_for(store: EventStore, state: dict[str, Any], sid: str, out: dict[str, Any], cfg: dict[str, Any]) -> bool:
    """Session marquee pour relecture (`reimport`) : ses segments d'import de rollout sont mis de cote (deplaces, jamais
    supprimes) UNE fois, avant la lecture du PREMIER fichier de la session (marque ou non : sous-agent ne depuis la
    marque, fil jamais lu, base d'une page), dans le dossier fixe du travail, et l'etat est enregistre aussitot : les
    segments ecrits ensuite sont ceux de la relecture, jamais deplaces a leur tour. Juste avant : chaque fichier marque
    doit encore exister et pouvoir etre lu ici (`_unreadable_marked`), sinon la relecture est annulee
    (`undo_reimport`). False : rien n'est relu (deplacement refuse pour l'instant, ou relecture annulee)."""
    from agentwatch.collector import reimport as RI
    job = state.setdefault("reimport", {}).setdefault(sid, {})
    if job.get("moved"):
        return True
    if os.path.isdir(longpath(sessions_dir(cfg))):        # ! dossier absent (disque non monte) : rien n'a disparu
        if _unreadable_marked(state.get("files") or {}, sid):
            undo_reimport(store, state, sid, out)       # * gardee telle quelle (comptee, `doctor`)
            return False
    if not job.get("id"):
        job["id"] = time.time_ns()       # * travail d'une version precedente : dossier fixe enregistre d'abord
        try:
            save_state(store.home_s, state)
        except OSError as exc:
            out["errors"].append(f"etat des rollouts non enregistre ({exc}) ; session {sid} relue au prochain passage")
            return False
    outcome, dest = RI.set_aside(store, CLIENT_CODEX, sid, "-rollout", RI.job_dest(store.home_s, CLIENT_CODEX, sid, job["id"]))
    if outcome == "failed":
        out["errors"].append(f"session {sid} : anciens segments non deplaces ({dest}) ; relue au prochain passage")
        return False
    job.update(moved=True, moved_to=dest, time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    out.setdefault("reimported_sessions", []).append(sid)
    try:
        save_state(store.home_s, state)
    except OSError as exc:
        # * Etat non enregistre : le fichier attend. Un nouveau processus deplacerait au plus les segments de cette
        #   relecture, dans le meme dossier, et relirait le fichier de zero (marque gardee) : rien de compte deux fois.
        out["errors"].append(f"etat des rollouts non enregistre ({exc}) ; session {sid} relue au prochain passage")
        return False
    return True


def undo_reimport(store: EventStore, state: dict[str, Any], sid: str, out: dict[str, Any]) -> bool:
    """Relecture d'une session annulee (un de ses fichiers a disparu depuis la marque : fil archive, nettoyage) : la
    session redevient ce qu'elle etait avant, gardee telle quelle (`reimport_kept`) ; rien n'est supprime. Etapes,
    chacune reprise telle quelle apres une interruption : 1. relecture deja commencee : ses segments mis de cote
    (`<dossier>-relecture`), enregistre (`undo`) avant 2. anciens segments remis depuis le dossier du travail, puis
    3. etat de chaque fichier d'avant la marque (marque, ou `prev` du travail pour un fichier deja relu) ; un fil lu
    depuis la mise de cote (sous-agent ne depuis, fil jamais lu) est oublie : ses evenements sont dans la relecture
    mise de cote, il sera lu de nouveau. False : etape refusee, retentee au passage suivant."""
    from agentwatch.collector import reimport as RI
    jobs = state.get("reimport") or {}
    job = jobs.get(sid)
    if not isinstance(job, dict):
        return True
    home = store.home_s
    dest = RI.job_dest(home, CLIENT_CODEX, sid, job["id"]) if job.get("id") else job.get("moved_to")
    if job.get("moved") and job.get("undo") is not True:
        if not job.get("undo"):
            # ! Intention enregistree AVANT le premier deplacement : coupee juste apres (Ctrl-C, coupure de courant),
            #   l'annulation est finie au passage suivant meme si le fichier est revenu, au lieu d'une relecture
            #   terminee sans les segments deja mis de cote.
            job["undo"] = "aside"
            try:
                save_state(home, state)
            except OSError as exc:
                job.pop("undo", None)
                out["errors"].append(f"etat des rollouts non enregistre ({exc}) ; annulation de {sid} reprise au "
                                     "prochain passage")
                return False
        err = RI.move_new_aside(store, CLIENT_CODEX, sid, "-rollout",
                                dest or RI.job_dest(home, CLIENT_CODEX, sid, f"annule-{time.time_ns()}"))
        if err:
            out["errors"].append(f"session {sid} : relecture non annulee ({err}) ; retentee au prochain passage")
            return False
        job["undo"] = True
        try:
            save_state(home, state)
        except OSError as exc:
            out["errors"].append(f"etat des rollouts non enregistre ({exc}) ; annulation de {sid} reprise au prochain passage")
            return False
    err = RI.move_back(store, CLIENT_CODEX, sid, "-rollout", dest) if dest else None
    if err:
        out["errors"].append(f"session {sid} : anciens segments non remis ({err}) ; retente au prochain passage")
        return False
    files = state.setdefault("files", {})
    done = job.get("prev") or {}
    pages = state.get("phantom_pages") or {}
    restore: dict[str, Any] = {}
    for k, st in list(files.items()):
        if not isinstance(st, dict):
            continue
        if st.get("reimport") and str(st["reimport"]) == sid:
            restore[k] = st.get("prev")
        elif k in done:
            restore[k] = done[k]
        elif job.get("moved") and RI._codex_root(k, st) == sid:
            restore[k] = None
    for k, prev in restore.items():
        phantom = phantom_of(k, prev) if isinstance(prev, dict) else None
        if phantom:
            # ! page dont la session fantome a ete retiree avant sa relecture : remise avec l'etat d'avant, sinon ses
            #   evenements ne seraient plus que dans les dossiers mis de cote
            err = unretire_phantom_session(store, str(phantom))
            if err:
                out["errors"].append(f"session {phantom} : session de page non remise ({err}) ; retente au prochain passage")
                return False
    for k, prev in restore.items():
        if isinstance(prev, dict):
            files[k] = prev
        else:
            files.pop(k)
        pages.pop(k, None)               # * page remise comme avant : sa session fantome reste (ou sera relue)
    if not pages:
        state.pop("phantom_pages", None)
    jobs.pop(sid, None)
    if not jobs:
        state.pop("reimport", None)
    state["reimport_kept"] = sorted(set(state.get("reimport_kept") or []) | {sid})
    out.setdefault("undone_sessions", []).append(sid)
    try:
        save_state(home, state)
    except OSError as exc:
        out["errors"].append(f"etat des rollouts non enregistre ({exc}) ; annulation de {sid} reprise au prochain passage")
        return False
    return True


def _settle_reimports(store: EventStore, state: dict[str, Any], cfg: dict[str, Any], out: dict[str, Any]) -> bool:
    """Relectures commencees dont un fichier a disparu depuis la marque, ou dont un fichier encore marque ne peut plus
    etre lu ici (`_unreadable_marked` : compresse sans decompresseur) : annulees (`undo_reimport`), meme si plus aucun
    fichier de la session n'est a lire (sinon le travail ne finirait jamais). Seulement s'il y a un travail en cours."""
    jobs = state.get("reimport") or {}
    if not jobs or not os.path.isdir(longpath(sessions_dir(cfg))):
        return False
    files = state.get("files") or {}
    changed = False
    for sid in list(jobs):
        done = [k for k in ((jobs[sid] or {}).get("prev") or {}) if k in files]
        # * annulation commencee (1re etape faite) : terminee meme si le fichier est revenu depuis
        if ((jobs[sid] or {}).get("undo") or any(RIO.existing(k) is None for k in done)
                or _unreadable_marked(files, str(sid))):
            changed = undo_reimport(store, state, str(sid), out) or changed
    return changed


def _end_reimports(state: dict[str, Any]) -> bool:
    """Relectures dont plus aucun fichier ne porte la marque (tous relus au moins en partie) : retirees de l'etat."""
    jobs = state.get("reimport")
    if not jobs:
        return False
    marked = {str(st.get("reimport")) for st in (state.get("files") or {}).values() if isinstance(st, dict) and st.get("reimport")}
    gone = [sid for sid in jobs if sid not in marked]
    for sid in gone:
        jobs.pop(sid)
    if not jobs:
        state.pop("reimport", None)
    return bool(gone)


def import_rollouts(store: EventStore, cfg: dict[str, Any], paths: list[str], sink: Any = None,
                    state: dict[str, Any] | None = None, deadline: float | None = None,
                    max_bytes: int | None = None) -> dict[str, Any]:
    """Import incremental d'une liste de rollouts ; l'etat (`state`, lu sur disque a defaut) est sauvegarde apres chaque
    fichier lu.

    `sink(resume, evenements)` recoit chaque lot ecrit (suivi en direct). Un `.jsonl.zst` illisible ici (aucun
    decompresseur) est ignore et compte (`skipped_zstd`) ; la raison est donnee par `zstd_support()`.
    # * Passage borne (collecteur continu) : passe `deadline` (horloge `time.monotonic()`), aucun nouveau fichier n'est
    #   commence (`deferred` : laisses au passage suivant) ; `max_bytes` (defaut : `rollouts.max_bytes_per_run`, 0 :
    #   sans borne) borne les octets lus par fichier (`more` : fichiers a finir). `read_paths` : fichiers dont des
    #   lignes ont ete lues. Un `.jsonl.zst` endommage garde ses lignes lisibles et n'est signale qu'une fois."""
    home = store.home_s
    key = P.ensure_key(home)
    state = load_state(home) if state is None else state
    files = state.setdefault("files", {})
    seen = state.get("seen") or {}
    out: dict[str, Any] = {"files": 0, "lines": 0, "events": 0, "bytes": 0, "sessions": {}, "errors": [], "skipped_zstd": 0,
                           "deferred": 0, "more": 0, "read_paths": []}
    rcfg = cfg.get("rollouts") if isinstance(cfg.get("rollouts"), dict) else {}
    budget = int(rcfg.get("max_bytes_per_run", 0) or 0) if max_bytes is None else int(max_bytes or 0)
    # * Un fichier est lu par tranches de `CHUNK_BYTES` au plus, chacune ecrite (segment, etat) avant la suivante :
    #   sans borne (`budget` 0, import complet), un rollout de 600 Mo gardait tous ses evenements en memoire.
    step = min(budget, CHUNK_BYTES) if budget else CHUNK_BYTES
    zst_ok = zstd_support()[0]
    paths = _bases_first(list(paths))
    saved: tuple[dict[str, Any], dict[str, Any] | None] | None = None
    # * Relecture dont les anciens segments ne sont pas encore mis de cote (ou dont l'annulation n'est pas finie) : la
    #   session de CHAQUE fichier est cherchee (sinon aucune lecture d'en-tete : un passage sans travail en attente
    #   reste sans cout).
    waiting = _waiting_jobs(state)
    # * Sessions dont la relecture est annulee (`undone` : fichier marque disparu ou illisible ; `undone_keys` : ses
    #   fichiers, connus par leur cle, pas par leur session relue dans le fichier : une page fantome disparue se
    #   rattacherait a un autre fil) ou dont la mise de cote est refusee (`refused`) dans ce passage : leurs autres
    #   fichiers ne sont pas lus avant le passage suivant.
    undone: set[str] = set()
    undone_keys: set[str] = set()
    refused: set[str] = set()
    for i, path in enumerate(paths):
        if deadline is not None and i and time.monotonic() >= deadline:
            out["deferred"] += len(paths) - i
            break
        if not zst_ok and RIO.is_compressed(path):
            out["skipped_zstd"] += 1
            continue
        norm = state_key(path)
        if norm in undone_keys:
            out["deferred"] += 1
            continue
        done = {"lines": 0, "events": 0, "bytes": 0}
        summ: dict[str, Any] = {}
        st = files.get(norm)
        phantom = phantom_of(path, st)
        seed = None
        if rollout_ids(path)[1] and (phantom or _needs_seed(st)):
            # * Page sans rang de depart (jamais lue, fantome, relue, ou vue vide) : sa base donne sa numerotation.
            ready, seed = _page_seed(files, path)
            if not ready:
                out["deferred"] += 1      # * page dont la base est lue par tranches : au passage suivant
                continue
        mark = st.get("reimport") if isinstance(st, dict) else None
        root = str(mark) if mark else (_root_of(path, state) if waiting or undone or refused else None)
        if root and (str(root) in undone or str(root) in refused):
            out["deferred"] += 1          # * relecture annulee ou mise de cote refusee : fichier lu au passage suivant
            continue
        job = (state.get("reimport") or {}).get(str(root)) if root else None
        if isinstance(job, dict) and job.get("undo"):
            out["deferred"] += 1          # * annulation commencee, etape refusee : rien n'est relu avant sa fin
            continue
        if mark or (isinstance(job, dict) and not job.get("moved")):
            # ! AVANT la lecture de tout fichier de la session, marque ou non (sous-agent ne depuis la marque, base
            #   d'une page, fil jamais lu) : ses segments ecrits plus tot seraient deplaces avec les anciens et perdus.
            keys = (set() if isinstance(job, dict) and job.get("moved")       # * deja mise de cote : jamais annulee ici
                    else set(_marked(files, str(root))) | set(((job or {}).get("prev") or {}) if isinstance(job, dict) else ()))
            if not _set_aside_for(store, state, str(root), out, cfg):
                out["deferred"] += 1      # * segments de la session pas encore mis de cote, ou relecture annulee
                if str(root) not in (state.get("reimport") or {}):
                    # * annulee (fichier marque disparu ou illisible) : etats d'avant la marque remis ; ses autres
                    #   fichiers ne sont pas lus dans ce passage (celui qui a disparu ferait une erreur de collecte)
                    undone.add(str(root))
                    undone_keys |= keys
                else:
                    refused.add(str(root))    # * une erreur, pas une par fichier : retentee au passage suivant
                continue
            waiting = _waiting_jobs(state)
            if mark:
                # * etat d'avant la marque garde par le travail jusqu'a sa fin (annulation : tout remettre)
                state["reimport"][str(mark)].setdefault("prev", {})[norm] = st.get("prev")
        if phantom:
            # * Page lue par une version anterieure comme un fil a part (session fantome) : relue en entier sous son fil
            #   (identifiants d'evenement propres a la page : aucun doublon). La session fantome est retiree (deplacee)
            #   AVANT la relecture : un passage borne ne compte jamais les memes appels deux fois. Deplacement refuse
            #   (fichier ouvert sous Windows) : la page garde son ancien etat et attend le passage suivant.
            state.setdefault("phantom_pages", {})[norm] = phantom
        if norm in (state.get("phantom_pages") or {}):
            from agentwatch.collector import reimport as RI
            src = RIO.existing(path)
            if src is None or not RI._readable(src):
                # ! Page absente ou illisible ici : sa session fantome n'est jamais retiree sans relecture de la page
                #   (ses evenements ne seraient plus que dans le dossier des sessions retirees).
                out["deferred"] += 1
                continue
            if not _retire(store, state, norm, out, _root_of(path)):
                out["deferred"] += 1
                continue
            if phantom:
                files[norm] = st = {}     # * etat vide (pas d'etat : la fenetre `days` pourrait l'ecarter) : relu de zero
        while True:
            try:
                new_state, events, summ = import_rollout(store, cfg, key, path, _with_seed(files.get(norm), seed), step)
            except Exception as exc:  # noqa: BLE001 - un rollout illisible ne bloque pas les autres
                out["errors"].append(f"{os.path.basename(path)} : {type(exc).__name__}: {exc}")
                break                 # * tranches deja ecrites : comptees ci-dessous
            if summ.get("error"):
                out["errors"].append(f"{os.path.basename(path)} : {summ['error']}")
                break
            if events:
                write_events(store, summ.get("session_id"), events)
                merge_segments(store, summ.get("session_id"), int(rcfg.get("max_segments", 30) or 30))
            files[norm] = new_state
            seen.pop(norm, None)
            for k in done:
                done[k] += summ[k]
            # * La trace du passage part avec la tranche : si rien ne change ensuite, la fin du passage ne reecrit pas
            #   l'etat une seconde fois (1 Mo a pleine echelle, avec fsync, a chaque passage du suivi en direct).
            saved = _run_trace(len(paths), out, done)
            _stamp_run(state, saved)
            save_state(home, state)
            if sink is not None and events:
                sink(summ, events)
            if summ.get("warning"):
                out["errors"].append(f"{os.path.basename(path)} : {summ['warning']}")
            if (not summ.get("more") or (budget and done["bytes"] >= budget)
                    or (deadline is not None and time.monotonic() >= deadline)):
                break
        if not summ:
            continue
        out["more"] += bool(summ.get("more"))
        if done["lines"]:
            out["read_paths"].append(path)
            out["files"] += 1
            for k in done:
                out[k] += done[k]
            sess = out["sessions"].setdefault(summ.get("session_id") or "?", {"threads": 0, "events": 0})
            sess["threads"] += 1
            sess["events"] += done["events"]
    phantoms_changed = _retire_pending(store, state, out) if state.get("phantom_pages") else False
    phantoms_changed = _end_reimports(state) or phantoms_changed
    # * Trace du passage, pour verifier apres coup la derniere collecte et ses erreurs (`doctor`). Les erreurs des
    #   passages precedents sont gardees (20 au plus) avec leur date : une erreur passee ne disparait pas en silence.
    #   Deja enregistree avec la derniere tranche si rien n'a change depuis : un seul enregistrement par passage.
    trace = _run_trace(len(paths), out)
    if out["errors"] or trace != saved or phantoms_changed:   # * fantomes retires, relecture finie : a enregistrer
        now = _stamp_run(state, trace)
        if out["errors"]:
            state["errors"] = ([{"time": now, "error": e[:300]} for e in out["errors"]] + list(state.get("errors") or []))[:20]
        try:
            save_state(home, state)
        except OSError as exc:
            out["errors"].append(f"etat de l'import non enregistre : {type(exc).__name__}: {exc}")
    return out


def _run_trace(files_checked: int, out: dict[str, Any],
               done: dict[str, int] | None = None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """(last_run, last_import) d'un passage, sans leur heure. `done` : tranches deja lues du fichier en cours, pas encore
    comptees dans `out`."""
    d = done or {}
    files = out["files"] + bool(d.get("lines"))
    lines, events = out["lines"] + d.get("lines", 0), out["events"] + d.get("events", 0)
    run = {"files_checked": files_checked, "files_read": files, "lines": lines, "events": events,
           "errors": len(out["errors"])}
    if out["skipped_zstd"]:
        run["skipped_zstd"] = out["skipped_zstd"]
    return run, ({"files": files, "events": events} if events else None)


def _stamp_run(state: dict[str, Any], trace: tuple[dict[str, Any], dict[str, Any] | None]) -> str:
    """Ecrit la trace `_run_trace` dans l'etat, a l'heure presente ; rend cette heure."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    run, imported = trace
    state["last_run"] = {"time": now, **run}
    if imported:
        state["last_import"] = {"time": now, **imported}
    return now
