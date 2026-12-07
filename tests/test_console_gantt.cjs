// Calculs du Gantt de la console (static/gantt.js) : fenêtre, zoom jusqu'à 100 ms, défilement, suivi du direct,
// graduations, couloirs et pistes parallèles, recherche au survol, budget « où part le temps », infobulle.
// Remplace tests/test_console_timeline.cjs, qui testait l'ancienne chronologie (timeline.js et app.js) retirée en v1 ;
// la garde contre une réponse périmée est testée dans test_console_shape.cjs (latest).
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const load = () => import(pathToFileURL(path.join(__dirname, "../agentwatch/console/static/gantt.js")).href);
const close = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) <= eps, `${a} != ${b}`);

test("the full view covers the session with a 1 % margin and never less than 100 ms", async () => {
  const G = await load();
  assert.deepEqual(G.fullView(10_000), { start: -100, end: 10_100 });
  const tiny = G.fullView(20);
  close(tiny.end - tiny.start, G.MIN_SPAN_MS);
  close((tiny.start + tiny.end) / 2, 10);
  assert.ok(G.isFullView(G.fullView(10_000), 10_000));
  assert.ok(!G.isFullView({ start: 0, end: 5000 }, 10_000));
  const empty = G.fullView(0);
  close(empty.end - empty.start, 100);
});

test("zoom keeps the anchor under the cursor and stops at 100 ms", async () => {
  const G = await load();
  const total = 3_600_000;
  let view = G.fullView(total);
  const anchor = 1_800_000;
  const before = (anchor - view.start) / (view.end - view.start);
  view = G.zoomAt(view, 0.5, anchor, total);
  close((anchor - view.start) / (view.end - view.start), before, 1e-9);
  for (let i = 0; i < 200; i++) view = G.zoomAt(view, 0.5, anchor, total);
  close(view.end - view.start, G.MIN_SPAN_MS);
  assert.ok(view.start <= anchor && anchor <= view.end);
  for (let i = 0; i < 200; i++) view = G.zoomAt(view, 2, anchor, total);
  assert.deepEqual(view, G.fullView(total), "zooming out stops at the whole session");
});

test("panning is clamped to the session and keeps the window width", async () => {
  const G = await load();
  const total = 60_000;
  const view = { start: 10_000, end: 20_000 };
  const right = G.panBy(view, 1e9, total);
  close(right.end - right.start, 10_000);
  close(right.end, G.limits(total).hi);
  const left = G.panBy(view, -1e9, total);
  close(left.start, G.limits(total).lo);
  const clamped = G.clampView({ start: 5, end: 6 }, total);
  close(clamped.end - clamped.start, G.MIN_SPAN_MS);
  const nan = G.clampView({ start: NaN, end: NaN }, total);
  assert.ok(Number.isFinite(nan.start) && Number.isFinite(nan.end));
});

test("following the live end keeps the width and sticks to the growing end", async () => {
  const G = await load();
  const view = { start: 1000, end: 6000 };
  const next = G.followEnd(view, 120_000);
  close(next.end - next.start, 5000);
  close(next.end, G.limits(120_000).hi);
});

test("wheel steps zoom in and out symmetrically, whatever the delta mode", async () => {
  const G = await load();
  assert.ok(G.wheelFactor(-100) < 1 && G.wheelFactor(100) > 1);
  close(G.wheelFactor(-100) * G.wheelFactor(100), 1, 1e-12);
  close(G.wheelFactor(3, 1), G.wheelFactor(48, 0), 1e-12);
  assert.ok(G.wheelFactor(1e6) <= Math.exp(0.9) + 1e-9, "one huge wheel event is bounded");
});

test("time and pixels convert both ways", async () => {
  const G = await load();
  const view = { start: 1000, end: 3000 };
  assert.equal(G.timeToX(2000, view, 800), 400);
  assert.equal(G.xToTime(400, view, 800), 2000);
});

test("ticks follow readable steps aligned on the local clock, down to milliseconds", async () => {
  const G = await load();
  assert.equal(G.tickStep(100, 10), 10);
  assert.equal(G.tickStep(3_600_000, 8), 600_000);
  const origin = Date.UTC(2026, 11, 7, 10, 0, 0, 37);
  const ticks = G.ticks({ start: 0, end: 100 }, origin, 1000, { minPx: 100, tzOffsetMin: 0 });
  assert.ok(ticks.length >= 2);
  for (const t of ticks) assert.equal(t.abs % t.step, 0, "aligned on whole steps");
  const tz = G.ticks({ start: 0, end: 7_200_000 }, origin, 600, { minPx: 100, tzOffsetMin: -60 });
  for (const t of tz) assert.equal((t.abs + 3_600_000) % t.step, 0, "aligned on local time, not UTC");
  assert.match(G.tickLabel(origin, 50), /^\d\d:\d\d:\d\d,\d{3}$/);
  assert.match(G.tickLabel(origin, 5000), /^\d\d:\d\d:\d\d$/);
  assert.match(G.tickLabel(origin, 600_000), /^\d\d:\d\d$/);
  assert.match(G.tickLabel(origin, 86_400_000), /^\d\d\/\d\d$/);
  const midnight = new Date(2026, 11, 8, 0, 0).getTime();
  assert.equal(G.tickLabel(midnight, 3_600_000), "08/12", "midnight names the day on hour steps");
  assert.equal(G.tickLabel(midnight, 60_000), "00:00");
});

test("parallel calls go to separate tracks, capped at four", async () => {
  const G = await load();
  const ivs = [
    { s: 0, e: 10 },
    { s: 2, e: 5 },
    { s: 6, e: 8 },
    { s: 11, e: 12 },
  ];
  assert.equal(G.assignTracks(ivs), 2);
  assert.deepEqual(
    ivs.map((i) => i.track),
    [0, 1, 1, 0],
  );
  const many = Array.from({ length: 10 }, (_, i) => ({ s: i, e: 100 }));
  assert.equal(G.assignTracks(many), G.MAX_TRACKS);
  assert.ok(many.every((i) => i.track < G.MAX_TRACKS));
});

test("lanes follow the agent tree, main first, with requests drawn on their agent", async () => {
  const G = await load();
  const origin = 1_792_769_600_000_000_000;
  const at = (ms) => String(origin + ms * 1e6);
  const items = [
    { kind: "call", agent_id: "sub-b", start_ns: at(5000), end_ns: at(6000), status: "success" },
    { kind: "call", agent_id: "main", start_ns: at(0), end_ns: at(1000), status: "error" },
    { kind: "request", agent_id: "main", start_ns: at(1000), end_ns: at(2000), model: "m" },
    { kind: "call", agent_id: "sub-a", start_ns: at(3000), end_ns: null, status: "open" },
    { kind: "call", agent_id: "ghost", start_ns: null, end_ns: null },
  ];
  const { originNs, total } = G.boundsOf(items, null);
  assert.equal(originNs, origin);
  close(total, 6000, 1e-3);
  const defs = [
    { agent_id: "sub-a", parent_agent_id: "main", label: "`explorer`", model: "x" },
    { agent_id: "main", parent_agent_id: null },
    { agent_id: "sub-b", parent_agent_id: "sub-a", agent_type: "reviewer" },
    { agent_id: "idle", parent_agent_id: "main" },
  ];
  const lanes = G.buildLanes(defs, items, originNs, total);
  assert.deepEqual(
    lanes.map((l) => [l.id, l.depth]),
    [
      ["main", 0],
      ["sub-a", 1],
      ["sub-b", 2],
    ],
    "tree order, agents without intervals left out",
  );
  assert.equal(lanes[0].label, "Agent principal");
  assert.equal(lanes[1].label, "explorer", "backticks stripped");
  assert.equal(lanes[2].label, "reviewer");
  assert.equal(lanes[0].requests.length, 1);
  const open = lanes[1].calls[0];
  assert.ok(open.open);
  close(open.e, total, 1e-3);
  assert.deepEqual(G.boundsOf([], [String(origin), String(origin + 5e9)]), { originNs: origin, total: 5000 });
});

test("hover lookup finds the nearest interval within tolerance, long calls included", async () => {
  const G = await load();
  const list = [
    { s: 0, e: 10_000 },
    { s: 20_000, e: 20_050 },
    { s: 30_000, e: 30_010 },
  ];
  const maxDur = 10_000;
  assert.equal(G.nearest(list, 9_000, 5, maxDur), list[0], "inside a long call that started long before");
  assert.equal(G.nearest(list, 20_052, 5, maxDur), list[1]);
  assert.equal(G.nearest(list, 25_000, 5, maxDur), null);
  assert.deepEqual(G.visibleSlice(list, 19_000, 21_000, maxDur), [1, 2], "the long call ended before the window");
  assert.deepEqual(G.visibleSlice(list, 9_000, 21_000, maxDur), [0, 2]);
  assert.equal(G.lowerBound(list, 25_000), 2);
});

test("the time budget counts each instant once: failure > tool > model > idle", async () => {
  const G = await load();
  const lane = {
    first: 0,
    last: 100,
    calls: [
      { s: 0, e: 40, item: { status: "success" } },
      { s: 30, e: 50, item: { status: "error" } },
    ],
    requests: [
      { s: 45, e: 80, item: {} },
      { s: 90, e: 95, item: { start_known: false } },
    ],
  };
  const b = G.laneBudget(lane);
  assert.deepEqual(
    { tool: b.tool_ms, failed: b.failed_ms, model: b.model_ms, idle: b.idle_ms, span: b.span_ms },
    { tool: 30, failed: 20, model: 30, idle: 15, span: 95 },
    "the span runs from the first to the last observed activity",
  );
  assert.equal(b.wait_ms, null);
  assert.equal(b.pre_exec_ms, null);
  assert.equal(b.basis, "console");
  const parts = G.budgetSegments(b);
  assert.deepEqual(
    parts.map((p) => p.key),
    ["model_ms", "tool_ms", "failed_ms", "idle_ms"],
  );
  close(
    parts.reduce((n, p) => n + p.share, 0),
    1,
  );
  const withOpen = { ...lane, calls: [...lane.calls, { s: 60, e: 10_000, open: true, item: { status: "open" } }] };
  assert.equal(G.laneBudget(withOpen).span_ms, 10_000, "live: an open call is still running");
  const ended = G.laneBudget(withOpen, { live: false });
  assert.deepEqual([ended.tool_ms, ended.span_ms], [30, 95], "ended session: a call without an end counts no tool time");
  const late = G.laneBudget({ ...lane, calls: [...lane.calls, { s: 500, e: 10_000, open: true, item: { status: "open" } }] }, { live: false });
  assert.deepEqual([late.tool_ms, late.idle_ms, late.span_ms], [30, 420, 500], "but its start still bounds the observed activity");
  assert.deepEqual(G.budgetSegments({ model_ms: 0 }), []);
  assert.deepEqual(G.budgetSegments(null), []);
});

test("the tooltip gives exact times to the millisecond, tool, status and tokens", async () => {
  const G = await load();
  const origin = new Date(2026, 11, 7, 10, 0, 0, 0).getTime();
  const lines = G.describe(
    { s: 1234, e: 2468, open: false, item: { kind: "call", mcp_server: "docs", mcp_tool: "search", category: "mcp", status: "error", tokens: 12345 } },
    origin,
  );
  const map = Object.fromEntries(lines);
  assert.equal(map.MCP, "docs / search");
  assert.equal(map["Début"], "10:00:01,234");
  assert.equal(map.Fin, "10:00:02,468");
  assert.equal(map["Durée"], "1,2 s");
  assert.equal(map.Statut, "Échec");
  assert.equal(map.Tokens.replace(/[\u202f\u00a0]/g, " "), "12 345");
  const open = Object.fromEntries(G.describe({ s: 0, e: 10, open: true, item: { kind: "call", tool: "Bash", category: "shell", status: "open" } }, origin));
  assert.equal(open["Durée"], "en cours");
  const request = Object.fromEntries(G.describe({ s: 0, e: 10, item: { kind: "request", start_known: false, model: "m" } }, origin));
  assert.equal(request["Début"], "inconnu (fin seulement)");
  assert.equal(G.category("nope").label, "Autre");
  const ended = Object.fromEntries(
    G.describe({ s: 0, e: 10, open: true, item: { kind: "call", tool: "spawn", status: "open" } }, origin, { live: false }),
  );
  assert.equal(ended.Fin, "fin non observée", "a finished session has no call still running");
});

test("the whole-session view spans the first to the last event, not only the intervals", async () => {
  const G = await load();
  assert.deepEqual(G.sessionBounds(["2000", "5000"], { first_ns: 1000, last_ns: 9000 }), [1000, 9000]);
  assert.deepEqual(G.sessionBounds([1000, 9000], { first_ns: 2000, last_ns: 5000 }), [1000, 9000]);
  assert.deepEqual(G.sessionBounds(null, { first_ns: 1000, last_ns: 9000 }), [1000, 9000]);
  assert.deepEqual(G.sessionBounds(["2000", "5000"], null), [2000, 5000]);
  assert.equal(G.sessionBounds(null, null), null);
});
