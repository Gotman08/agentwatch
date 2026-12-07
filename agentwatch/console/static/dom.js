// Aides DOM et composants d'affichage partagés : échappement, appels API, notifications, rafraîchissement partiel
// (défilement et sections ouvertes conservés), cartes, barres, badges et états vides.
import * as F from "./format.js";

export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const ENTITIES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
export const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ENTITIES[c]);

/** Texte rédigé par l’analyse : échappé, avec le code en ligne entre accents graves rendu en <code> (seule
 * mise en forme reconnue ; le contenu reste échappé). */
export const prose = (value) => esc(value).replace(/`([^`\n]+)`/g, "<code>$1</code>");

// ------------------------------------------------------------------ API
let csrf = "";
export const setCsrf = (token) => (csrf = token);

/** Requête JSON vers la console ; un corps `data` en fait un POST protégé par le jeton de session. */
export async function api(path, data) {
  const options = { credentials: "same-origin" };
  if (data !== undefined)
    Object.assign(options, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-AgentWatch-CSRF": csrf },
      body: JSON.stringify(data),
    });
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error("La console ne répond pas. Est-elle toujours lancée ?");
  }
  let result;
  try {
    result = await response.json();
  } catch {
    throw new Error(`Réponse illisible du serveur (HTTP ${response.status}).`);
  }
  if (!response.ok) throw new Error(result?.error || `Erreur ${response.status}`);
  return result;
}

// ------------------------------------------------------------------ notifications
let toastTimer = null;
export function toast(message, error = false) {
  const box = $("#toast");
  if (!box) return;
  box.textContent = message;
  box.className = "toast" + (error ? " toast-error" : "");
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (box.hidden = true), error ? 9000 : 5000);
}

// ------------------------------------------------------------------ rafraîchissement partiel
/** Remplace le contenu d'un élément en gardant le défilement (fenêtre et zones [data-keep]) et les <details data-key>
 * ouverts : un rafraîchissement en direct ne renvoie jamais l'utilisateur en haut ni ne referme ce qu'il a ouvert. */
export function patch(el, html) {
  if (!el) return;
  const scrollY = window.scrollY;
  const kept = new Map($$("[data-keep]", el).map((n) => [n.dataset.keep, [n.scrollTop, n.scrollLeft]]));
  const opened = new Set($$("details[data-key]", el).filter((d) => d.open).map((d) => d.dataset.key));
  const closed = new Set($$("details[data-key]", el).filter((d) => !d.open).map((d) => d.dataset.key));
  const focusKey = document.activeElement?.closest?.("[data-focus]")?.dataset.focus;
  el.innerHTML = html;
  for (const d of $$("details[data-key]", el)) {
    if (opened.has(d.dataset.key)) d.open = true;
    else if (closed.has(d.dataset.key)) d.open = false;
  }
  for (const n of $$("[data-keep]", el)) {
    const pos = kept.get(n.dataset.keep);
    if (pos) [n.scrollTop, n.scrollLeft] = pos;
  }
  if (focusKey) $(`[data-focus="${CSS.escape(focusKey)}"]`, el)?.focus({ preventScroll: true });
  if (window.scrollY !== scrollY) window.scrollTo({ top: scrollY });
}

// ------------------------------------------------------------------ composants
/** Nombre de tokens court avec la valeur exacte en infobulle. */
export const tok = (value) =>
  `<span class="num" title="${esc(F.tokensExact(value))}">${esc(F.tokens(value))}</span>`;

export const numCell = (text, title = "") => `<span class="num"${title ? ` title="${esc(title)}"` : ""}>${esc(text)}</span>`;

/** Carte de chiffre clé : libellé, valeur (HTML déjà échappé), légende. */
export function card(label, valueHtml, caption = "", { tone = "", hint = "" } = {}) {
  return `<div class="card ${tone ? "card-" + esc(tone) : ""}"><div class="card-label">${esc(label)}${
    hint ? ` <span class="hint" title="${esc(hint)}" aria-label="${esc(hint)}">?</span>` : ""
  }</div><div class="card-value">${valueHtml}</div>${caption ? `<div class="card-caption">${caption}</div>` : ""}</div>`;
}

/** Liste de barres horizontales (shape.bars) ; `fmt` rend la valeur, `extra` une seconde ligne. */
export function barList(items, { fmt = tok, extra = () => "", link = () => "", empty = "Rien à afficher." } = {}) {
  if (!items.length) return `<p class="muted small">${esc(empty)}</p>`;
  return `<ol class="bars">${items
    .map((b) => {
      const href = link(b);
      const name = href ? `<a href="${esc(href)}">${esc(b.label)}</a>` : esc(b.label);
      const more = extra(b);
      return `<li><div class="bar-head"><span class="bar-label" title="${esc(b.label)}">${name}</span><span class="bar-value">${fmt(
        b.value,
        b,
      )}</span></div><div class="bar-track" aria-hidden="true"><span style="width:${Math.max(1, Math.round(b.share * 100))}%"></span></div>${
        more ? `<div class="bar-extra">${more}</div>` : ""
      }</li>`;
    })
    .join("")}</ol>`;
}

const BADGE_ICONS = { ok: "✓", live: "●", warn: "!", error: "✕", pending: "◔", info: "i", off: "○" };

/** Lignes affichées d'emblée dans une longue liste (agents, couloirs, conseils) ; la suite est repliée. */
export const VISIBLE_ROWS = 12;

/** Les `limit` premiers éléments (HTML) tels quels, la suite repliée sous « Afficher N … de plus ». Dans une liste
 * (`list` : "ul" ou "ol"), la suite est un dernier `<li>` qui contient une liste du même type ; sinon (`list: null`),
 * un bloc `<details>`. La clé stable garde son ouverture pendant les rafraîchissements en direct. */
export function collapsed(items, { limit = VISIBLE_ROWS, key, noun, list = "ul", listClass = "" } = {}) {
  if (items.length <= limit) return items.join("");
  const head = items.slice(0, limit).join(""),
    rest = items.slice(limit).join("");
  const summary = `<summary>${esc(`Afficher ${F.plural(items.length - limit, noun)} de plus`)}</summary>`;
  if (!list) return `${head}<details class="more" data-key="${esc(key)}">${summary}${rest}</details>`;
  const inner = `<${list}${listClass ? ` class="${listClass}"` : ""}>${rest}</${list}>`;
  return `${head}<li class="more"><details data-key="${esc(key)}">${summary}${inner}</details></li>`;
}

/** Badge d'état : icône + texte (jamais la couleur seule). */
export const badge = (kind, text) =>
  `<span class="badge badge-${esc(kind)}"><span aria-hidden="true">${BADGE_ICONS[kind] || "•"}</span> ${esc(text)}</span>`;

export function empty(title, detail = "", actions = "") {
  return `<div class="empty"><strong>${esc(title)}</strong>${detail ? `<p>${detail}</p>` : ""}${
    actions ? `<div class="empty-actions">${actions}</div>` : ""
  }</div>`;
}

export function panel(title, body, { aside = "", id = "", note = "" } = {}) {
  return `<section class="panel"${id ? ` id="${esc(id)}"` : ""}><header class="panel-head"><h2>${esc(title)}</h2>${
    aside ? `<div class="panel-aside">${aside}</div>` : ""
  }</header><div class="panel-body">${body}</div>${note ? `<footer class="panel-note">${note}</footer>` : ""}</section>`;
}

/** Bandeau de problèmes de collecte (shape.healthIssues) avec le texte de correction ; sans lien sur la page Santé. */
export function issuesBanner(issues, { link = true } = {}) {
  if (!issues.length) return "";
  const worst = issues.some((i) => i.level === "error") ? "error" : "warn";
  return `<div class="banner banner-${worst}" role="alert"><div class="banner-icon" aria-hidden="true">${
    worst === "error" ? "✕" : "!"
  }</div><div><strong>${issues.length > 1 ? "La collecte demande votre attention" : esc(issues[0].title)}</strong><ul>${issues
    .map(
      (i) =>
        `<li>${issues.length > 1 ? `<b>${esc(i.title)}</b> : ` : ""}${esc(i.detail)}${
          i.fix ? `<br><span class="fix">Correction : ${code(i.fix)}</span>` : ""
        }</li>`,
    )
    .join("")}</ul>${link ? `<a href="#/sante">Voir la santé de la collecte</a>` : ""}</div></div>`;
}

/** Texte avec `commandes` entre accents graves rendues en <code>. */
export const code = (text) =>
  String(text ?? "")
    .split(/(`[^`]+`)/g)
    .map((part) => (part.startsWith("`") && part.endsWith("`") && part.length > 1 ? `<code>${esc(part.slice(1, -1))}</code>` : esc(part)))
    .join("");

/** Sélecteur (<select>) avec libellé visible. */
export function select(id, label, options, value, { all = "" } = {}) {
  const opts = (all ? [["", all]] : []).concat(options);
  return `<label class="field" for="${esc(id)}"><span>${esc(label)}</span><select id="${esc(id)}">${opts
    .map(([v, text]) => `<option value="${esc(v)}"${String(v) === String(value ?? "") ? " selected" : ""}>${esc(text)}</option>`)
    .join("")}</select></label>`;
}

/** Valeur structurée (preuves, paramètres) en liste repliable, bornée. */
export function structured(value, depth = 0) {
  if (value === null || value === undefined) return '<span class="muted">non observé</span>';
  if (typeof value !== "object") return esc(typeof value === "boolean" ? (value ? "oui" : "non") : value);
  const entries = Array.isArray(value) ? value.map((v, i) => [String(i + 1), v]) : Object.entries(value);
  if (!entries.length) return '<span class="muted">vide</span>';
  if (depth > 6) return `<pre>${esc(JSON.stringify(value, null, 2))}</pre>`;
  return `<dl class="tree-data">${entries
    .slice(0, 80)
    .map(([k, v]) =>
      v !== null && typeof v === "object"
        ? `<div><dt>${esc(k.replaceAll("_", " "))}</dt><dd><details${depth < 1 ? " open" : ""}><summary>${
            Array.isArray(v) ? F.plural(v.length, "élément") : F.plural(Object.keys(v).length, "champ")
          }</summary>${structured(v, depth + 1)}</details></dd></div>`
        : `<div><dt>${esc(k.replaceAll("_", " "))}</dt><dd>${structured(v, depth + 1)}</dd></div>`,
    )
    .join("")}${entries.length > 80 ? `<div><dt>…</dt><dd>${F.int(entries.length - 80)} éléments non affichés</dd></div>` : ""}</dl>`;
}

/** Ouvre la boîte de dialogue de détail avec un titre et un contenu HTML. */
export function openDialog(title, html) {
  const dialog = $("#detail");
  $("#detail-title").textContent = title;
  $("#detail-body").innerHTML = html;
  if (!dialog.open) dialog.showModal();
  return $("#detail-body");
}
