// Point d'entrée de l'interface : démarrage, navigation par fragment d'URL, flux en direct et état global.
// Modules ES servis par la console (aucune étape de build, aucune ressource réseau).
import { $, $$, api, esc, setCsrf, toast } from "./dom.js";
import { store } from "./context.js";
import { Live } from "./live.js";
import { healthIssues, parseHash, throttle } from "./shape.js";
import home from "./view-home.js";
import sessions from "./view-sessions.js";
import session from "./view-session.js";
import tokens from "./view-tokens.js";
import mcp from "./view-mcp.js";
import repetitions from "./view-repetitions.js";
import health from "./view-health.js";
import chat from "./view-chat.js";
import map from "./view-map.js";

const VIEWS = { accueil: home, sessions, tokens, mcp, repetitions, sante: health, chat, carte: map };
const TITLES = {
  accueil: "Accueil",
  sessions: "Sessions",
  tokens: "Tokens",
  mcp: "MCP",
  repetitions: "Répétitions",
  sante: "Santé",
  chat: "Chat",
  carte: "Carte",
};
let current = null;

/** Affiche la vue de l'URL ; un simple changement de filtres est confié à la vue déjà montée (pas de remise à zéro). */
async function route() {
  const { route: name, id, query } = parseHash(location.hash);
  const routeName = VIEWS[name] ? name : "accueil";
  const key = `${routeName}/${id || ""}`;
  for (const link of $$(".nav a[data-route]")) {
    if (link.dataset.route === routeName) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (current?.key === key && current.view.onQuery) {
    current.view.onQuery(query);
    return;
  }
  current?.view.destroy?.();
  const main = $("#main");
  main.innerHTML = `<div class="boot">Chargement…</div>`;
  const factory = routeName === "sessions" && id ? session : VIEWS[routeName];
  const view = factory({ main, id, query });
  current = { key, view };
  document.title = `${view.title || TITLES[routeName]} · AgentWatch`;
  try {
    await view.render();
  } catch (error) {
    if (current?.view === view) {
      main.innerHTML = `<div class="empty"><strong>Cette page ne peut pas être affichée.</strong><p>${esc(error.message)}</p></div>`;
      toast(error.message, true);
    }
  }
}

// ------------------------------------------------------------------ direct
const LIVE_LABELS = {
  connecting: "Connexion…",
  live: "En direct",
  reconnecting: "Reconnexion…",
  offline: "Hors ligne",
};

function liveState(state, detail) {
  const box = $("#live");
  box.dataset.state = state;
  const retry = detail?.retryMs ? ` · nouvel essai dans ${Math.round(detail.retryMs / 1000)} s` : "";
  $("#live-label").textContent = LIVE_LABELS[state] + (state === "offline" ? retry : "");
  box.title =
    state === "live"
      ? "Flux en direct actif : les pages se mettent à jour seules."
      : "Flux en direct interrompu : reconnexion automatique.";
}

function showHealthFlag(summary) {
  const issues = healthIssues(summary);
  const flag = $("#health-flag");
  flag.hidden = !issues.length;
  flag.textContent = issues.length ? "!" : "";
  flag.title = issues.map((i) => i.title).join(" · ");
  flag.setAttribute("aria-label", issues.length ? `${issues.length} problème(s) de collecte` : "");
}

const refreshProjects = throttle(async () => {
  try {
    store.projects = await api("/api/projects");
  } catch {
    /* la liste reste celle du dernier chargement */
  }
}, 15000);

function onLive(kind, data) {
  if ((kind === "hello" || kind === "health") && data) {
    store.health = kind === "hello" ? data.health : data;
    showHealthFlag(store.health);
  }
  if (kind === "session" || kind === "sessions") refreshProjects();
  current?.view.onLive?.(kind, data);
}

// ------------------------------------------------------------------ démarrage
async function boot() {
  $("#detail-close").onclick = () => $("#detail").close();
  $("#detail").addEventListener("click", (event) => {
    if (event.target === $("#detail")) $("#detail").close();
  });
  try {
    const d = await api("/api/bootstrap");
    setCsrf(d.csrf);
    Object.assign(store, {
      projects: d.projects || [],
      providers: d.providers || [],
      liveWindowS: d.live_window_s || 600,
      version: d.version || "",
    });
  } catch (error) {
    $("#main").innerHTML = `<div class="empty"><strong>La console ne répond pas.</strong><p>${esc(
      error.message,
    )}</p><p>Relancez <code>agentwatch start</code> puis rechargez cette page.</p></div>`;
    liveState("offline");
    return;
  }
  window.addEventListener("hashchange", route);
  new Live({ onEvent: onLive, onState: liveState }).start();
  await route();
}

boot();
