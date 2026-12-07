// État partagé de l'interface (projets, santé, portée choisie) et sélecteur de portée (période + projet).
import { esc } from "./dom.js";
import { PERIODS, buildHash, NO_PROJECT } from "./shape.js";

const SAVED = "agentwatch.scope";

export const store = {
  projects: [],
  providers: [],
  health: null,
  liveWindowS: 600,
  version: "",
};

/** Projets pour un sélecteur ; les homonymes sont distingués par la fin de leur chemin. */
export function projectOptions() {
  const names = new Map();
  for (const p of store.projects) names.set(p.name, (names.get(p.name) || 0) + 1);
  return [...store.projects]
    .sort((a, b) => (a.id === NO_PROJECT) - (b.id === NO_PROJECT) || String(a.name).localeCompare(String(b.name), "fr"))
    .map((p) => {
      const twin = names.get(p.name) > 1 && p.root;
      const tail = twin ? " · …" + String(p.root).replace(/\\/g, "/").split("/").slice(-3, -1).join("/") : "";
      return [p.id, `${p.name}${tail}`];
    });
}

export const projectName = (id) => store.projects.find((p) => p.id === id)?.name || "";

function saved() {
  try {
    return JSON.parse(localStorage.getItem(SAVED) || "{}");
  } catch {
    return {};
  }
}

/** Portée d'une vue : URL d'abord, puis dernier choix mémorisé, sinon 30 jours sur tous les projets. */
export function scopeFrom(query) {
  const memo = saved();
  const period = PERIODS.some(([id]) => id === query.period) ? query.period : memo.period || "30d";
  const project = query.project ?? memo.project ?? "";
  return { period, project: store.projects.some((p) => p.id === project) ? project : "" };
}

export function rememberScope(scope) {
  try {
    localStorage.setItem(SAVED, JSON.stringify({ period: scope.period, project: scope.project }));
  } catch {
    /* stockage local indisponible : la portée reste dans l'URL */
  }
}

/** Barre de portée : période (boutons radio) et projet. */
export function scopeBar(scope, { periods = true, projects = true } = {}) {
  const periodHtml = periods
    ? `<div class="segmented" role="radiogroup" aria-label="Période">${PERIODS.map(
        ([id, label]) =>
          `<button type="button" role="radio" aria-checked="${scope.period === id}" tabindex="${
            scope.period === id ? 0 : -1
          }" data-period="${id}" class="${
            scope.period === id ? "on" : ""
          }">${esc(label)}</button>`,
      ).join("")}</div>`
    : "";
  const projectHtml = projects
    ? `<label class="field inline"><span>Projet</span><select data-scope-project>${[["", "Tous les projets"], ...projectOptions()]
        .map(([id, label]) => `<option value="${esc(id)}"${id === scope.project ? " selected" : ""}>${esc(label)}</option>`)
        .join("")}</select></label>`
    : "";
  return `<div class="scope">${periodHtml}${projectHtml}</div>`;
}

/** Branche la barre de portée : un changement met à jour l'URL de la vue (et donc la vue). */
export function bindScope(root, route, scope, extra = {}) {
  const apply = (next) => {
    rememberScope(next);
    location.hash = buildHash(route, null, { ...extra, period: next.period, project: next.project });
  };
  for (const button of root.querySelectorAll("[data-period]"))
    button.onclick = () => apply({ ...scope, period: button.dataset.period });
  const radios = [...root.querySelectorAll("[data-period]")];
  for (const button of radios)
    button.onkeydown = (event) => {
      const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      const next = radios[(radios.indexOf(button) + step + radios.length) % radios.length];
      next.focus();
      next.click();
    };
  const project = root.querySelector("[data-scope-project]");
  if (project) project.onchange = () => apply({ ...scope, project: project.value });
}

export const sessionHref = (id) => buildHash("sessions", id);
