// Calculs du Gantt (sans DOM) : fenêtre visible, zoom, défilement, graduations, couloirs par agent, pistes des
// appels parallèles, recherche de l'intervalle survolé et budget de temps par couloir.
// Temps internes en millisecondes relatives à l'origine de la session (les ns dépassent la précision des nombres JS).
import { clock, clockMs, duration, bytes, tokens, int } from "./format.js";

export const MIN_SPAN_MS = 100;
export const MAX_TRACKS = 4;
export const STEPS_MS = [
  1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 15000, 30000, 60000, 120000, 300000, 600000, 900000,
  1800000, 3600000, 7200000, 10800000, 21600000, 43200000, 86400000, 172800000, 604800000,
];
export const FAILED = new Set(["error", "timeout", "denied", "failure"]);
export const CATEGORIES = {
  read: { label: "Lecture", color: "#56B4E9" },
  search: { label: "Recherche", color: "#0072B2" },
  list: { label: "Liste", color: "#88CCEE" },
  edit: { label: "Modification", color: "#009E73" },
  write: { label: "Écriture", color: "#117733" },
  shell: { label: "Shell", color: "#E69F00" },
  mcp: { label: "MCP", color: "#CC79A7" },
  agent: { label: "Sous-agent", color: "#882255" },
  web: { label: "Web", color: "#44AA99" },
  other: { label: "Autre", color: "#999999" },
  unknown: { label: "Inconnu", color: "#BBBBBB" },
};
export const REQUEST_COLOR = "#6A5ACD";
export const BUDGET = [
  ["model_ms", "Modèle", "#6A5ACD"],
  ["tool_ms", "Outils", "#E69F00"],
  ["wait_ms", "Attente", "#56B4E9"],
  ["failed_ms", "Échecs", "#D55E00"],
  ["pre_exec_ms", "Avant exécution", "#CC79A7"],
  ["idle_ms", "Inactif", "#C8CDD3"],
];

export const category = (name) => CATEGORIES[name] || CATEGORIES.other;

// ------------------------------------------------------------------ fenêtre visible
/** Bornes permises de la fenêtre : la session avec 1 % de marge, au moins MIN_SPAN_MS. */
export function limits(total) {
  const span = Math.max(0, Number(total) || 0),
    pad = span * 0.01;
  let lo = -pad,
    hi = span + pad;
  if (hi - lo < MIN_SPAN_MS) {
    const mid = (lo + hi) / 2;
    lo = mid - MIN_SPAN_MS / 2;
    hi = mid + MIN_SPAN_MS / 2;
  }
  return { lo, hi };
}

/** Fenêtre ramenée dans les bornes, largeur entre MIN_SPAN_MS et toute la session. */
export function clampView(view, total) {
  const { lo, hi } = limits(total);
  const width = view.end - view.start;
  const span = Math.min(Number.isFinite(width) ? Math.max(width, MIN_SPAN_MS) : Infinity, hi - lo);
  let start = Number.isFinite(view.start) ? view.start : lo;
  if (start < lo) start = lo;
  if (start + span > hi) start = hi - span;
  return { start, end: start + span };
}

export const fullView = (total) => {
  const { lo, hi } = limits(total);
  return { start: lo, end: hi };
};

export const isFullView = (view, total) => {
  const { lo, hi } = limits(total);
  return view.end - view.start >= (hi - lo) * 0.999;
};

/** Zoom de facteur `factor` (< 1 : rapproche) autour de l'instant `anchor`, qui garde sa place à l'écran. */
export function zoomAt(view, factor, anchor, total) {
  const span = view.end - view.start;
  const { lo, hi } = limits(total);
  const next = Math.min(Math.max(span * factor, MIN_SPAN_MS), hi - lo);
  const ratio = span > 0 ? Math.min(1, Math.max(0, (anchor - view.start) / span)) : 0.5;
  const start = anchor - ratio * next;
  return clampView({ start, end: start + next }, total);
}

export const panBy = (view, delta, total) =>
  clampView({ start: view.start + delta, end: view.end + delta }, total);

/** Suivi du direct : la fenêtre garde sa largeur et colle à la fin de la session. */
export function followEnd(view, total) {
  const { hi } = limits(total);
  const span = view.end - view.start;
  return clampView({ start: hi - span, end: hi }, total);
}

/** Facteur de zoom d'un cran de molette (deltaMode : pixels, lignes ou pages). */
export function wheelFactor(deltaY, deltaMode = 0) {
  const px = deltaMode === 1 ? deltaY * 16 : deltaMode === 2 ? deltaY * 400 : deltaY;
  return Math.exp(Math.max(-600, Math.min(600, px)) * 0.0015);
}

export const timeToX = (t, view, width) => ((t - view.start) / (view.end - view.start)) * width;
export const xToTime = (x, view, width) => view.start + (x / Math.max(1, width)) * (view.end - view.start);

// ------------------------------------------------------------------ graduations
export function tickStep(span, maxTicks) {
  return STEPS_MS.find((step) => span / step <= maxTicks) ?? STEPS_MS[STEPS_MS.length - 1];
}

/** Graduations alignées sur l'heure locale (`tzOffsetMin` = Date#getTimezoneOffset). */
export function ticks(view, originMs, width, { minPx = 96, tzOffsetMin = 0 } = {}) {
  const span = view.end - view.start;
  const step = tickStep(span, Math.max(2, Math.floor(width / minPx)));
  const shift = tzOffsetMin * 60000;
  const first = Math.ceil((originMs + view.start - shift) / step) * step + shift;
  const out = [];
  for (let abs = first; abs <= originMs + view.end && out.length < 500; abs += step)
    out.push({ t: abs - originMs, abs, step });
  return out;
}

/** Libellé d'une graduation selon le pas : HH:MM:SS,mmm sous la seconde, HH:MM:SS, HH:MM, puis jj/mm (aussi à
 * minuit dès un pas d'une heure, pour situer les jours d'une longue session). */
export function tickLabel(abs, step) {
  if (step < 1000) return clockMs(abs);
  if (step < 60000) return clock(abs);
  const d = new Date(abs);
  const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  const midnight = d.getHours() === 0 && d.getMinutes() === 0;
  if (step < 86400000 && !(step >= 3600000 && midnight)) return hm;
  return `${String(d.getDate()).padStart(2, "0")}/${String(d.getMonth() + 1).padStart(2, "0")}`;
}

// ------------------------------------------------------------------ couloirs
const num = (v) => (v === null || v === undefined || v === "" ? null : Number(v));

/** Origine (ns) et durée (ms) d'un ensemble d'intervalles : bornes de l'API, sinon calculées. */
export function boundsOf(items, bounds) {
  let lo = num(bounds?.[0]),
    hi = num(bounds?.[1]);
  if (lo === null || hi === null) {
    for (const item of items) {
      const s = num(item.start_ns) ?? num(item.end_ns),
        e = num(item.end_ns) ?? s;
      if (s === null) continue;
      lo = lo === null ? s : Math.min(lo, s);
      hi = hi === null ? e : Math.max(hi, e);
    }
  }
  if (lo === null) return { originNs: 0, total: 0 };
  return { originNs: lo, total: Math.max(0, (hi - lo) / 1e6) };
}

/** Bornes du Gantt : celles des intervalles étendues à toute la session (premier et dernier événement), pour que
 * « Toute la session » couvre aussi les moments sans appel ni requête. Valeurs en ns (nombres ou chaînes). */
export function sessionBounds(bounds, session) {
  const values = (pick) => [bounds?.[pick === "lo" ? 0 : 1], pick === "lo" ? session?.first_ns : session?.last_ns]
    .map(num)
    .filter((v) => v !== null && Number.isFinite(v) && v > 0);
  const lo = values("lo"),
    hi = values("hi");
  if (!lo.length || !hi.length) return bounds || null;
  return [Math.min(...lo), Math.max(...hi)];
}

/** Répartit des intervalles triés en pistes sans chevauchement (au plus `max` ; au-delà, la piste qui se libère
 * le plus tôt). Ajoute `track` à chaque intervalle et retourne le nombre de pistes. */
export function assignTracks(intervals, max = MAX_TRACKS) {
  const ends = [];
  for (const iv of intervals) {
    let track = ends.findIndex((end) => end <= iv.s);
    if (track === -1) {
      if (ends.length < max) track = ends.push(-Infinity) - 1;
      else track = ends.indexOf(Math.min(...ends));
    }
    ends[track] = Math.max(ends[track], iv.e);
    iv.track = track;
  }
  return Math.max(1, ends.length);
}

function laneOrder(defs) {
  const byId = new Map(defs.map((d) => [d.id, d]));
  const children = new Map();
  for (const d of defs) {
    const parent = d.parent && byId.has(d.parent) && d.parent !== d.id ? d.parent : null;
    if (!children.has(parent)) children.set(parent, []);
    children.get(parent).push(d);
  }
  const sorted = (list) =>
    [...list].sort((a, b) => (a.id === "main" ? -1 : b.id === "main" ? 1 : (a.first ?? Infinity) - (b.first ?? Infinity)));
  const out = [],
    seen = new Set();
  const walk = (parent, depth) => {
    for (const d of sorted(children.get(parent) || [])) {
      if (seen.has(d.id)) continue;
      seen.add(d.id);
      out.push({ ...d, depth });
      walk(d.id, depth + 1);
    }
  };
  walk(null, 0);
  for (const d of defs) if (!seen.has(d.id)) out.push({ ...d, depth: 0 });
  return out;
}

/** Couloirs du Gantt : un par agent ayant au moins un intervalle, dans l'ordre de l'arbre (principal d'abord).
 * `defs` : couloirs de session_timing ou agents de la console ; `items` : intervalles de /lanes. */
export function buildLanes(defs, items, originNs, total) {
  const lanes = new Map();
  const declared = (defs || []).map((d) => ({
    id: String(d.agent_id ?? d.id ?? "main"),
    parent: d.parent_agent_id ?? d.parent_id ?? null,
    label: d.label ? String(d.label).replace(/`/g, "").trim() || null : null,
    model: d.model || null,
    agentType: d.agent_type || null,
    first: null,
  }));
  for (const d of declared) lanes.set(d.id, { ...d, calls: [], requests: [] });
  for (const item of items) {
    const id = String(item.agent_id || "main");
    if (!lanes.has(id)) lanes.set(id, { id, parent: id === "main" ? null : "main", label: null, model: null, agentType: null, first: null, calls: [], requests: [] });
    const lane = lanes.get(id);
    const startNs = num(item.start_ns) ?? num(item.end_ns);
    if (startNs === null) continue;
    const s = (startNs - originNs) / 1e6;
    const endNs = num(item.end_ns);
    const open = endNs === null;
    const e = open ? Math.max(s, total) : Math.max(s, (endNs - originNs) / 1e6);
    const entry = { s, e, open, item };
    if (item.kind === "request") lane.requests.push(entry);
    else lane.calls.push(entry);
    lane.first = lane.first === null ? s : Math.min(lane.first, s);
    lane.last = lane.last === undefined ? e : Math.max(lane.last, e);
  }
  const active = [...lanes.values()].filter((l) => l.calls.length || l.requests.length);
  return laneOrder(active).map((lane) => {
    lane.calls.sort((a, b) => a.s - b.s || a.e - b.e);
    lane.requests.sort((a, b) => a.s - b.s);
    lane.tracks = assignTracks(lane.calls);
    lane.byTrack = Array.from({ length: lane.tracks }, () => []);
    for (const c of lane.calls) lane.byTrack[c.track].push(c);
    lane.maxDur = 0;
    for (const iv of lane.calls) lane.maxDur = Math.max(lane.maxDur, iv.e - iv.s);
    lane.maxReq = 0;
    for (const iv of lane.requests) lane.maxReq = Math.max(lane.maxReq, iv.e - iv.s);
    lane.label = lane.label || (lane.id === "main" ? "Agent principal" : lane.agentType || lane.id.slice(0, 8));
    return lane;
  });
}

/** Premier indice d'un tableau trié par `s` dont `s` est >= `value`. */
export function lowerBound(list, value) {
  let lo = 0,
    hi = list.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (list[mid].s < value) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

/** Tranche [i0, i1) des intervalles d'une liste triée qui peuvent chevaucher [start, end]. */
export function visibleSlice(list, start, end, maxDur) {
  return [lowerBound(list, start - maxDur), lowerBound(list, end + 1e-9)];
}

/** Intervalle le plus proche de l'instant `t` (tolérance `tol` ms) dans une liste triée. */
export function nearest(list, t, tol, maxDur) {
  const [i0, i1] = visibleSlice(list, t - tol, t + tol, maxDur);
  let best = null,
    bestDistance = Infinity;
  for (let i = i0; i < i1; i++) {
    const iv = list[i];
    const distance = t < iv.s ? iv.s - t : t > iv.e ? t - iv.e : 0;
    if (distance <= tol && distance < bestDistance) {
      best = iv;
      bestDistance = distance;
    }
  }
  return best;
}

// ------------------------------------------------------------------ budget de temps
/** Budget d'un couloir calculé par la console quand session_timing manque : chaque instant entre la première et la
 * dernière activité observée compte une seule fois (échec > outil > modèle > inactif). Attente et avant exécution ne sont pas
 * mesurables ici (null). */
export function laneBudget(lane, { live = true } = {}) {
  const points = [];
  let start = Infinity,
    end = -Infinity;
  const add = (s, e, kind) => {
    start = Math.min(start, s);
    end = Math.max(end, e);
    if (e > s) points.push([s, 1, kind], [e, -1, kind]);
  };
  // ! Session terminée : un appel sans fin observée n'a pas duré jusqu'à la fin de la session ; son début borne
  //   l'activité mais il ne compte aucune durée d'outil (il reste dessiné, en pointillés, sur le Gantt).
  for (const c of lane.calls) {
    if (live || !c.open) add(c.s, c.e, FAILED.has(c.item.status) ? "failed" : "tool");
    else add(c.s, c.s, "tool");
  }
  for (const r of lane.requests) {
    // * Requête dont seule la fin est connue : elle borne l'activité sans compter de durée.
    if (r.item.start_known === false) add(r.e, r.e, "model");
    else add(r.s, r.e, "model");
  }
  if (start === Infinity) start = end = lane.first ?? 0;
  points.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const active = { failed: 0, tool: 0, model: 0 };
  const out = { model_ms: 0, tool_ms: 0, failed_ms: 0, idle_ms: 0 };
  let at = start;
  const flush = (until) => {
    if (until <= at) return;
    const kind = active.failed ? "failed_ms" : active.tool ? "tool_ms" : active.model ? "model_ms" : "idle_ms";
    out[kind] += until - at;
    at = until;
  };
  for (const [t, delta, kind] of points) {
    flush(Math.min(Math.max(t, start), end));
    active[kind] += delta;
  }
  flush(end);
  const round = (v) => Math.round(v);
  return {
    model_ms: round(out.model_ms),
    tool_ms: round(out.tool_ms),
    wait_ms: null,
    failed_ms: round(out.failed_ms),
    pre_exec_ms: null,
    idle_ms: round(out.idle_ms),
    span_ms: round(end - start),
    basis: "console",
  };
}

/** Segments d'une barre « où part le temps » : parts connues, dans l'ordre fixe du budget. */
export function budgetSegments(budget) {
  if (!budget) return [];
  const parts = BUDGET.map(([key, label, color]) => ({ key, label, color, ms: Number(budget[key]) || 0 }));
  const total = parts.reduce((n, p) => n + p.ms, 0);
  return total > 0 ? parts.filter((p) => p.ms > 0).map((p) => ({ ...p, share: p.ms / total })) : [];
}

// ------------------------------------------------------------------ infobulle
/** Lignes de l'infobulle d'un intervalle, heures exactes à la milliseconde. */
export function describe(entry, originMs, { live = true } = {}) {
  const item = entry.item;
  const start = originMs + entry.s,
    end = originMs + entry.e;
  const lines = [];
  if (item.kind === "request") {
    lines.push(["Requête au modèle", item.model || "modèle inconnu"]);
    lines.push(["Début", item.start_known === false ? "inconnu (fin seulement)" : clockMs(start)]);
    lines.push(["Fin", clockMs(end)]);
    if (item.start_known !== false) lines.push(["Durée", duration(entry.e - entry.s)]);
    lines.push(["Entrée", tokens(item.input)], ["Sortie", tokens(item.output)]);
    return lines;
  }
  const tool = item.mcp_server ? `${item.mcp_server} / ${item.mcp_tool || item.tool}` : item.tool || "Outil inconnu";
  lines.push([category(item.category).label, tool]);
  lines.push(["Début", clockMs(start)]);
  const unfinished = live ? "en cours" : "fin non observée";
  lines.push(["Fin", entry.open ? unfinished : clockMs(end)]);
  lines.push(["Durée", entry.open ? unfinished : duration(entry.e - entry.s)]);
  lines.push(["Statut", statusLabel(item.status)]);
  if (item.tokens !== null && item.tokens !== undefined) lines.push(["Tokens", int(item.tokens)]);
  if (item.output_bytes !== null && item.output_bytes !== undefined) lines.push(["Sortie", bytes(item.output_bytes)]);
  if (item.model) lines.push(["Modèle", item.model]);
  return lines;
}

const STATUS = {
  success: "Réussi",
  error: "Échec",
  failure: "Échec",
  timeout: "Délai dépassé",
  denied: "Refusé",
  interrupted: "Interrompu",
  unknown: "Inconnu",
  open: "En cours",
};
export const statusLabel = (status) => STATUS[status] || status || "Inconnu";
