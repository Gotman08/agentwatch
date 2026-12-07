"""Evenements serveur (Server-Sent Events) : sessions mises a jour, sante modifiee, battement regulier.

# * Une file bornee par client : un client lent perd des evenements (il recoit "resync" et recharge ses donnees),
#   il ne bloque jamais la console. Nombre de clients borne (un fil par flux ouvert).
# * Les changements de sessions sont lus dans la base (dates de lecture et d'analyse) par la boucle de maintenance :
#   un seul point de detection, quel que soit l'ecrivain (lecteur, analyse, reanalyse demandee).
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Any

from .storage import ConsoleDB, encode

HEARTBEAT_S = 15.0
MAX_CLIENTS = 16
QUEUE_SIZE = 256
# * Au-dela, un seul evenement "sessions" (liste d'identifiants tronquee) remplace les evenements unitaires.
MAX_SESSION_EVENTS = 50
CLOSED = object()


class TooManyClients(Exception):
    pass


class Subscription:
    def __init__(self, size: int):
        self.queue: queue.Queue[Any] = queue.Queue(size)
        self.lost = False

    def get(self, timeout: float) -> Any:
        """Prochain evenement (kind, data), None au bout du delai, CLOSED a l'arret de la console."""
        try:
            return self.queue.get(timeout=timeout)
        except queue.Empty:
            return None


class EventBus:
    def __init__(self, max_clients: int = MAX_CLIENTS, queue_size: int = QUEUE_SIZE):
        self.max_clients, self.queue_size = max_clients, queue_size
        self.lock = threading.Lock()
        self.subscribers: list[Subscription] = []
        self.closed = False
        self.sent = 0

    def subscribe(self) -> Subscription:
        with self.lock:
            if self.closed:
                raise TooManyClients("Console en cours d'arret.")
            if len(self.subscribers) >= self.max_clients:
                raise TooManyClients(f"Trop de flux ouverts ({self.max_clients}). Fermez des onglets de la console.")
            sub = Subscription(self.queue_size)
            self.subscribers.append(sub)
            return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self.lock:
            if sub in self.subscribers:
                self.subscribers.remove(sub)

    def publish(self, kind: str, data: Any) -> None:
        with self.lock:
            subscribers = list(self.subscribers)
            self.sent += 1
        for sub in subscribers:
            try:
                sub.queue.put_nowait((kind, data))
            except queue.Full:
                sub.lost = True

    def close(self) -> None:
        with self.lock:
            self.closed = True
            subscribers, self.subscribers = self.subscribers, []
        for sub in subscribers:
            while True:
                try:
                    sub.queue.put_nowait(CLOSED)
                    break
                except queue.Full:
                    try:
                        sub.queue.get_nowait()
                    except queue.Empty:
                        pass

    def clients(self) -> int:
        with self.lock:
            return len(self.subscribers)


def frame(kind: str, data: Any) -> bytes:
    """Un evenement SSE : `event:` puis une ligne `data:` JSON (jamais de saut de ligne dans un JSON compact)."""
    return f"event: {kind}\ndata: {encode(data)}\n\n".encode("utf-8")


def heartbeat() -> bytes:
    return f": battement {time.time_ns()}\n\n".encode("ascii")


SESSION_EVENT_FIELDS = ("id,project,project_name,client,label,revision,analysed_revision,last_ns,changed_ns,"
                        "analysed_ns,calls,errors,error")


class SessionWatch:
    """Sessions lues ou analysees depuis le dernier passage (dates changed_ns / analysed_ns de la base).

    # ! Une date est prise avant la fin de sa transaction (lot de lecture jusqu'a 1,5 s) : la fenetre relue recule de
    #   LAG_NS et chaque session n'est publiee que si son etat (revisions, erreur, derniere observation, date
    #   d'analyse) a change. La date d'analyse en fait partie : une reanalyse demandee (Recalculer, avis sur un
    #   signalement) republie la meme revision, et la page doit pourtant se mettre a jour.
    """

    LAG_NS = 5_000_000_000

    def __init__(self, db: ConsoleDB):
        self.db = db
        self.mark = time.time_ns()
        self.seen: dict[str, tuple[Any, ...]] = {}

    def changes(self) -> list[dict[str, Any]]:
        since = self.mark - self.LAG_NS
        with self.db.connect() as conn:
            rows = conn.execute(f"SELECT {SESSION_EVENT_FIELDS} FROM sessions WHERE changed_ns>? OR analysed_ns>? "
                                "ORDER BY MAX(changed_ns,analysed_ns)", (since, since)).fetchall()
        out = []
        for row in rows:
            r = dict(row)
            self.mark = max(self.mark, r["changed_ns"] or 0, r["analysed_ns"] or 0)
            state = (r["revision"], r["analysed_revision"], r["error"], r["last_ns"], r["analysed_ns"])
            if self.seen.get(r["id"]) == state:
                continue
            self.seen[r["id"]] = state
            r["pending"] = r["revision"] != r["analysed_revision"]
            out.append(r)
        return out

    def publish(self, bus: EventBus) -> int:
        changed = self.changes()
        if len(changed) > MAX_SESSION_EVENTS:
            bus.publish("sessions", {"count": len(changed), "ids": [r["id"] for r in changed[-MAX_SESSION_EVENTS:]]})
        else:
            for row in changed:
                bus.publish("session", row)
        return len(changed)


def health_signature(health: dict[str, Any]) -> str:
    """Ce qui change vraiment l'etat affiche : etats et erreurs, pas les horodatages ni les compteurs."""
    collector = health.get("collector") or {}
    embedded = health.get("embedded_collector") or {}
    reader = health.get("reader") or {}
    analysis = health.get("analysis") or {}
    clients = health.get("collection") or []
    return encode({
        "collector": [collector.get("running"), collector.get("alive"), collector.get("last_error"), collector.get("error")],
        "embedded": [embedded.get("running"), embedded.get("error")],
        "collection": [[c.get("client"), c.get("state"), c.get("error")] for c in clients if isinstance(c, dict)],
        "reader": [reader.get("state"), reader.get("errors")],
        "analysis": [analysis.get("last_error"), bool(analysis.get("pending"))],
        "error": health.get("error")})


def health_event(health: dict[str, Any]) -> dict[str, Any]:
    """Resume publie dans le flux ; le detail reste sur /api/health."""
    collector = health.get("collector") or {}
    return {"collector": {k: collector.get(k) for k in ("running", "alive", "last_error", "error")},
            "embedded_collector": health.get("embedded_collector"),
            "collection": [{k: c.get(k) for k in ("client", "state", "detail_fr", "fix_fr", "error")}
                           for c in health.get("collection") or [] if isinstance(c, dict)],
            "reader": (health.get("reader") or {}).get("state"),
            "pending_analysis": (health.get("analysis") or {}).get("pending"), "error": health.get("error")}
