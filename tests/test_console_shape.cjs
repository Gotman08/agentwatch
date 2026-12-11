// Mise en forme des données de l'API (static/shape.js) : routes, barres, problèmes de collecte, fusion des sessions
// en direct, arbre d'agents, gains, motifs répétés, MCP, reconnexion, garde des réponses périmées, limitation.
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const load = () => import(pathToFileURL(path.join(__dirname, "../agentwatch/console/static/shape.js")).href);

test("routes round-trip through the URL fragment without empty values", async () => {
  const S = await load();
  assert.deepEqual(S.parseHash("#/sessions/abc%2F1?period=7d&live=1"), {
    route: "sessions",
    id: "abc/1",
    query: { period: "7d", live: "1" },
  });
  assert.deepEqual(S.parseHash(""), { route: "accueil", id: null, query: {} });
  assert.equal(S.buildHash("tokens", null, { period: "30d", project: "", live: false, q: null }), "#/tokens?period=30d");
  assert.equal(S.buildHash("sessions", "a b"), "#/sessions/a%20b");
  assert.equal(S.queryString({ a: 0, b: "", c: undefined }), "a=0");
});

test("labels read well in French", async () => {
  const S = await load();
  assert.equal(S.familyLabel("mcp:romeo/job_status"), "MCP · romeo / job_status");
  assert.equal(S.familyLabel("shell:rg"), "Shell · rg");
  assert.equal(S.familyLabel("definitions"), "Définitions d’outils");
  assert.equal(S.familyLabel("Read"), "Read");
  assert.equal(S.agentLabel("main"), "Agent principal");
  assert.equal(S.periodLabel("7d"), "7 jours");
  assert.equal(S.periodLabel("nope"), "Tout");
  assert.equal(S.clientLabel("claude-code"), "Claude Code");
  assert.equal(S.cleanLabel("`a297d2d5`"), "a297d2d5");
});

test("bars are sorted, limited and scaled to the largest value", async () => {
  const S = await load();
  const rows = [
    { key: "a", v: 10 },
    { key: "b", v: 40 },
    { key: "c", v: 0 },
    { key: "d", v: 20 },
  ];
  const out = S.bars(rows, (r) => r.v, { limit: 2 });
  assert.deepEqual(
    out.map((b) => [b.key, b.share]),
    [
      ["b", 1],
      ["d", 0.5],
    ],
  );
  assert.deepEqual(S.bars(null, (r) => r.v), []);
  assert.equal(S.unitTokens({ uncached_input: 10, output: 5 }), 15);
  assert.equal(S.unitTokens({ uncached_input: 10, output_tokens: 5, cached_input: 100 }), 15);
  assert.equal(S.unitTokens({}), null);
  assert.equal(S.allTokens({ uncached_input: 10, output: 5, cached_input: 100 }), 115);
});

test("collection problems become banner issues with their fix", async () => {
  const S = await load();
  const issues = S.healthIssues({
    collection: [
      { client: "codex", state: "ok" },
      { client: "claude-code", state: "stale", detail_fr: "Aucun evenement depuis 2 h", fix_fr: "Lancez `agentwatch start`" },
      { client: "codex", state: "off", detail_fr: "Hooks absents", fix_fr: "Activez" },
      { error: "boom" },
    ],
    collector: { running: false, alive: false },
    embedded_collector: { enabled: false },
    reader: { state: "error", errors: ["disque plein"] },
  });
  const titles = issues.map((i) => i.title);
  assert.ok(titles.includes("Collecte en retard · Claude Code"));
  assert.ok(titles.includes("Collecte désactivée · Codex"));
  assert.ok(titles.includes("État de la collecte illisible"));
  assert.ok(titles.includes("Collecteur arrêté"));
  assert.ok(titles.includes("Lecture du store en erreur"));
  const stale = issues.find((i) => i.client === "claude-code");
  assert.equal(stale.level, "error");
  assert.equal(stale.fix, "Lancez `agentwatch start`");
  assert.deepEqual(S.healthIssues(null), []);
  assert.deepEqual(S.healthIssues({ collection: [{ client: "codex", state: "ok" }], collector: { running: true } }), []);
  const stopped = S.healthIssues({ collector: { running: false, last_tick: "2026-10-23T16:32:24Z" }, embedded_collector: { enabled: false, running: false } });
  assert.deepEqual(stopped.map((i) => i.title), ["Collecteur arrêté"], "a status file without `alive` still reads as stopped");
  assert.deepEqual(S.healthIssues({ collector: { running: false }, embedded_collector: { enabled: true, running: true } }), []);
});

test("live session updates are merged in place and newer sessions go on top", async () => {
  const S = await load();
  const shown = [
    { id: "a", last_ns: 300 },
    { id: "b", last_ns: 200 },
  ];
  const { updated, added } = S.mergeSessions(shown, [
    { id: "b", last_ns: 250 },
    { id: "old", last_ns: 100 },
    { id: "new1", last_ns: 400 },
    { id: "new2", last_ns: 500 },
  ]);
  assert.deepEqual(
    updated.map((s) => s.id),
    ["b"],
  );
  assert.deepEqual(
    added.map((s) => s.id),
    ["new2", "new1"],
    "an older unseen session belongs to a later page",
  );
  assert.deepEqual(S.sessionState({ live: true }), { kind: "live", label: "En direct" });
  assert.equal(S.sessionState({ error: "x", live: true }).kind, "error");
  assert.equal(S.sessionState({ pending: 1 }).kind, "pending");
});

test("agent info gives labels, tokens and durations for the agent tree", async () => {
  const S = await load();
  const tokens = S.agentTokens({ by_agent: [{ key: "sub", uncached_input: 100, output: 20 }] });
  assert.equal(tokens.get("sub"), 120);
  const main = S.agentInfo({ id: "main", first_ns: 1e9, last_ns: 3e9 }, tokens);
  assert.equal(main.label, "Agent principal");
  assert.equal(main.duration, 2000);
  const sub = S.agentInfo({ id: "sub", label: "`explorer`", model: "m", calls: 3 }, tokens);
  assert.equal(sub.label, "explorer");
  assert.equal(sub.tokens, 120);
  assert.equal(S.agentInfo({ id: "leaf", duration_ms: 50 }).duration, 50);
  assert.deepEqual(
    S.treeChildren({ children: [{ id: "a" }, null, "x"] }).map((c) => c.id),
    ["a"],
  );
  assert.equal(S.treeRows, undefined, "treeRows retiré (code mort)");
});

test("repeated patterns from mine_patterns are normalised for display", async () => {
  const S = await load();
  const p = S.normalizePattern({
    key: "call_sequence:abc",
    kind: "call_sequence",
    label: "Read -> Bash",
    rank: 1,
    steps: [
      { label: "Read", kind: "mechanical", reason: "stable", variable_target: true },
      { label: "Bash", kind: "judgment", reason: "contenu compose" },
    ],
    mechanical_steps: 1,
    judgment_steps: 1,
    occurrences: 12,
    sessions: 4,
    projects: 2,
    project_dirs: ["C:/a", "C:/b"],
    clients: ["codex"],
    round_trips: 11,
    savings_total: { uncached_low: 100, uncached_high: 900, time_ms_low: 10, time_ms_high: 20, method: "estimation" },
    savings_per_occurrence: { uncached_low: 8, uncached_high: 75 },
    artifact: "skill",
    rationale_fr: "Parce que",
    examples: [{ session_id: "s1" }],
    drafts: ["C:/x/SKILL.md"],
  });
  assert.equal(p.title, "Read → Bash", "ASCII arrows of the analysis become real arrows");
  assert.deepEqual(
    p.steps.map((s) => [s.label, s.mechanical, s.variable]),
    [
      ["Read", true, true],
      ["Bash", false, false],
    ],
  );
  assert.equal(p.totalLow, 100);
  assert.equal(p.totalHigh, 900);
  assert.equal(p.perHigh, 75);
  assert.equal(p.timeHigh, 20);
  assert.equal(p.sessions, 4);
  assert.deepEqual(p.projectNames, ["C:/a", "C:/b"]);
  assert.equal(p.method, "estimation");
  assert.equal(S.ARTIFACTS[p.artifact], "Skill");
  const legacy = S.normalizePattern({ key: 3, steps: ["a", { op: "b", type: "jugement" }], sessions: ["x", "y"], savings: { high: 5 } });
  assert.equal(legacy.title, "a → b");
  assert.equal(legacy.sessions, 2);
  assert.equal(legacy.steps[1].mechanical, false);
  assert.equal(legacy.totalHigh, 5);
  const empty = S.normalizePattern(null);
  assert.equal(empty.key, "");
  assert.deepEqual(empty.steps, []);
});

test("possible gains mix findings and patterns ranked by their high estimate", async () => {
  const S = await load();
  const items = S.gains(
    [
      { title: "Sortie relue", savings_low: 10, savings_high: 500, session: "s1" },
      { title: "Sans gain", savings_low: 0, savings_high: 0 },
    ],
    [{ key: "k", label: "Suite", sessions: 3, savings_total: { uncached_low: 50, uncached_high: 800 } }],
    5,
  );
  assert.deepEqual(
    items.map((i) => [i.kind, i.title]),
    [
      ["pattern", "Suite"],
      ["finding", "Sortie relue"],
    ],
  );
});

test("MCP tools are grouped by server and errors split hard / soft", async () => {
  const S = await load();
  const grouped = S.toolsByServer([
    { server: "a", tool: "x" },
    { server: "b", tool: "y" },
    { server: "a", tool: "z" },
  ]);
  assert.deepEqual(
    grouped.get("a").map((t) => t.tool),
    ["x", "z"],
  );
  assert.deepEqual(S.mcpErrors({ hard_errors: 2, soft_errors: 3, validation_errors: 1 }), { hard: 2, soft: 4 });
  assert.deepEqual(S.mcpErrors(null), { hard: 0, soft: 0 });
});

test("reconnection waits 1 s, 2 s, 4 s… capped at 30 s", async () => {
  const S = await load();
  assert.deepEqual(
    [0, 1, 2, 3, 4, 5, 6, 20].map(S.backoff),
    [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000],
  );
  assert.equal(S.backoff(-3), 1000);
});

test("only the latest request may apply its response", async () => {
  const S = await load();
  const ticket = S.latest();
  const first = ticket.next();
  const second = ticket.next();
  assert.equal(ticket.valid(first), false, "an older response cannot overwrite newer filters");
  assert.equal(ticket.valid(second), true);
});

test("throttle runs at most once per window and always runs the last request", async () => {
  const S = await load();
  let now = 0;
  let runs = 0;
  const timers = [];
  const realSet = global.setTimeout,
    realClear = global.clearTimeout;
  global.setTimeout = (fn, delay) => {
    timers.push({ fn, at: now + delay });
    return timers.length;
  };
  global.clearTimeout = (id) => {
    if (id) timers[id - 1].fn = null;
  };
  try {
    const call = S.throttle(() => runs++, 1000, () => now);
    const advance = (ms) => {
      now += ms;
      for (const t of timers) if (t.fn && t.at <= now) {
        const fn = t.fn;
        t.fn = null;
        fn();
      }
    };
    call();
    advance(0);
    assert.equal(runs, 1, "the first call runs at once");
    call();
    call();
    call();
    advance(500);
    assert.equal(runs, 1, "calls inside the window wait");
    advance(500);
    assert.equal(runs, 2, "then run once for all of them");
    call();
    call.cancel();
    advance(5000);
    assert.equal(runs, 2, "cancel drops a pending run");
    call();
    advance(5000);
    assert.equal(runs, 2, "cancel is final: a late event after leaving the page schedules nothing");
  } finally {
    global.setTimeout = realSet;
    global.clearTimeout = realClear;
  }
});

test("debounce keeps only the last call of a burst", async () => {
  const S = await load();
  const seen = [];
  const run = S.debounce((v) => seen.push(v), 20);
  run(1);
  run(2);
  run(3);
  await new Promise((r) => setTimeout(r, 60));
  assert.deepEqual(seen, [3]);
});

test("debounce cancel is final", async () => {
  const S = await load();
  const seen = [];
  const run = S.debounce((v) => seen.push(v), 10);
  run(1);
  run.cancel();
  run(2);
  await new Promise((r) => setTimeout(r, 40));
  assert.deepEqual(seen, []);
});

test("a view lifetime cancels its timers and ignores late ones once disposed", async () => {
  const S = await load();
  const life = S.lifetime();
  const seen = [];
  life.later(() => seen.push("a"), 5);
  const cleared = life.later(() => seen.push("cleared"), 5);
  life.clear(cleared);
  await new Promise((r) => setTimeout(r, 25));
  assert.deepEqual(seen, ["a"]);
  life.later(() => seen.push("b"), 5);
  assert.equal(life.alive, true);
  life.dispose();
  assert.equal(life.alive, false);
  assert.equal(life.later(() => seen.push("c"), 1), null, "nothing scheduled after the page is left");
  await new Promise((r) => setTimeout(r, 25));
  assert.deepEqual(seen, ["a"]);
});

test("the session page reloads on a republished analysis and only marks pending reads", async () => {
  const S = await load();
  const s = { analysed_revision: 4, analysed_ns: 100, revision: 4, error: null, pending: false };
  const ev = (extra) => ({ id: "sid", revision: 4, analysed_revision: 4, analysed_ns: 100, error: null, pending: false, ...extra });
  assert.equal(S.liveUpdate("session", ev({}), "sid", s), null, "same state: nothing to do");
  assert.equal(S.liveUpdate("session", ev({ id: "other", analysed_ns: 200 }), "sid", s), null);
  // * Recalculer : même révision republiée, seule la date d'analyse change.
  assert.equal(S.liveUpdate("session", ev({ analysed_ns: 200 }), "sid", s), "reload");
  assert.equal(S.liveUpdate("session", ev({ revision: 6, analysed_revision: 5, pending: true }), "sid", s), "reload");
  assert.equal(S.liveUpdate("session", ev({ revision: 5, pending: true }), "sid", s), "pending");
  // * Réanalyse demandée (révision d'analyse -1, date 0) : en attente, pas de rechargement.
  assert.equal(S.liveUpdate("session", ev({ analysed_revision: -1, analysed_ns: 0, pending: true }), "sid", s), "pending");
  assert.equal(S.liveUpdate("session", ev({ error: "boom" }), "sid", s), "reload");
  const marked = { ...s, pending: true };
  assert.equal(S.liveUpdate("session", ev({ analysed_revision: -1, analysed_ns: 0, pending: true }), "sid", marked), null);
  assert.equal(S.liveUpdate("session", ev({}), "sid", marked), "reload", "pending cleared by the publication");
  // * Lot « sessions » : liste d'identifiants tronquée à 50 ; un lot plus grand peut contenir la session.
  assert.equal(S.liveUpdate("sessions", { count: 2, ids: ["a", "b"] }, "sid", s), null);
  assert.equal(S.liveUpdate("sessions", { count: 2, ids: ["a", "sid"] }, "sid", s), "reload");
  assert.equal(S.liveUpdate("sessions", { count: 80, ids: Array.from({ length: 50 }, (_, i) => `x${i}`) }, "sid", s), "reload");
  assert.equal(S.liveUpdate("resync", null, "sid", null), "reload");
  assert.equal(S.liveUpdate("session", ev({}), "sid", null), null, "detail not loaded yet");
});

test("live lanes are reread from the oldest open interval or the latest known end", async () => {
  const S = await load();
  assert.equal(S.laneSince([]), null);
  const closed = [
    { start_ns: 1e12, end_ns: 2e12 },
    { start_ns: 3e12, end_ns: 5e12 },
    { start_ns: 4e12, end_ns: null },
  ];
  assert.equal(S.laneSince(closed), 4e12 - 1e6, "an open interval starting before the latest end");
  assert.equal(S.laneSince(closed.slice(0, 2)), 5e12 - 1e6);
  assert.equal(S.laneSince([{ start_ns: 7e12, end_ns: null }, { start_ns: 1e12, end_ns: 2e12 }]), 7e12 - 1e6, "an open interval after every end");
});

test("the cost card names the sessions left out of the estimated cost", async () => {
  const S = await load();
  assert.equal(S.costCaption({ sessions: 3 }), "Tarifs publics, estimation", "older server without the count");
  assert.equal(S.costCaption({ sessions: 3, priced_sessions: 3 }), "Tarifs publics, estimation");
  assert.equal(S.costCaption({ sessions: 3, priced_sessions: 2 }), "1 session non chiffrée : coût minoré");
  assert.equal(S.costCaption({ sessions: 5, priced_sessions: 2 }), "3 sessions non chiffrées : coût minoré");
  assert.match(S.costCaption({ sessions: 2, priced_sessions: 0 }), /Aucune session chiffrée/);
});

test("health issues name a stopped embedded collector and ignored settings", async () => {
  const S = await load();
  const issues = S.healthIssues({
    collector: { alive: true },
    embedded_collector: { state: "stopped", error: "Collecte intégrée arrêtée." },
    analysis: { settings_warnings: ["console.intervals_s invalide"] },
  });
  assert.deepEqual(
    issues.map((i) => i.title),
    ["Collecteur intégré arrêté", "Réglage de la console ignoré"],
  );
  assert.equal(S.healthIssues({ collector: { alive: true }, embedded_collector: { state: "standby" } }).length, 0);
});
