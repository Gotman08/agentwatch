// Rendu du texte des réponses du chat (static/messages.js, module ES) : rien d'actif ne passe.
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const load = async () =>
  (await import(pathToFileURL(path.join(__dirname, "../agentwatch/console/static/messages.js")).href)).renderChatText;

test("tool text cannot create active HTML, links or images", async () => {
  const renderChatText = await load();
  const html = renderChatText("<img src=x onerror=alert(1)>\n<script>bad()</script>\n[click](javascript:bad())");
  assert(!html.includes("<img"));
  assert(!html.includes("<script"));
  assert(!html.includes("<a "));
  assert(html.includes("&lt;img"));
  assert(html.includes("&lt;script&gt;"));
});
test("MCP lists and citations are legible", async () => {
  const renderChatText = await load();
  const html = renderChatText("Serveurs :\n\n- **example** : 4 appels\n- **other** : 2 appels\n\nSource : `sections.mcp.tools`.");
  assert(html.includes("<ul><li><strong>example</strong>"));
  assert(html.includes("<code>sections.mcp.tools</code>"));
  assert(html.includes("</ul><p>Source"));
});
test("code keeps its literal content even if a fence is unfinished", async () => {
  const renderChatText = await load();
  const html = renderChatText("```html\n<strong>**literal**</strong>");
  assert.equal(html, "<pre><code>&lt;strong&gt;**literal**&lt;/strong&gt;</code></pre>");
});
