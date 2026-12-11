// Flux en direct (Server-Sent Events) avec reconnexion automatique.
// Le navigateur reconnecte seul après une coupure réseau ; un refus (console arrêtée, trop d'onglets) ferme le flux :
// il est alors rouvert avec un délai croissant. Après une reconnexion, l'interface se resynchronise (événements perdus).
import { backoff } from "./shape.js";

const KINDS = ["session", "sessions", "health", "resync"];

export class Live {
  constructor({ onEvent, onState, url = "/api/stream" }) {
    this.onEvent = onEvent;
    this.onState = onState;
    this.url = url;
    this.attempt = 0;
    this.source = null;
    this.timer = null;
    this.connectedOnce = false;
    this.state = "connecting";
  }

  start() {
    this.connect();
    window.addEventListener("online", () => this.reconnectNow());
  }

  setState(state, detail = {}) {
    this.state = state;
    this.onState?.(state, detail);
  }

  connect() {
    clearTimeout(this.timer);
    this.source?.close();
    let source;
    try {
      source = new EventSource(this.url);
    } catch {
      this.schedule();
      return;
    }
    this.source = source;
    source.addEventListener("hello", (event) => {
      const data = parse(event.data);
      const resumed = this.connectedOnce;
      this.connectedOnce = true;
      this.attempt = 0;
      this.setState("live");
      this.onEvent?.("hello", data);
      if (resumed) this.onEvent?.("resync", { reason: "reconnexion" });
    });
    for (const kind of KINDS) source.addEventListener(kind, (event) => this.onEvent?.(kind, parse(event.data)));
    source.onerror = () => {
      if (source !== this.source) return;
      if (source.readyState === EventSource.CLOSED) this.schedule();
      else this.setState("reconnecting", { attempt: this.attempt });
    };
  }

  schedule() {
    const delay = backoff(this.attempt++);
    this.setState(this.attempt > 4 ? "offline" : "reconnecting", { retryMs: delay, attempt: this.attempt });
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.connect(), delay);
  }

  reconnectNow() {
    if (this.state !== "live") {
      this.attempt = 0;
      this.connect();
    }
  }
}

function parse(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}
