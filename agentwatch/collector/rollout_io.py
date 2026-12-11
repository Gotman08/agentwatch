"""Fichiers de rollouts Codex : texte (`.jsonl`) ou compresses par Codex (`.jsonl.zst`), toujours lus en flux.

# * Constate le 2026-12-07 : Codex compresse ses rollouts inactifs depuis quelques jours en `.jsonl.zst` (une trame
#   zstd par fichier) et retire le `.jsonl` ; les 251 rollouts de ~/.codex/sessions l'etaient tous, dont les 68 deja
#   importes en `.jsonl`. La date de modification du `.zst` reste celle du `.jsonl` d'origine (souvent figee a sa
#   creation sous Windows : anterieure a la derniere ligne pour 201 sur 251) ; sa date de creation est celle de la
#   compression, posterieure a la derniere ligne pour 251 sur 251 (6 jours au moins).
# * Un rollout est designe par son nom LOGIQUE `rollout-...-<fil>.jsonl`, compresse ou non, et ses octets (offsets)
#   sont ceux du contenu DECOMPRESSE : un fil lu en `.jsonl` puis compresse reprend au meme octet, et une source
#   enregistree avant la compression designe toujours la meme ligne.
# ! Jamais un fichier entier en memoire : decompression en flux ; reprendre a un octet = decompresser et jeter
#   jusqu'a lui.
# * Decompression : `compression.zstd` (Python 3.14+), sinon le paquet facultatif `zstandard` ; sans l'un ni l'autre,
#   un `.jsonl.zst` est ignore avec une raison lisible (`zstd_support()`, montree par doctor).
"""

from __future__ import annotations

import calendar
import glob
import io
import json
import os
import re
import threading
from typing import IO, Any

PLAIN_SUFFIX = ".jsonl"
ZST_SUFFIX = ".zst"
_CHUNK = 1 << 20
_TS_RE = re.compile(rb'^\{\s*"timestamp"\s*:\s*"([^"]{1,40})"')
_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?Z$")
_TAIL_CACHE_MAX = 2048
_tail_cache: dict[tuple[str, int, int], int | None] = {}
_backend: tuple[str, Any] | None | bool = False      # * False : pas encore cherche ; None : aucun decompresseur


class ZstdUnavailable(OSError):
    """Rollout compresse illisible faute de decompresseur zstd (raison lisible dans le message)."""


class ZstdCorrupt(OSError):
    """Rollout compresse endommage (trame corrompue, fichier tronque) : le contenu rendu avant l'erreur reste valable.
    Une OSError : chaque lecteur la traite deja comme un fichier illisible."""


def iso_to_ns(ts: Any) -> int | None:
    """'2026-09-19T09:45:52.752Z' -> nanosecondes depuis l'epoque (UTC). None si le format differe."""
    if not isinstance(ts, str):
        return None
    m = _ISO_RE.match(ts)
    if not m:
        return None
    secs = calendar.timegm((int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6)), 0, 0, 0))
    frac = (m.group(7) or "0").ljust(9, "0")[:9]
    return secs * 1_000_000_000 + int(frac)


# --------------------------------------------------------------------------- noms
def is_compressed(path: str) -> bool:
    return str(path).lower().endswith(PLAIN_SUFFIX + ZST_SUFFIX)


def logical_name(path: str) -> str:
    """Nom ou chemin logique d'un rollout : `.jsonl`, que le fichier soit compresse ou non."""
    return path[: -len(ZST_SUFFIX)] if is_compressed(path) else path


def state_key(path: str) -> str:
    """Cle de l'etat d'import : chemin logique normalise. Le meme fil garde sa cle une fois compresse."""
    return os.path.normcase(os.path.abspath(logical_name(path)))


def variants(path: str) -> tuple[str, str]:
    """(chemin texte, chemin compresse) d'un rollout, quel que soit celui donne."""
    plain = logical_name(path)
    return plain, plain + ZST_SUFFIX


def existing(path: str) -> str | None:
    """Fichier present pour ce rollout : le texte d'abord (seul Codex y ecrit encore), sinon le compresse."""
    for p in variants(path):
        if os.path.isfile(p):
            return p
    return None


def rollouts_in(directory: str, pattern: str = "rollout-*") -> list[str]:
    """Rollouts d'un dossier (motif glob relatif accepte : `*/*/*/rollout-*`), un par fil : quand le `.jsonl` et le
    `.jsonl.zst` coexistent (compression en cours, ou fil repris), le `.jsonl` fait foi."""
    found: dict[str, str] = {}
    for suffix in (PLAIN_SUFFIX + ZST_SUFFIX, PLAIN_SUFFIX):     # * le texte, lu en dernier, remplace le compresse
        for p in glob.glob(os.path.join(directory, pattern + suffix)):
            found[state_key(p)] = p
    return list(found.values())


# --------------------------------------------------------------------------- decompression
def _find_backend() -> tuple[str, Any] | None:
    global _backend
    if _backend is False:
        try:
            from compression import zstd as std_zstd      # type: ignore[import-not-found]
            _backend = ("compression.zstd", std_zstd)
        except ImportError:
            try:
                import zstandard                          # type: ignore[import-not-found]
                _backend = ("zstandard", zstandard)
            except ImportError:
                _backend = None
    return _backend if _backend else None


def zstd_support() -> tuple[bool, str]:
    """(lisible, explication en francais) : les rollouts `.jsonl.zst` peuvent-ils etre lus ici ?"""
    found = _find_backend()
    if found is None:
        return False, ("rollouts Codex compresses (.jsonl.zst) ignores : ni compression.zstd (Python 3.14+) ni le paquet "
                       "zstandard ne sont disponibles ; installer `pip install zstandard` ou passer a Python 3.14")
    name, mod = found
    version = getattr(mod, "__version__", None)
    return True, f"rollouts Codex compresses (.jsonl.zst) lus en flux par {name}" + (f" {version}" if version else "")


class _Guarded(io.RawIOBase):
    """Flux decompresse dont les erreurs de decodage (EOFError d'un fichier tronque, ZstdError d'une trame corrompue :
    ni l'une ni l'autre n'est une OSError) deviennent ZstdCorrupt."""

    def __init__(self, inner: Any, errors: tuple[type[BaseException], ...], name: str) -> None:
        super().__init__()
        self._inner, self._errors, self._name = inner, errors, name
        # * `read1` : un morceau a la fois ; `read(n)` perdrait tout ce qu'il a decompresse avant l'erreur.
        self._read = getattr(inner, "read1", None) or inner.read

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        try:
            data = self._read(len(b))
        except self._errors as exc:
            raise ZstdCorrupt(f"{self._name} : contenu compresse endommage ({type(exc).__name__}: {str(exc)[:160]})") from exc
        n = len(data)
        b[:n] = data
        return n

    def close(self) -> None:
        if not self.closed:
            try:
                self._inner.close()
            finally:
                super().close()


_FRAME_INPUT = 1 << 16      # * octets compresses lus a la fois dans le fichier
# * Octets compresses donnes a la fois au paquet zstandard, dont `decompress` n'a pas de taille de sortie maximale :
#   la sortie d'un appel reste bornee (taux de compression x 1 Ko, quelques dizaines de Mo au pire pour du contenu
#   tres repetitif au lieu de 2 Go avec 64 Ko), et une trame corrompue ne fait perdre que la sortie d'un morceau.
_FRAME_SLICE = 1 << 10


class _ZstandardFrames(io.RawIOBase):
    """Contenu d'un `.jsonl.zst` decompresse par le paquet zstandard, trame apres trame (`decompressobj`). Son
    `stream_reader` rend la fin d'un fichier tronque sans aucune erreur (constate avec zstandard 0.26) : ici, une trame
    commencee et pas finie a la fin du fichier leve EOFError, comme compression.zstd, apres tout le contenu decompresse.
    Une trame corrompue leve l'erreur du paquet (ZstdError) apres le contenu des morceaux precedents : la sortie du
    morceau fautif (`_FRAME_SLICE` octets compresses) est perdue."""

    def __init__(self, mod: Any, raw: IO[bytes]) -> None:
        super().__init__()
        self._dctx, self._raw = mod.ZstdDecompressor(), raw
        self._frame: Any = None          # * trame en cours (None : entre deux trames)
        self._in, self._ipos = b"", 0    # * octets compresses lus et pas encore donnes au paquet
        self._out, self._pos = b"", 0    # * sortie decompressee pas encore rendue
        self._ended = False

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        data = self.read1(len(b))
        b[:len(data)] = data
        return len(data)

    def read1(self, n: int = -1) -> bytes:
        """Au plus `n` octets deja decompresses (sans tampon intermediaire : `_Guarded` lit par `read1`)."""
        while self._pos >= len(self._out) and not self._ended:
            self._decompress_more()
        end = len(self._out) if n is None or n < 0 else self._pos + n
        data = self._out[self._pos:end]
        self._pos += len(data)
        return data

    def _decompress_more(self) -> None:
        if self._ipos >= len(self._in):
            self._in, self._ipos = self._raw.read(_FRAME_INPUT), 0
            if not self._in:
                self._ended = True
                if self._frame is not None:
                    raise EOFError("fichier tronque : la derniere trame zstd n'est pas complete")
                return
        if self._frame is None:
            self._frame = self._dctx.decompressobj()
        data = self._in[self._ipos:self._ipos + _FRAME_SLICE]
        self._ipos += len(data)
        self._out, self._pos = self._frame.decompress(data), 0
        if self._frame.eof:
            # * Fin de trame dans ce morceau : la suite du morceau commence la trame suivante.
            self._in, self._ipos, self._frame = self._frame.unused_data + self._in[self._ipos:], 0, None

    def close(self) -> None:
        if not self.closed:
            try:
                self._raw.close()
            finally:
                super().close()


def _decode_errors(mod: Any) -> tuple[type[BaseException], ...]:
    err = getattr(mod, "ZstdError", None)
    return (EOFError, err) if isinstance(err, type) and issubclass(err, BaseException) else (EOFError,)


def open_rollout(path: str) -> IO[bytes]:
    """Flux binaire du contenu d'un rollout (decompresse en flux pour `.jsonl.zst`). Leve ZstdUnavailable ou OSError ;
    un `.jsonl.zst` endommage leve ZstdCorrupt a la lecture, apres le contenu lisible."""
    if not is_compressed(path):
        return open(path, "rb")
    found = _find_backend()
    if found is None:
        raise ZstdUnavailable(zstd_support()[1])
    name, mod = found
    label = os.path.basename(path)
    if name == "compression.zstd":
        return io.BufferedReader(_Guarded(mod.open(path, "rb"), _decode_errors(mod), label), _CHUNK)
    raw = open(path, "rb")
    try:
        return io.BufferedReader(_Guarded(_ZstandardFrames(mod, raw), _decode_errors(mod), label), _CHUNK)
    except Exception:
        raw.close()
        raise


def _discard(fh: IO[bytes], n: int) -> int:
    """Lit et jette `n` octets du flux ; rend le nombre reellement lu (moins a la fin du contenu)."""
    done = 0
    while done < n:
        chunk = fh.read(min(_CHUNK, n - done))
        if not chunk:
            break
        done += len(chunk)
    return done


def skip_to(fh: IO[bytes], offset: int) -> int:
    """Avance un flux tout juste ouvert jusqu'a `offset` octets de contenu ; rend la position atteinte (plus petite si
    le contenu est plus court : rollout tronque ou remplace). Un fichier texte se positionne directement ; un flux
    compresse est decompresse et jete jusqu'a l'octet voulu."""
    if offset <= 0:
        return 0
    if isinstance(fh, io.BufferedReader) and isinstance(getattr(fh, "raw", None), io.FileIO):
        reached = min(offset, os.fstat(fh.fileno()).st_size)
        fh.seek(reached)
        return reached
    return _discard(fh, offset)


class LineCursor:
    """Lignes d'un rollout compresse relues a des offsets croissants (sources d'appels relues dans l'ordre) : le flux
    n'est decompresse qu'une fois jusqu'a la derniere ligne demandee, et non une fois par ligne. La meme ligne
    redemandee (debut et fin d'un appel, plusieurs evenements d'une ligne) est rendue sans relire ; un offset en
    arriere rouvre le flux. `close()` le ferme (le ramasse-miettes aussi, avec son detenteur)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._fh: IO[bytes] | None = None
        self._pos = 0
        self._last: tuple[int, int, bytes] | None = None     # * (offset, borne, ligne) de la derniere lecture

    def line_at(self, offset: int, max_bytes: int) -> bytes:
        if self._last is not None and self._last[:2] == (offset, max_bytes):
            return self._last[2]
        if self._fh is None or offset < self._pos:
            self.close()
            self._fh, self._pos = open_rollout(self.path), 0
        if offset > self._pos:
            self._pos += _discard(self._fh, offset - self._pos)
        if self._pos != offset:
            return b""
        raw = self._fh.readline(max_bytes)
        self._pos += len(raw)
        self._last = (offset, max_bytes, raw)
        return raw

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def open_at(path: str, offset: int) -> tuple[IO[bytes], int]:
    """Rollout ouvert et positionne a `offset` (octets du contenu) : (flux, position atteinte)."""
    fh = open_rollout(path)
    try:
        return fh, skip_to(fh, offset)
    except BaseException:
        fh.close()
        raise


# * Flux compresses mis de cote entre deux passages bornes (rattrapage d'un gros `.jsonl.zst` par tranches) : sans eux,
#   chaque tranche redecompresserait le fichier depuis le debut (647 Mo par tranches de 16 Mo : 41 tranches, 26 s de
#   decompression jetee). Deux au plus, fermes des qu'ils ne servent plus.
_PARKED: dict[str, tuple[list[int], int, IO[bytes]]] = {}
_PARKED_MAX = 2
_PARK_LOCK = threading.Lock()


def park(path: str, sig: list[int], pos: int, fh: IO[bytes]) -> None:
    """Garde le flux `fh` ouvert a l'octet `pos` du contenu, pour `resume_at` au passage suivant."""
    closing = []
    with _PARK_LOCK:
        old = _PARKED.pop(path, None)
        if old is not None and old[2] is not fh:
            closing.append(old[2])
        _PARKED[path] = (list(sig), pos, fh)
        while len(_PARKED) > _PARKED_MAX:
            closing.append(_PARKED.pop(next(iter(_PARKED)))[2])
    for f in closing:
        f.close()


def resume_at(path: str, offset: int, sig: list[int]) -> IO[bytes] | None:
    """Flux mis de cote pour ce fichier, s'il est inchange et exactement a `offset` ; sinon None (et il est ferme)."""
    with _PARK_LOCK:
        hit = _PARKED.pop(path, None)
    if hit is None:
        return None
    if hit[0] == list(sig) and hit[1] == offset:
        return hit[2]
    hit[2].close()
    return None


def close_parked() -> None:
    """Ferme les flux mis de cote (arret du collecteur : aucun fichier ne reste ouvert)."""
    with _PARK_LOCK:
        held = [v[2] for v in _PARKED.values()]
        _PARKED.clear()
    for fh in held:
        fh.close()


def read_line_at(path: str, offset: int, max_bytes: int) -> bytes:
    """La ligne qui commence a `offset` (octets du contenu), bornee a `max_bytes` ; b"" au-dela de la fin."""
    fh, reached = open_at(path, offset)
    with fh:
        return fh.readline(max_bytes) if reached == offset else b""


# --------------------------------------------------------------------------- dates
def signature(path: str) -> list[int]:
    """[taille, date de modification en ns] du fichier sur disque : inchangee -> rien de nouveau a lire."""
    st = os.stat(path)
    return [int(st.st_size), int(st.st_mtime_ns)]


def compressed_at_ns(path: str) -> int | None:
    """Heure de creation d'un `.jsonl.zst` (= heure de la compression : son contenu etait complet), si le systeme la donne."""
    if not is_compressed(path):
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    birth_ns = getattr(st, "st_birthtime_ns", None)           # * Windows ; macOS : st_birthtime ; Linux : aucune
    if isinstance(birth_ns, int):
        return birth_ns
    birth = getattr(st, "st_birthtime", None)
    return int(birth * 1e9) if isinstance(birth, (int, float)) else None


def line_ns(raw: bytes) -> int | None:
    """Horodatage d'une ligne de rollout, lu dans son debut quand il y figure (sinon dans la ligne entiere)."""
    m = _TS_RE.match(raw)
    if m:
        return iso_to_ns(m.group(1).decode("ascii", "replace"))
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return iso_to_ns(obj.get("timestamp")) if isinstance(obj, dict) else None


def _tail_ns_plain(path: str) -> int | None:
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        for span in (65_536, 1_048_576, 8_388_608):
            fh.seek(max(0, size - span))
            lines = fh.read(min(size, span)).split(b"\n")[:-1]    # * sans la ligne en cours d'ecriture
            if span < size:
                lines = lines[1:]                                   # * ni la ligne coupee par le debut du bloc
            for raw in reversed(lines):
                ns = line_ns(raw)
                if ns:
                    return ns
            if span >= size:
                break
    return None


def _tail_ns_stream(path: str) -> int | None:
    last = None
    with open_rollout(path) as fh:
        for raw in fh:
            if raw.endswith(b"\n"):
                last = line_ns(raw) or last
    return last


def last_line_ns(path: str) -> int | None:
    """Horodatage de la derniere ligne complete d'un rollout. Texte : fin du fichier seulement. Compresse : le flux
    entier une fois, puis memorise tant que le fichier ne change pas (taille, date)."""
    try:
        if not is_compressed(path):
            return _tail_ns_plain(path)
        sig = signature(path)
        key = (state_key(path), sig[0], sig[1])
        if key not in _tail_cache:
            if len(_tail_cache) >= _TAIL_CACHE_MAX:
                _tail_cache.clear()
            _tail_cache[key] = _tail_ns_stream(path)
        return _tail_cache[key]
    except OSError:
        return None
