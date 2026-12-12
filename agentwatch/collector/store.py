"""Persistance locale : spool d'evenements ecrits atomiquement + segments compactes.

# * Choix : chaque hook ecrit UN fichier JSON par evenement (ecriture dans un fichier
#   temporaire puis os.replace). Aucun verrou inter-processus n'est necessaire, ce qui
#   evite le point faible d'un append JSONL concurrent sous Windows. La commande
#   `agentwatch compact` fusionne ensuite les fichiers d'une session en un segment
#   JSONL (lecture plus rapide), toujours par ecriture atomique.
# * Arborescence : <home>/spool/<client>/<session_key>/<received_ns>-<pid>-<rand>[-<origine>].json
#                 <home>/segments/<client>/<session_key>/segment-<n>.jsonl (+ _index.json, voir session_index)
#                 <home>/diagnostics/<received_ns>-<pid>-<kind>.json (+ _dropped.json, compteur de rotation)
#                 <home>/index/sessions.json (cache des heures d'evenement par session, voir session_index)
# * Chemin chaud (write_event, write_diagnostic) : os.path uniquement ; pathlib n'est
#   importe que par les methodes de lecture (cote analyse).
"""

from __future__ import annotations

import json
import os
import re
import time

from agentwatch.collector.privacy import sha256_hex
from agentwatch.core.schema import SOURCE_IMPORT, now_iso

TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any, Iterable, Iterator

SPOOL_DIRNAME = "spool"
SEGMENTS_DIRNAME = "segments"
DIAG_DIRNAME = "diagnostics"
DIAG_DROPPED_NAME = "_dropped.json"
_SAFE_SESSION = re.compile(r"[^A-Za-z0-9._\-]")

# * Origine d'un evenement (sante de la collecte, retention). Un hook (ou un rejeu) est date a sa reception ; un
#   import en temps reel (rollout Codex, transcript Claude) a l'heure de la ligne lue ; tout autre import au moment
#   de l'import (ORIGIN_IMPORT : ce n'est pas une activite).
ORIGIN_HOOKS = "hooks"
ORIGIN_TRANSCRIPTS = "transcripts"
ORIGIN_ROLLOUTS = "rollouts"
ORIGIN_IMPORT = "import"
REAL_TIME_ORIGINS = (ORIGIN_HOOKS, ORIGIN_TRANSCRIPTS, ORIGIN_ROLLOUTS)
_IMPORT_ORIGINS = {"claude:transcript": ORIGIN_TRANSCRIPTS, "codex:rollout": ORIGIN_ROLLOUTS}
# * Suffixe du nom d'un fichier du spool selon l'origine (aucun pour un hook : le chemin chaud ne change pas).
_SPOOL_TAGS = {ORIGIN_TRANSCRIPTS: "t", ORIGIN_ROLLOUTS: "r", ORIGIN_IMPORT: "i"}
_TAG_ORIGINS = {tag: origin for origin, tag in _SPOOL_TAGS.items()}


class StoreError(Exception):
    """Erreur de persistance (disque indisponible, quota, etc.)."""


def longpath(path: str) -> str:
    """Sous Windows, prefixe \\\\?\\ pour depasser la limite de 260 caracteres (MAX_PATH).

    # ! Verifie en direct : un dossier de donnees profond faisait echouer l'ecriture avec
    #   FileNotFoundError alors que le dossier existait. Le prefixe est retire des chemins
    #   renvoyes a l'utilisateur.
    """
    if os.name != "nt" or path.startswith("\\\\?\\") or not os.path.isabs(path):
        return path
    return "\\\\?\\" + os.path.abspath(path)


def shortpath(path: str) -> str:
    return path[4:] if path.startswith("\\\\?\\") else path


def session_key(session_id: str | None) -> str:
    """Nom de dossier sur (ASCII, borne) derive de l'identifiant de session."""
    if not session_id:
        return "_no-session"
    safe = _SAFE_SESSION.sub("_", session_id)
    if safe != session_id or len(safe) > 64:
        digest = sha256_hex(session_id.encode("utf-8", "surrogateescape"))[:12]
        safe = safe[:48] + "-" + digest
    return safe


def event_origin(event: dict[str, Any]) -> str:
    """hooks | transcripts | rollouts | import (import date du moment de l'import)."""
    if event.get("source") != SOURCE_IMPORT:
        return ORIGIN_HOOKS
    evidence = event.get("evidence")
    return _IMPORT_ORIGINS.get(evidence.get("import_source") if isinstance(evidence, dict) else None, ORIGIN_IMPORT)


def spool_name(event: dict[str, Any], ns: int) -> str:
    """<heure 20 chiffres>-<pid>-<alea>[-<origine>].json : l'heure et l'origine se lisent sans ouvrir le fichier."""
    tag = _SPOOL_TAGS.get(event_origin(event))
    return f"{ns:020d}-{os.getpid()}-{os.urandom(3).hex()}" + (f"-{tag}" if tag else "") + ".json"


def spool_name_info(name: str) -> tuple[int | None, str]:
    """(heure, origine) d'un fichier du spool d'apres son nom ; heure None si le nom ne suit pas le format."""
    head = name[:20]
    if len(name) < 26 or not head.isdigit() or name[20:21] != "-":
        return None, ORIGIN_HOOKS
    parts = name[:-5].split("-")
    return int(head), (_TAG_ORIGINS.get(parts[3], ORIGIN_HOOKS) if len(parts) == 4 else ORIGIN_HOOKS)


def atomic_write_bytes(path: str | os.PathLike[str], data: bytes | list[bytes], fsync: bool = True) -> None:
    """Ecrit `data` dans `path` via un fichier temporaire + os.replace (atomique par volume). Une liste de morceaux est
    ecrite morceau par morceau, sans les joindre en memoire.

    # * `fsync=False` : etat recalculable (curseurs d'import) ; l'atomicite reste, seule la durabilite immediate
    #   est abandonnee (un etat perdu fait relire des lignes, dedoublonnees par event_id)."""
    path_s = longpath(os.fspath(path))
    tmp = path_s + f".tmp-{os.getpid()}-{os.urandom(3).hex()}"
    # ! O_BINARY : sous Windows, un descripteur ouvert sans ce drapeau est en mode texte
    #   et traduit 0x0A en 0x0D 0x0A, ce qui corromprait les segments JSONL.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            for chunk in (data if isinstance(data, list) else (data,)):
                fh.write(chunk)
            fh.flush()
            try:
                if fsync:
                    os.fsync(fh.fileno())
            except OSError:
                pass  # ? fsync indisponible sur certains volumes : on garde l'ecriture
        # ? Sous Windows, un antivirus peut tenir le fichier tout juste ecrit quelques
        #   millisecondes : os.replace echoue alors par PermissionError transitoire.
        for attempt in range(6):
            try:
                os.replace(tmp, path_s)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.01 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str | os.PathLike[str], obj: Any, fsync: bool = True) -> None:
    atomic_write_bytes(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), fsync)


_REDUCED = "event too large"
MERGE_BIG_SEGMENT_BYTES = 8 * 1024 * 1024    # * segment deja gros : laisse tel quel par une fusion (cout borne)
_MERGE_BUFFER = 1 << 20                       # * tampon d'ecriture du segment fusionne
# * Fichier temporaire d'une fusion en cours : hors du motif `segment-*.jsonl`, aucun lecteur ne le voit. Celui d'une
#   fusion interrompue net (processus tue, coupure) est retire par une fusion suivante de la session, une fois perime
#   (une fusion en cours ecrit sans cesse : sa date reste recente).
_MERGE_TMP_PREFIX, _MERGE_TMP_END = "segment-merge-", ".jsonl.tmp"
_MERGE_TMP_STALE_S = 3600


class _UnreadableSegment(Exception):
    """Segment source illisible pendant une fusion : rien n'est fusionne."""


class ReadFailure(str):
    """Avertissement de `read_session_events` pour une lecture empechee (OSError : verrou d'un antivirus sous Windows,
    droits, erreur d'entree-sortie) : meme texte qu'avant ; son type dit que la vue est incomplete pour une raison
    peut-etre passagere, a ne pas garder (reports/derived_cache.py, index/session-rows.json). Une ligne JSON illisible
    reste un avertissement ordinaire : elle le sera a chaque lecture."""
    __slots__ = ()


def read_failed(warnings: Iterable[Any]) -> bool:
    """Une lecture de la session a-t-elle ete empechee (voir ReadFailure) ?"""
    return any(isinstance(w, ReadFailure) for w in warnings)


def _unlink_quiet(path_s: str) -> None:
    try:
        os.unlink(path_s)
    except OSError:
        pass


def _merge_lines(seg_dir: str, names: list[str], times: dict[str, Any]) -> Iterator[bytes]:
    """Lignes gardees par une fusion, dans l'ordre des segments `names` : JSON valide, objet, event_id pas encore vu.
    Le resume d'index (`times`) est complete au passage. Une erreur de LECTURE leve _UnreadableSegment ; une erreur
    d'ecriture du consommateur n'est jamais confondue avec elle (elle ne traverse pas le generateur)."""
    from agentwatch.collector import session_index as SI
    seen: set[Any] = set()
    for n in names:
        try:
            with open(longpath(os.path.join(seg_dir, n)), "rb") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict) or ev.get("event_id") in seen:
                        continue
                    seen.add(ev.get("event_id"))
                    SI.add_event(times, ev)
                    yield line
        except OSError as exc:
            raise _UnreadableSegment(n) from exc


# * Lecture d'un segment par paquets de lignes decodes d'un seul json.loads : le decodeur de CPython ne partage les
#   chaines des cles qu'au sein d'un appel. Une ligne par appel donnait a chaque evenement ses propres cles : 118 Mo de
#   JSONL devenaient ~500 Mo d'objets (constate le 2026-12-11 sur une session Claude de 54 301 evenements ; ~300 Mo par
#   paquets, memes evenements). Le texte joint est borne : une suite de grosses lignes n'est pas recopiee en bloc.
_DECODE_LINES = 256
_DECODE_CHARS = 1 << 20


def _decode_lines(buf: list[tuple[int, str]], seg_name: str, events: list[Any], warnings: list[str]) -> None:
    """Ajoute a `events` les evenements des lignes `buf` ([(numero, ligne non vide)]), comme un json.loads par ligne.

    # ! Le paquet n'est accepte que s'il rend exactement un element par ligne. Sinon (ligne invalide, ou ligne corrompue
    #   dont une virgule de premier niveau ferait deux evenements) il est relu ligne a ligne, avec les memes
    #   avertissements qu'avant. Le saut de ligne du separateur est interdit dans une chaine JSON : une chaine restee
    #   ouverte (ligne tronquee) ne peut pas deborder sur la ligne suivante.
    """
    if len(buf) > 1:
        try:
            items = json.loads("[" + ",\n".join(line for _, line in buf) + "]")
        except (ValueError, RecursionError):
            items = None
        if isinstance(items, list) and len(items) == len(buf):
            events.extend(items)
            return
    for lineno, line in buf:
        try:
            events.append(json.loads(line))
        except ValueError:
            warnings.append(f"{seg_name}:{lineno}: ligne JSON invalide ignoree")


def _encoded(ev: dict[str, Any]) -> bytes:
    return json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def reduce_event(ev: dict[str, Any], limit: int) -> bytes | None:
    """Version reduite d'un evenement trop gros (memes champs que la reduction du hook, puis metadonnees) ; None si
    elle depasse encore `limit`. Les identifiants, l'heure et l'origine (`evidence.import_source`) restent."""
    ev["params"] = {"_dropped": _REDUCED}
    ev["result_paths"] = None
    ev["error_summary"] = None
    ev["warnings"] = list(ev.get("warnings") or [])[:5] + [f"store: {_REDUCED} (> {limit} octets)"]
    data = _encoded(ev)
    if len(data) <= limit:
        return data
    evidence = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
    ev["evidence"] = {k: evidence[k] for k in ("import_source", "source") if k in evidence}
    if ev.get("session_meta") is not None:
        ev["session_meta"] = {"_dropped": _REDUCED}
    data = _encoded(ev)
    return data if len(data) <= limit else None


def encode_import_event(ev: dict[str, Any], limit: int) -> tuple[bytes | None, bool]:
    """(ligne JSONL de l'evenement importe, fin de ligne comprise, reduite au-dela de `limit` octets comme dans
    `write_import_events` ; ou None s'il depasse encore la borne : ecarte), reduit ou non."""
    data = _encoded(ev)
    if not limit or len(data) <= limit:
        return data + b"\n", False
    data = reduce_event(ev, limit)
    return (None, False) if data is None else (data + b"\n", True)


def _read_dropped(path: str) -> int:
    try:
        with open(longpath(path), "rb") as fh:
            n = json.loads(fh.read()).get("dropped")
    except (OSError, ValueError, AttributeError):
        return 0
    return n if isinstance(n, int) and n > 0 else 0


def prune_lines(rows: list[dict[str, Any]], days: int, dry_run: bool) -> list[str]:
    """Compte rendu de `prune` (CLI) : une ligne de bilan puis une ligne par session, la plus ancienne d'abord."""
    verb = "a supprimer (dry-run : rien n'est supprime)" if dry_run else "supprimee(s)"
    head = f"retention {days} jours, d'apres l'heure du dernier evenement : {len(rows)} session(s) {verb}"
    return [head] + [f"  {r['client']}/{r['session']} : dernier evenement {r['last_event_iso']}"
                     for r in sorted(rows, key=lambda r: r["last_event_iso"])]


class EventStore:
    """Acces au spool et aux segments d'un dossier AgentWatch."""

    def __init__(self, home: str | os.PathLike[str], config: dict[str, Any] | None = None) -> None:
        self.home_s = os.fspath(home)
        self.config = config or {}
        self.spool_s = os.path.join(self.home_s, SPOOL_DIRNAME)
        self.segments_s = os.path.join(self.home_s, SEGMENTS_DIRNAME)
        self.diagnostics_s = os.path.join(self.home_s, DIAG_DIRNAME)

    # ------------------------------------------------------------------ proprietes Path (analyse)
    @property
    def home(self) -> Path:
        from pathlib import Path as _P
        return _P(self.home_s)

    @property
    def spool(self) -> Path:
        from pathlib import Path as _P
        return _P(self.spool_s)

    @property
    def segments(self) -> Path:
        from pathlib import Path as _P
        return _P(self.segments_s)

    @property
    def diagnostics(self) -> Path:
        from pathlib import Path as _P
        return _P(self.diagnostics_s)

    # ------------------------------------------------------------------ ecriture (chemin chaud)
    def session_dir_str(self, client: str, session_id: str | None) -> str:
        return os.path.join(self.spool_s, client, session_key(session_id))

    def session_dir(self, client: str, session_id: str | None) -> Path:
        from pathlib import Path as _P
        return _P(self.session_dir_str(client, session_id))

    def write_event(self, event: dict[str, Any]) -> str:
        """Ecrit un evenement dans le spool. Leve StoreError si le quota est atteint."""
        client = event.get("client") or "unknown"
        sdir = longpath(self.session_dir_str(client, event.get("session_id")))
        os.makedirs(sdir, exist_ok=True)
        # * Quota par session verifie par echantillonnage (1/16) pour borner le cout du listage.
        max_events = int(self.config.get("max_session_events", 0) or 0)
        if max_events and (os.urandom(1)[0] & 0x0F) == 0:
            count = sum(1 for _ in os.scandir(sdir))
            if count >= max_events:
                raise StoreError(f"quota atteint : {count} evenements dans {os.path.basename(sdir)}")
        ns = event.get("received_time_ns") or time.time_ns()
        name = spool_name(event, ns)
        data = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        max_bytes = int(self.config.get("max_event_bytes", 0) or 0)
        if max_bytes and len(data) > max_bytes:
            raise StoreError(f"evenement trop volumineux : {len(data)} > {max_bytes} octets")
        path = os.path.join(sdir, name)
        atomic_write_bytes(path, data)
        return shortpath(path)

    def write_diagnostic(self, kind: str, detail: dict[str, Any]) -> str | None:
        """Journal d'incidents borne par `max_diagnostics_files` : au-dela, les plus anciens sont supprimes et comptes
        (rotation, voir diagnostics_dropped). Ne leve jamais (dernier recours du hook)."""
        try:
            diag_dir = longpath(self.diagnostics_s)
            os.makedirs(diag_dir, exist_ok=True)
            limit = max(1, int(self.config.get("max_diagnostics_files", 1000) or 1000))
            with os.scandir(diag_dir) as entries:
                names = [e.name for e in entries if e.name.endswith(".json") and not e.name.startswith("_")]
            if len(names) >= limit:
                self._rotate_diagnostics(diag_dir, names, limit)
            ns = time.time_ns()
            path = os.path.join(diag_dir, f"{ns:020d}-{os.getpid()}-{kind}.json")
            payload = {"time_ns": ns, "kind": kind, **detail}
            atomic_write_json(path, payload)
            return shortpath(path)
        except Exception:  # noqa: BLE001 - ! jamais d'exception depuis un hook
            return None

    def _rotate_diagnostics(self, diag_dir: str, names: list[str], limit: int) -> None:
        """Supprime les incidents les plus anciens (un dixieme de la borne en plus, pour ne pas tourner a chaque
        incident) et ajoute leur nombre au compteur. ? Deux rotations simultanees peuvent perdre un increment."""
        excess = len(names) - limit + 1 + limit // 10
        dropped = 0
        for name in sorted(names)[:excess]:     # * nom = heure de l'incident : les plus anciens d'abord
            try:
                os.unlink(os.path.join(diag_dir, name))
                dropped += 1
            except OSError:
                pass
        if dropped:
            path = os.path.join(diag_dir, DIAG_DROPPED_NAME)
            atomic_write_json(path, {"dropped": _read_dropped(path) + dropped, "last_ns": time.time_ns()})

    def diagnostics_dropped(self) -> int:
        """Nombre d'incidents supprimes par la rotation du journal depuis sa creation."""
        return _read_dropped(os.path.join(self.diagnostics_s, DIAG_DROPPED_NAME))

    def write_import_lines(self, client: str, session_id: str | None, lines: list[bytes], summary: dict[str, Any],
                           suffix: str, dropped: int = 0) -> str | None:
        """Lot de lignes deja encodees (`encode_import_event`) -> UN segment de la session, ecrit ligne a ligne (la
        memoire d'un lot est celle de ses lignes, jamais doublee par leur jonction). `summary` : resume des heures des
        evenements gardes (session_index.add) ; `dropped` : evenements ecartes du lot (un diagnostic, comme
        `write_import_events`). Rend le chemin du segment, None s'il n'y a aucune ligne."""
        from agentwatch.collector import session_index as SI
        if dropped:
            self.write_diagnostic("drop", {"client": client, "session_id": session_id, "reason": f"{_REDUCED} (import)",
                                           "count": dropped})
        if not lines:
            return None
        seg_dir = os.path.join(self.segments_s, client, session_key(session_id))
        os.makedirs(longpath(seg_dir), exist_ok=True)
        name = f"segment-{time.time_ns():020d}-{os.getpid()}{suffix}.jsonl"
        atomic_write_bytes(os.path.join(seg_dir, name), lines)
        SI.record_segment(seg_dir, name, sum(len(x) for x in lines), summary)
        return os.path.join(seg_dir, name)

    def write_import_events(self, client: str, session_id: str | None, events: list[dict[str, Any]],
                            suffix: str) -> dict[str, Any]:
        """Lot d'evenements importes (rollouts, transcripts) -> UN segment de la session, dans les bornes du store.

        # * `max_event_bytes` : un evenement trop gros est reduit comme dans le hook (params, chemins, erreur, puis
        #   preuves et metadonnees), sinon ecarte et compte dans un diagnostic. Jamais de StoreError : un import ne
        #   s'arrete pas sur un evenement.
        # * `max_session_events` borne le spool (un fichier par evenement), pas les segments : non applique ici.
        Rend {"path", "written", "reduced", "dropped"}."""
        from agentwatch.collector import session_index as SI
        out: dict[str, Any] = {"path": None, "written": 0, "reduced": 0, "dropped": 0}
        if not events:
            return out
        limit = int(self.config.get("max_event_bytes", 0) or 0)
        lines: list[bytes] = []
        kept: list[dict[str, Any]] = []
        for ev in events:
            data = _encoded(ev)
            if limit and len(data) > limit:
                data = reduce_event(ev, limit)
                if data is None:
                    out["dropped"] += 1
                    continue
                out["reduced"] += 1
            lines.append(data + b"\n")
            kept.append(ev)
        if out["dropped"]:
            self.write_diagnostic("drop", {"client": client, "session_id": session_id, "reason": f"{_REDUCED} (import)",
                                           "count": out["dropped"]})
        if not lines:
            return out
        seg_dir = os.path.join(self.segments_s, client, session_key(session_id))
        os.makedirs(longpath(seg_dir), exist_ok=True)
        name = f"segment-{time.time_ns():020d}-{os.getpid()}{suffix}.jsonl"
        data = b"".join(lines)
        atomic_write_bytes(os.path.join(seg_dir, name), data)
        SI.record_segment(seg_dir, name, len(data), SI.summarize(kept))
        out["path"], out["written"] = os.path.join(seg_dir, name), len(kept)
        return out

    def merge_import_segments(self, client: str, session_id: str | None, suffix: str, max_segments: int = 30,
                              big_bytes: int = MERGE_BIG_SEGMENT_BYTES) -> int:
        """Fusionne les segments d'import `*<suffix>.jsonl` d'une session au-dela de `max_segments` (un suivi en cree
        un par passage). Rend le nombre de segments fusionnes.

        # * Seuls les segments de moins de `big_bytes` sont fusionnes tant qu'il y en a au moins deux : une session
        #   suivie des heures ne reecrit pas tout son historique a chaque fusion. Sinon, tous.
        # * Ecriture atomique du segment fusionne, dedoublonne par event_id, puis suppression des anciens.
        # * En flux : chaque ligne gardee est recopiee telle quelle dans un fichier temporaire du dossier (nom hors du
        #   motif `segment-*.jsonl` : aucun lecteur ne le voit), renomme une fois complet et synchronise. Seuls les
        #   event_id vus et le resume d'index restent en memoire. Constate le 2026-12-11 : garder toutes les lignes puis
        #   leur copie jointe faisait de la fusion le pic de memoire du rattrapage (300 Mo pour un rollout Codex de
        #   647 Mo importe en 41 tranches, 88 Mo pour sa lecture).
        """
        from agentwatch.collector import session_index as SI
        seg_dir = os.path.join(self.segments_s, client, session_key(session_id))
        try:
            with os.scandir(longpath(seg_dir)) as it:
                entries = [e for e in it if e.name.startswith("segment-")]
                sizes = {e.name: e.stat().st_size for e in entries if e.name.endswith(suffix + ".jsonl")}
                leftovers = [e.name for e in entries if e.name.startswith(_MERGE_TMP_PREFIX) and e.name.endswith(_MERGE_TMP_END)
                             and e.stat().st_mtime < time.time() - _MERGE_TMP_STALE_S]
        except OSError:
            return 0
        for n in leftovers:          # * fusion interrompue net (processus tue, coupure) : temporaire jamais relu
            _unlink_quiet(longpath(os.path.join(seg_dir, n)))
        if len(sizes) <= max_segments:
            return 0
        small = sorted(n for n, s in sizes.items() if s < big_bytes)
        names = small if len(small) >= 2 else sorted(sizes)
        times = SI.empty()
        tmp = longpath(os.path.join(seg_dir, f"{_MERGE_TMP_PREFIX}{os.getpid()}-{os.urandom(3).hex()}{suffix}{_MERGE_TMP_END}"))
        # ! O_BINARY : sous Windows, un descripteur ouvert sans ce drapeau est en mode texte
        #   et traduit 0x0A en 0x0D 0x0A, ce qui corromprait les segments JSONL.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        size = 0
        try:
            with os.fdopen(fd, "wb", buffering=_MERGE_BUFFER) as out:
                for line in _merge_lines(seg_dir, names, times):
                    out.write(line)
                    out.write(b"\n")
                    size += len(line) + 1
                if not size:
                    out.write(b"\n")        # * meme contenu qu'avant pour une fusion sans aucune ligne gardee
                    size = 1
                out.flush()
                try:
                    os.fsync(out.fileno())
                except OSError:
                    pass  # ? fsync indisponible sur certains volumes : on garde l'ecriture
            name = f"segment-{time.time_ns():020d}-{os.getpid()}{suffix}.jsonl"
            path_s = longpath(os.path.join(seg_dir, name))
            # ? Sous Windows, un antivirus peut tenir le fichier tout juste ecrit quelques
            #   millisecondes : os.replace echoue alors par PermissionError transitoire.
            for attempt in range(6):
                try:
                    os.replace(tmp, path_s)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except _UnreadableSegment:
            _unlink_quiet(tmp)
            return 0        # ? segment illisible : on ne fusionne pas plutot que de perdre des evenements
        except BaseException:
            _unlink_quiet(tmp)
            raise           # * erreur d'ecriture : propagee comme avant, les segments d'origine restent
        for n in names:
            try:
                os.unlink(longpath(os.path.join(seg_dir, n)))
            except OSError:
                pass
        SI.record_segment(seg_dir, name, size, times)
        return len(names)

    # ------------------------------------------------------------------ lecture (analyse)
    def iter_sessions(self) -> Iterator[tuple[str, str, Path]]:
        """(client, session_key, dossier) pour chaque session presente (spool ou segments)."""
        seen: set[tuple[str, str]] = set()
        for root in (self.spool, self.segments):
            if not root.is_dir():
                continue
            for client_dir in sorted(p for p in root.iterdir() if p.is_dir()):
                for sdir in sorted(p for p in client_dir.iterdir() if p.is_dir()):
                    key = (client_dir.name, sdir.name)
                    if key in seen:
                        continue
                    seen.add(key)
                    yield client_dir.name, sdir.name, sdir

    def read_session_events(self, client: str, skey: str) -> tuple[list[dict[str, Any]], list[str]]:
        """Lit tous les evenements d'une session (segments puis spool). Retourne (events, warnings) ; une lecture
        empechee (OSError) y est un avertissement `ReadFailure` (voir `read_failed`)."""
        events: list[dict[str, Any]] = []
        warnings: list[str] = []
        seg_dir = self.segments / client / skey
        if seg_dir.is_dir():
            for seg in sorted(seg_dir.glob("segment-*.jsonl")):
                buf: list[tuple[int, str]] = []
                chars = 0
                failure: OSError | None = None
                try:
                    with seg.open("r", encoding="utf-8") as fh:
                        for lineno, line in enumerate(fh, 1):
                            line = line.strip()
                            if not line:
                                continue
                            buf.append((lineno, line))
                            chars += len(line)
                            if len(buf) >= _DECODE_LINES or chars >= _DECODE_CHARS:
                                _decode_lines(buf, seg.name, events, warnings)
                                buf, chars = [], 0
                except OSError as exc:
                    failure = exc
                _decode_lines(buf, seg.name, events, warnings)     # * lignes lues avant une erreur : gardees
                if failure is not None:
                    warnings.append(ReadFailure(f"{seg.name}: lecture impossible ({failure})"))
        sdir = self.spool / client / skey
        if sdir.is_dir():
            for f in sorted(sdir.iterdir()):
                if not f.name.endswith(".json") or f.name.startswith("_"):
                    continue
                try:
                    events.append(json.loads(f.read_text(encoding="utf-8")))
                except OSError as exc:
                    warnings.append(ReadFailure(f"{f.name}: evenement illisible ignore ({type(exc).__name__})"))
                except ValueError as exc:
                    warnings.append(f"{f.name}: evenement illisible ignore ({type(exc).__name__})")
        return events, warnings

    def find_session(self, session_id_or_key: str, client: str | None = None) -> list[tuple[str, str]]:
        """Resout un identifiant (complet, prefixe ou cle de dossier) vers [(client, key)]."""
        matches: list[tuple[str, str]] = []
        wanted_key = session_key(session_id_or_key)
        for c, key, _ in self.iter_sessions():
            if client and c != client:
                continue
            if key == wanted_key or key == session_id_or_key or key.startswith(session_id_or_key):
                matches.append((c, key))
        return matches

    # ------------------------------------------------------------------ compaction / retention
    def compact_session(self, client: str, skey: str) -> int:
        """Fusionne les fichiers du spool en un segment JSONL. Retourne le nombre compacte."""
        sdir = self.spool / client / skey
        if not sdir.is_dir():
            return 0
        files = sorted(f for f in sdir.iterdir() if f.name.endswith(".json") and not f.name.startswith("_"))
        if not files:
            return 0
        seg_dir = self.segments / client / skey
        seg_dir.mkdir(parents=True, exist_ok=True)
        # * Nom unique (horodatage + pid) : deux compactions concurrentes produisent deux segments
        #   au lieu de s'ecraser ; un evenement present dans les deux est dedoublonne a l'analyse
        #   par son event_id.
        seg_path = seg_dir / f"segment-{time.time_ns():020d}-{os.getpid()}.jsonl"
        from agentwatch.collector import session_index as SI
        lines: list[bytes] = []
        kept: list[Path] = []
        times = SI.empty()
        for f in files:
            try:
                obj = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # ? fichier illisible : on le laisse en place pour diagnostic
            lines.append(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            kept.append(f)
            if isinstance(obj, dict):
                SI.add_event(times, obj)
        if not lines:
            return 0
        data = b"\n".join(lines) + b"\n"
        atomic_write_bytes(seg_path, data)
        SI.record_segment(str(seg_dir), seg_path.name, len(data), times)
        # * Les originaux ne sont supprimes qu'apres l'ecriture atomique du segment.
        removed = 0
        for f in kept:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def maybe_compact(self, client: str, skey: str, threshold: int) -> int:
        """Compacte si le spool de la session contient au moins `threshold` fichiers."""
        sdir = self.spool / client / skey
        if not sdir.is_dir():
            return 0
        count = 0
        # * Sortie anticipee des que le seuil est atteint : le `with` ferme l'iterateur
        #   scandir meme dans ce cas (sinon ResourceWarning "unclosed scandir iterator").
        with os.scandir(sdir) as entries:
            for entry in entries:
                if entry.name.endswith(".json"):
                    count += 1
                    if count >= threshold:
                        break
        if count >= threshold:
            return self.compact_session(client, skey)
        return 0

    def prune(self, retention_days: int, now: float | None = None, dry_run: bool = False) -> list[dict[str, Any]]:
        """Supprime les sessions dont l'evenement le plus recent (heure d'evenement, jamais la date des fichiers) est
        plus ancien que la retention. `dry_run` : rien n'est supprime, la liste est la meme. Une session sans aucune
        heure, ou dont un fichier est illisible (evenement le plus recent incertain), est gardee.
        Retourne [{client, session, last_event_iso}] des sessions supprimees (ou qui le seraient)."""
        from agentwatch.collector import session_index as SI
        now = time.time() if now is None else now
        cutoff_ns = int((now - retention_days * 86400) * 1e9)
        removed: list[dict[str, Any]] = []
        for client, skey, _ in list(self.iter_sessions()):
            summary = SI.session_summary(self.home_s, client, skey)
            last = SI.newest_ns(summary)
            if not summary["complete"] or last is None or last >= cutoff_ns:
                continue
            if not dry_run:
                self._remove_session(client, skey)
            removed.append({"client": client, "session": skey, "last_event_iso": now_iso(last / 1e9)})
        return removed

    def _remove_session(self, client: str, skey: str) -> None:
        import shutil
        for root in (self.spool_s, self.segments_s):
            d = longpath(os.path.join(root, client, skey))
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)

    def stats(self) -> dict[str, Any]:
        """Statistiques descriptives du stockage (pour doctor). Les fichiers de service (`_index.json`, compteur de
        rotation) comptent dans les octets, pas parmi les evenements, segments ou incidents."""
        out: dict[str, Any] = {"sessions": 0, "spool_files": 0, "segment_files": 0, "bytes": 0, "diagnostics": 0,
                               "diagnostics_dropped": self.diagnostics_dropped()}
        out["sessions"] = sum(1 for _ in self.iter_sessions())
        for root, field, ext in ((self.spool, "spool_files", ".json"), (self.segments, "segment_files", ".jsonl")):
            if root.is_dir():
                for f in root.rglob("*"):
                    if f.is_file():
                        out[field] += 1 if f.name.endswith(ext) and not f.name.startswith("_") else 0
                        try:
                            out["bytes"] += f.stat().st_size
                        except OSError:
                            pass
        out["diagnostics"] = len(self._diagnostic_files())
        return out

    def _diagnostic_files(self) -> list[Path]:
        if not self.diagnostics.is_dir():
            return []
        return [f for f in self.diagnostics.iterdir() if f.name.endswith(".json") and not f.name.startswith("_")]

    def read_diagnostics(self, limit: int = 200) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for f in sorted(self._diagnostic_files(), reverse=True)[:limit]:
            try:
                items.append(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return items
