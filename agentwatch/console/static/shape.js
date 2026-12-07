// Mise en forme des données de l'API pour l'affichage (sans DOM) : libellés, barres, problèmes de collecte, gains,
// arbre d'agents, motifs répétés, routes, mises à jour en direct. Testé par tests/test_console_shape.cjs.

export const PERIODS = [
  ["today", "Aujourd’hui"],
  ["7d", "7 jours"],
  ["30d", "30 jours"],
  ["all", "Tout"],
];
export const CLIENTS = { codex: "Codex", "claude-code": "Claude Code", claude: "Claude" };
export const NO_PROJECT = "sans-projet";

export const clientLabel = (client) => CLIENTS[client] || client || "Client inconnu";
export const periodLabel = (period) => (PERIODS.find(([id]) => id === period) || PERIODS[3])[1];

// ------------------------------------------------------------------ routes
/** Route d'un fragment d'URL : #/sessions/abc?period=7d -> {route: "sessions", id: "abc", query: {period: "7d"}}. */
export function parseHash(hash) {
  const raw = String(hash || "").replace(/^#\/?/, "");
  const [path, search = ""] = raw.split("?");
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
  const query = {};
  for (const [k, v] of new URLSearchParams(search)) query[k] = v;
  return { route: parts[0] || "accueil", id: parts[1] || null, query };
}

export function buildHash(route, id = null, query = {}) {
  const search = queryString(query);
  return `#/${route}${id ? "/" + encodeURIComponent(id) : ""}${search ? "?" + search : ""}`;
}

/** Chaîne de requête sans les valeurs vides. */
export function queryString(params) {
  return new URLSearchParams(
    Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== null && v !== "" && v !== false),
  ).toString();
}

// ------------------------------------------------------------------ libellés
/** Famille d'outils lisible : mcp:serveur/outil, shell:tête, definitions, messages. */
export function familyLabel(key) {
  const text = String(key ?? "");
  if (text === "definitions") return "Définitions d’outils";
  if (text === "messages") return "Messages";
  if (text === "unattributed") return "Non attribué";
  const [kind, rest] = text.includes(":") ? [text.slice(0, text.indexOf(":")), text.slice(text.indexOf(":") + 1)] : ["", text];
  if (kind === "mcp") return "MCP · " + rest.replace("/", " / ");
  if (kind === "shell") return "Shell · " + rest;
  return rest || "Inconnu";
}

export const agentLabel = (key) =>
  key === "main" ? "Agent principal" : key === "sous-agent" ? "Sous-agents (type inconnu)" : key;

/** Tokens de l'unité des gains (non cachés + sortie) d'une ligne, ou null si rien n'est mesuré. */
export function unitTokens(row) {
  if (!row) return null;
  const input = row.uncached_input,
    output = row.output ?? row.output_tokens;
  if ((input === null || input === undefined) && (output === null || output === undefined)) return null;
  return (Number(input) || 0) + (Number(output) || 0);
}

/** Tous les tokens (entrée non cachée + entrée lue en cache + sortie). */
export function allTokens(row) {
  const unit = unitTokens(row);
  return unit === null ? null : unit + (Number(row.cached_input) || 0);
}

/** Barres proportionnelles : [{key, label, value, share, row}] triées, `share` relative à la plus grande. */
export function bars(rows, value, { label = (r) => r.key, limit = 10 } = {}) {
  const items = (rows || [])
    .map((row) => ({ row, value: Number(value(row)) || 0 }))
    .filter((r) => r.value > 0)
    .sort((a, b) => b.value - a.value)
    .slice(0, limit);
  const max = items.length ? items[0].value : 0;
  return items.map(({ row, value: v }) => ({ key: row.key, label: label(row), value: v, share: max ? v / max : 0, row }));
}

// ------------------------------------------------------------------ santé
const COLLECTION_TITLES = {
  stale: "Collecte en retard",
  partial: "Collecte partielle",
  off: "Collecte désactivée",
};

/** Problèmes à signaler en bandeau : collecte par client, collecteur arrêté, lecture ou analyse en erreur. */
export function healthIssues(health) {
  if (!health) return [];
  const issues = [];
  for (const row of health.collection || []) {
    if (!row || typeof row !== "object") continue;
    if (row.error) {
      issues.push({ level: "error", title: "État de la collecte illisible", detail: row.error, fix: "" });
      continue;
    }
    if (!row.state || row.state === "ok") continue;
    issues.push({
      level: row.state === "stale" ? "error" : "warn",
      client: row.client,
      title: `${COLLECTION_TITLES[row.state] || "Collecte à vérifier"} · ${clientLabel(row.client)}`,
      detail: row.detail_fr || "",
      fix: row.fix_fr || "",
    });
  }
  const collector = health.collector || {};
  const embedded = health.embedded_collector || {};
  if (embedded.error)
    issues.push({
      level: "warn",
      title: embedded.state === "stopped" ? "Collecteur intégré arrêté" : "Collecteur intégré non lancé",
      detail: embedded.error,
      fix: "",
    });
  else if (collector.error)
    issues.push({ level: "warn", title: "État du collecteur illisible", detail: collector.error, fix: "" });
  else if (embedded.running !== true && collector.running === false && collector.alive !== true)
    issues.push({
      level: "warn",
      title: "Collecteur arrêté",
      detail: "Aucun battement récent du collecteur : les nouvelles sessions ne sont pas importées.",
      fix: "Lancez `agentwatch start` (collecte et console).",
    });
  if (collector.last_error)
    issues.push({ level: "warn", title: "Dernière erreur du collecteur", detail: collector.last_error, fix: "" });
  const reader = health.reader;
  const readerState = typeof reader === "string" ? reader : reader?.state;
  if (readerState === "error")
    issues.push({
      level: "error",
      title: "Lecture du store en erreur",
      detail: (reader?.errors || []).join(" ; ") || "La console ne lit plus le store.",
      fix: "Voir la page Santé.",
    });
  for (const warning of health.config_warnings || [])
    issues.push({ level: "warn", title: "Réglage ignoré", detail: warning, fix: "Corrigez config.json, puis `agentwatch stop` et `agentwatch start` : la config n'est lue qu'au lancement." });
  for (const warning of health.analysis?.settings_warnings || [])
    issues.push({ level: "warn", title: "Réglage de la console ignoré", detail: warning, fix: "Corrigez la clé `console` de config.json." });
  if (health.error) issues.push({ level: "warn", title: "Erreur de la console", detail: health.error, fix: "" });
  return issues;
}

/** Légende du coût estimé : le total ne compte que les sessions chiffrées ; les autres sont annoncées. */
export function costCaption(totals) {
  const t = totals || {};
  if (t.priced_sessions == null) return "Tarifs publics, estimation";
  const unpriced = Math.max(0, (Number(t.sessions) || 0) - (Number(t.priced_sessions) || 0));
  if (!unpriced) return "Tarifs publics, estimation";
  if (!t.priced_sessions) return "Aucune session chiffrée (tarif ou relevé de tokens manquant)";
  return `${unpriced} session${unpriced > 1 ? "s" : ""} non chiffrée${unpriced > 1 ? "s" : ""} : coût minoré`;
}

// ------------------------------------------------------------------ sessions
/** État d'une session pour un badge : en direct, en analyse, analyse en erreur, analysée. */
export function sessionState(s) {
  if (!s) return { kind: "unknown", label: "Inconnue" };
  if (s.error) return { kind: "error", label: "Analyse en erreur" };
  if (s.live) return { kind: "live", label: "En direct" };
  if (s.pending) return { kind: "pending", label: "En analyse" };
  return { kind: "done", label: "Analysée" };
}

/** Fusion de sessions rafraîchies dans une liste affichée : mises à jour en place, nouvelles en tête si plus récentes
 * que la première ligne (liste triée par dernière activité). */
export function mergeSessions(list, fresh) {
  const index = new Map(list.map((s, i) => [s.id, i]));
  const updated = [],
    added = [];
  const top = list.length ? Number(list[0].last_ns) || 0 : -Infinity;
  for (const s of fresh) {
    if (index.has(s.id)) updated.push(s);
    else if ((Number(s.last_ns) || 0) >= top) added.push(s);
  }
  added.sort((a, b) => (Number(b.last_ns) || 0) - (Number(a.last_ns) || 0));
  return { updated, added };
}

/** Tokens par agent (non cachés + sortie) d'après token_breakdown.by_agent. */
export function agentTokens(tokenSection) {
  const out = new Map();
  for (const row of tokenSection?.by_agent || []) {
    const id = String(row.agent_id ?? row.key ?? "");
    if (id) out.set(id, unitTokens(row));
  }
  return out;
}

/** Libellé d'agent sans les accents graves de mise en forme (`a297d2d5`). */
export const cleanLabel = (label) => String(label ?? "").replace(/`/g, "").trim();

/** Ce qu'on affiche d'un nœud de l'arbre d'agents : libellé, type, modèle, appels, tokens, durée. */
export function agentInfo(node, tokensByAgent = new Map()) {
  const first = Number(node.first_ns) || null,
    last = Number(node.last_ns) || null;
  const own = node.tokens && typeof node.tokens === "object" ? unitTokens(node.tokens) : null;
  const id = String(node.id);
  return {
    id,
    label: cleanLabel(node.label) || (id === "main" ? "Agent principal" : id.slice(0, 8)),
    type: node.agent_type || null,
    model: node.model || null,
    calls: node.calls ?? null,
    tokens: own ?? tokensByAgent.get(id) ?? null,
    duration: node.duration_ms ?? (first && last ? (last - first) / 1e6 : null),
  };
}

export const treeChildren = (node) => (node?.children || []).filter((c) => c && typeof c === "object");

// ------------------------------------------------------------------ gains
/** Gains possibles : signalements et tâches répétées, du plus gros gain estimé (borne haute) au plus petit. */
export function gains(findings, patterns, limit = 8) {
  const items = [];
  for (const f of findings || [])
    items.push({
      kind: "finding",
      title: f.title || f.rule_id || "Signalement",
      low: f.savings_low,
      high: f.savings_high,
      where: f.label || f.project_name || "",
      session: f.session,
      confidence: f.confidence,
    });
  for (const p of patterns || []) {
    const n = normalizePattern(p);
    items.push({ kind: "pattern", title: n.title, low: n.totalLow, high: n.totalHigh, where: `${n.sessions} sessions`, key: n.key });
  }
  return items
    .filter((i) => (Number(i.high) || 0) > 0 || (Number(i.low) || 0) > 0)
    .sort((a, b) => (Number(b.high) || Number(b.low) || 0) - (Number(a.high) || Number(a.low) || 0))
    .slice(0, limit);
}

const count = (v) => (Array.isArray(v) ? v.length : Number(v) || 0);
const MECHANICAL = new Set(["mechanical", "mecanique", "mécanique"]);
const JUDGMENT = new Set(["judgment", "jugement"]);

/** Fourchette d'une estimation de gain (contrat savings) : unité des gains (non caché + sortie) et temps. */
function estimate(e) {
  if (!e || typeof e !== "object") return { low: null, high: null, timeLow: null, timeHigh: null, costLow: null, costHigh: null, method: null };
  return {
    low: e.uncached_low ?? e.low ?? null,
    high: e.uncached_high ?? e.high ?? null,
    timeLow: e.time_ms_low ?? null,
    timeHigh: e.time_ms_high ?? null,
    costLow: e.cost_usd_low ?? null,
    costHigh: e.cost_usd_high ?? null,
    method: e.method || null,
  };
}

/** Flèches ASCII des libellés d'analyse (« a -> b ») rendues lisibles (« a → b »). */
const arrows = (text) => String(text).replace(/\s+->\s+/g, " → ");

/** Motif répété (mine_patterns) sous une forme stable pour l'affichage. Accepte la forme du contrat A1
 * (savings_total, savings_per_occurrence, steps[].kind mechanical | judgment) et une forme plus ancienne (savings). */
export function normalizePattern(p) {
  const legacy = p?.savings || {};
  const total = estimate(p?.savings_total || legacy.total || (p?.savings ? legacy : null));
  const per = estimate(p?.savings_per_occurrence || legacy.per_occurrence);
  const steps = (p?.steps || []).map((step) => {
    if (typeof step === "string") return { label: step, mechanical: null, reason: "", variable: false };
    const kind = step.kind || step.type;
    const mechanical = step.mechanical ?? (MECHANICAL.has(kind) ? true : JUDGMENT.has(kind) ? false : null);
    return {
      label: arrows(step.label || step.text || step.op || step.name || step.key || "Étape"),
      mechanical,
      reason: step.reason || "",
      variable: Boolean(step.variable_target),
      repeat: Array.isArray(step.repeat) ? step.repeat : null,
    };
  });
  return {
    key: String(p?.key ?? ""),
    kind: p?.kind || null,
    rank: p?.rank ?? null,
    title: arrows(p?.label || p?.title || (steps.length ? steps.map((s) => s.label).join(" → ") : String(p?.key ?? "Motif"))),
    steps,
    mechanicalSteps: p?.mechanical_steps ?? steps.filter((s) => s.mechanical === true).length,
    judgmentSteps: p?.judgment_steps ?? steps.filter((s) => s.mechanical === false).length,
    occurrences: count(p?.occurrences),
    sessions: count(p?.sessions),
    projects: count(p?.projects),
    projectNames: Array.isArray(p?.project_dirs) ? p.project_dirs : Array.isArray(p?.projects) ? p.projects : [],
    clients: Array.isArray(p?.clients) ? p.clients : [],
    firstSeen: p?.first_seen || null,
    lastSeen: p?.last_seen || null,
    roundTrips: p?.round_trips ?? null,
    totalLow: total.low,
    totalHigh: total.high,
    perLow: per.low,
    perHigh: per.high,
    timeLow: total.timeLow,
    timeHigh: total.timeHigh,
    costLow: total.costLow,
    costHigh: total.costHigh,
    method: total.method || legacy.method || null,
    artifact: p?.artifact || p?.suggested_artifact || null,
    artifactName: p?.artifact_name || null,
    rationale: p?.rationale_fr || p?.rationale || "",
    examples: Array.isArray(p?.examples) ? p.examples : [],
    drafts: Array.isArray(p?.drafts) ? p.drafts : [],
  };
}

export const ARTIFACTS = { skill: "Skill", mcp_tool: "Outil MCP", script: "Script", rule: "Règle" };

// ------------------------------------------------------------------ MCP
/** Outils MCP regroupés par serveur, dans l'ordre du classement. */
export function toolsByServer(tools) {
  const out = new Map();
  for (const t of tools || []) {
    if (!out.has(t.server)) out.set(t.server, []);
    out.get(t.server).push(t);
  }
  return out;
}

/** Erreurs MCP : dures (isError, échec) et douces (texte d'erreur sans isError). */
export const mcpErrors = (row) => ({
  hard: Number(row?.hard_errors) || 0,
  soft: (Number(row?.soft_errors) || 0) + (Number(row?.validation_errors) || 0),
});

// ------------------------------------------------------------------ direct
/** Réaction de la page d'une session à un événement du flux : "reload" (analyse publiée, y compris la même
 * révision republiée après Recalculer ou un avis, erreur, lot tronqué qui peut la contenir), "pending"
 * (observations lues ou réanalyse demandée, rien de publié : l'état suffit), sinon null. */
export function liveUpdate(kind, data, sid, s) {
  if (kind === "resync") return "reload";
  if (kind === "sessions") {
    const ids = data?.ids || [];
    // * Plus de 50 sessions changées : la liste d'identifiants est tronquée, celle-ci peut en faire partie.
    return ids.includes(sid) || (Number(data?.count) || 0) > ids.length ? "reload" : null;
  }
  if (kind !== "session" || data?.id !== sid || !s) return null;
  const published =
    data.analysed_revision >= 0 && (data.analysed_revision !== s.analysed_revision || data.analysed_ns !== s.analysed_ns);
  if ((data.error || null) !== (s.error || null) || published || (s.pending && !data.pending)) return "reload";
  if (data.pending && (!s.pending || data.revision !== s.revision)) return "pending";
  return null;
}

/** Début (ns) de la relecture partielle des intervalles d'une session en direct : le plus ancien intervalle encore
 * ouvert, sinon la fin la plus tardive connue (le serveur rend les intervalles qui finissent à partir de là, ou
 * qui commencent à partir de là s'ils sont ouverts). Marge d'1 ms : les ns dépassent la précision d'un nombre JS. */
export function laneSince(items) {
  const n = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  let latestEnd = null,
    firstOpen = null;
  for (const item of items || []) {
    const start = n(item?.start_ns),
      end = n(item?.end_ns);
    const last = end ?? start;
    if (last !== null) latestEnd = latestEnd === null ? last : Math.max(latestEnd, last);
    if (end === null && start !== null) firstOpen = firstOpen === null ? start : Math.min(firstOpen, start);
  }
  const since = firstOpen === null ? latestEnd : latestEnd === null ? firstOpen : Math.min(latestEnd, firstOpen);
  return since === null ? null : since - 1e6;
}

/** Délai avant une nouvelle connexion au flux : 1 s, 2 s, 4 s… plafonné à 30 s. */
export function backoff(attempt) {
  return Math.min(30000, 1000 * 2 ** Math.max(0, Math.min(5, attempt)));
}

/** Jeton de requête : seule la réponse de la dernière demande est appliquée. */
export function latest() {
  let current = 0;
  return { next: () => ++current, valid: (ticket) => ticket === current };
}

/** Durée de vie d'une vue : ses minuteries sont annulées ensemble quand on quitte la page, et `alive` passe à
 * faux. Une réponse arrivée après coup (requête en vol, événement du flux) ne relance plus rien : `#main` reste
 * dans le document d'une page à l'autre, `main.isConnected` ne suffit donc pas. */
export function lifetime() {
  const timers = new Set();
  let alive = true;
  return {
    get alive() {
      return alive;
    },
    /** setTimeout rattaché à la vue : ignoré après dispose(), annulé par lui. */
    later(fn, delay) {
      if (!alive) return null;
      const id = setTimeout(() => {
        timers.delete(id);
        if (alive) fn();
      }, delay);
      timers.add(id);
      return id;
    },
    clear(id) {
      clearTimeout(id);
      timers.delete(id);
    },
    dispose() {
      alive = false;
      for (const id of timers) clearTimeout(id);
      timers.clear();
    },
  };
}

/** Au plus un appel toutes les `wait` ms, le dernier demandé étant toujours exécuté : un flux continu
 * d'événements rafraîchit la vue à rythme régulier au lieu de la figer (debounce) ou de la saturer.
 * `cancel()` est définitif (sortie de la page) : les appels suivants sont ignorés. */
export function throttle(fn, wait, now = () => Date.now()) {
  let last = -Infinity,
    timer = null,
    disposed = false;
  const run = () => {
    timer = null;
    last = now();
    fn();
  };
  const call = () => {
    if (timer || disposed) return;
    const delay = Math.max(0, last + wait - now());
    timer = setTimeout(run, delay);
  };
  call.cancel = () => {
    disposed = true;
    clearTimeout(timer);
    timer = null;
  };
  return call;
}

/** Regroupe des appels successifs en un seul après `wait` ms (dernier appel gagnant). `cancel()` est définitif. */
export function debounce(fn, wait) {
  let timer = null,
    disposed = false;
  const run = (...args) => {
    if (disposed) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn(...args);
    }, wait);
  };
  run.cancel = () => {
    disposed = true;
    clearTimeout(timer);
  };
  return run;
}
