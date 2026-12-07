// Aides pures exportées par les pages de la console (MCP, Répétitions, Santé, Chat) et cohérence des modules :
// chaque nom importé entre modules de static/ existe, aucune ressource réseau, aucun gestionnaire en ligne (CSP).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const STATIC = path.join(__dirname, "../agentwatch/console/static");
const load = (name) => import(pathToFileURL(path.join(STATIC, name)).href);
const plain = (text) => String(text).replace(/[  ]/g, " ");

test("every page module loads without a DOM and imports only existing names", async () => {
  for (const name of fs.readdirSync(STATIC).filter((f) => f.startsWith("view-") && f.endsWith(".js"))) {
    const mod = await load(name);
    assert.equal(typeof mod.default, "function", `${name} exports a view factory`);
  }
});

test("the interface uses no network resource and no inline handler", () => {
  for (const name of fs.readdirSync(STATIC).filter((f) => /\.(js|css|html)$/.test(f))) {
    const text = fs.readFileSync(path.join(STATIC, name), "utf8");
    assert.ok(!/https?:\/\/(?!localhost|127\.0\.0\.1)[a-z]/i.test(text.replace(/^\s*(\/\/|\/\*|\*).*$/gm, "")), `${name} loads nothing remote`);
    assert.ok(!/\son(click|submit|load|error|input|change|keydown)\s*=\s*"/i.test(text), `${name} has no inline handler`);
  }
  const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8");
  assert.match(html, /<script type="module" src="\/app\.js"><\/script>/);
  assert.match(html, /lang="fr"/);
});

test("model bytes prefer the measured size, then the serialized one", async () => {
  const { modelBytes } = await load("view-mcp.js");
  assert.deepEqual(modelBytes({ model_bytes: 10, serialized_bytes: 99 }), { value: 10, basis: "mesuré" });
  assert.deepEqual(modelBytes({ model_bytes: null, serialized_bytes: 99 }), { value: 99, basis: "sérialisé (approché)" });
  assert.equal(modelBytes({}).value, null);
});

test("pattern steps are tagged with an icon and a word, never colour alone", async () => {
  const { stepTag } = await load("view-repetitions.js");
  assert.match(stepTag(true), /⚙<\/span> mécanique/);
  assert.match(stepTag(false), /◆<\/span> jugement/);
  assert.match(stepTag(null), /non classée/);
});

test("collector heartbeat age reads every status shape", async () => {
  const { heartbeatAge } = await load("view-health.js");
  const now = Date.parse("2026-12-07T12:00:10Z");
  assert.equal(heartbeatAge({ last_tick_age_s: 4 }, now), 4);
  assert.equal(heartbeatAge({ last_tick_at: "2026-12-07T12:00:00Z" }, now), 10);
  assert.equal(heartbeatAge({ last_tick: Date.parse("2026-12-07T12:00:05Z") / 1000 }, now), 5, "epoch seconds");
  assert.equal(heartbeatAge({ last_tick: Date.parse("2026-12-07T12:00:05Z") }, now), 5, "epoch ms");
  assert.equal(heartbeatAge({ last_tick: Date.parse("2026-12-07T12:00:05Z") * 1e6 }, now), 5, "epoch ns");
  assert.equal(heartbeatAge({}, now), null);
  assert.equal(heartbeatAge(null, now), null);
});

test("the embedded collector state is read from its heartbeat, with restarts", async () => {
  const { embeddedState } = await load("view-health.js");
  assert.deepEqual(embeddedState({ enabled: true, state: "running" }), { kind: "ok", label: "Lancé par la console" });
  assert.equal(embeddedState({ enabled: true, state: "standby" }).label, "En attente : un autre collecteur tourne");
  assert.deepEqual(embeddedState({ enabled: true, state: "stopped", restarts: 2 }), { kind: "warn", label: "Arrêté · 2 relances" });
  assert.equal(embeddedState({ enabled: false }).label, "Désactivé");
  assert.equal(embeddedState({ enabled: true, running: true }).label, "Lancé par la console", "older server without state");
});

test("a prepared chat context is summarised before sending", async () => {
  const { contextSummary } = await load("view-chat.js");
  const s = contextSummary({
    chars: 12345,
    estimated_tokens: 3087,
    digest: "abcdef0123456789",
    bundle: { sections: { summary: {}, calls: {} }, omissions: [{ section: "calls", items: 40 }, { section: "plan" }] },
  });
  assert.equal(plain(s.size), "12 345 caractères · ≈ 3,1 k tokens (estimation)");
  assert.equal(s.sections, "2 sections");
  assert.equal(s.omissions, "Appels récents : 40 éléments écartés, Plan (PLAN.md, lecture seule) : section omise");
  assert.equal(s.digest, "abcdef012345");
  assert.equal(contextSummary({ bundle: { sections: {}, omissions: [] } }).omissions, "aucune section omise");
});

test("long lists show the first rows and fold the rest in a list of the same kind", async () => {
  const { collapsed, VISIBLE_ROWS } = await load("dom.js");
  const items = Array.from({ length: 15 }, (_, i) => `<li>${i}</li>`);
  assert.equal(collapsed(items.slice(0, 3), { key: "k", noun: "couloir" }), "<li>0</li><li>1</li><li>2</li>");
  const html = collapsed(items, { limit: 10, key: "budget-more", noun: "couloir", list: "ol", listClass: "budget" });
  assert.ok(html.startsWith(items.slice(0, 10).join("")));
  assert.ok(html.endsWith(`<li class="more"><details data-key="budget-more"><summary>Afficher 5 couloirs de plus</summary><ol class="budget">${items.slice(10).join("")}</ol></details></li>`));
  // * Hors liste (cartes) : un bloc <details> simple, sans <li>.
  const cards = Array.from({ length: 12 }, (_, i) => `<div>${i}</div>`);
  const block = collapsed(cards, { limit: 10, key: "findings-more", noun: "constat", list: null });
  assert.ok(block.endsWith(`<details class="more" data-key="findings-more"><summary>Afficher 2 constats de plus</summary><div>10</div><div>11</div></details>`));
  assert.ok(!block.includes("<li"));
  assert.equal(collapsed(items, { key: "x", noun: "ligne" }).split("<li>").length - 1, 15, "default limit keeps every row");
  assert.ok(collapsed(items, { key: "x", noun: "ligne" }).includes(`Afficher ${15 - VISIBLE_ROWS} lignes de plus`));
});

test("analysis prose shows inline code without letting markup through", async () => {
  const { prose } = await load("dom.js");
  assert.equal(prose("voir `agentwatch report` puis <b>x</b>"), "voir <code>agentwatch report</code> puis &lt;b&gt;x&lt;/b&gt;");
  assert.equal(prose("`<img src=x>`"), "<code>&lt;img src=x&gt;</code>");
  assert.equal(prose("un seul ` reste tel quel"), "un seul ` reste tel quel");
  assert.equal(prose(null), "");
});

test("agent names lose the backticks of the analysis labels in every session section", async () => {
  const { findingCard, tokenSection } = await load("session-parts.js");
  const html = tokenSection({ measured: true, totals: {}, cache: {}, by_agent: [{ agent_id: "a4a85a31x", label: "`a4a85a31`", uncached_input: 10, output: 5 }] });
  assert.ok(html.includes("a4a85a31") && !html.includes("`"), html);
  const card = findingCard({ id: "f1", title: "T", explanation: "voir `agentwatch report`", counter_indications: ["pas `ici`"], savings: {} });
  assert.ok(card.includes("<code>agentwatch report</code>") && card.includes("<li>pas <code>ici</code></li>"));
});
