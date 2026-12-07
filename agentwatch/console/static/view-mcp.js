// Page MCP : serveurs et outils classés (appels, p95, erreurs dures / douces, tokens, octets vus par le modèle,
// définitions chargées / outils utilisés) et conseils avec leur gain estimé. Sans fusion A1 : mesures observées.
import * as F from "./format.js";
import { $, api, collapsed, empty, esc, panel, patch, structured, tok } from "./dom.js";
import { bindScope, scopeBar, scopeFrom } from "./context.js";
import { buildHash, latest, lifetime, mcpErrors, periodLabel, queryString, throttle, toolsByServer } from "./shape.js";
import { savingsLine } from "./session-parts.js";

const ADVICE = {
  polling: "Sondage en boucle",
  slow_calls: "Appels lents",
  large_outputs: "Grosses sorties",
  error_contract: "Contrat d’erreur",
  batch_parameter: "Paramètre de lot",
  pagination: "Pagination",
  unused_server: "Serveur jamais appelé",
  heavy_definitions: "Définitions lourdes",
};
const TOOL_LIMIT = 25;

const pct = (ratio) => (ratio == null ? F.DASH : F.percent(ratio));
const ms = (value) => F.duration(value);

/** Octets rendus au modèle par un outil : mesurés si connus, sinon la taille sérialisée observée. */
export function modelBytes(t) {
  if (t?.model_bytes != null) return { value: t.model_bytes, basis: "mesuré" };
  if (t?.serialized_bytes != null) return { value: t.serialized_bytes, basis: "sérialisé (approché)" };
  return { value: null, basis: "" };
}

export default function mcpView({ main, query }) {
  let scope = scopeFrom(query);
  let data = null;
  let showAllTools = false;
  const open = new Set();
  const ticket = latest();
  const life = lifetime();
  const refresh = throttle(() => load(), 10000);
  let retries = 0;

  function frame() {
    main.innerHTML = `<header class="page-head"><div><h1>MCP</h1><p class="lead">Serveurs et outils MCP : latence, erreurs, poids dans le contexte et définitions chargées pour rien.</p></div>${scopeBar(
      scope,
    )}</header><div id="mcp-status" class="status-line" aria-live="polite">Calcul en cours…</div><div id="mcp-body"></div>`;
    bindScope(main, "mcp", scope);
    main.onclick = (event) => {
      const toggle = event.target.closest("[data-server-toggle]");
      if (toggle) {
        const name = toggle.dataset.serverToggle;
        if (open.has(name)) open.delete(name);
        else open.add(name);
        draw();
        return;
      }
      if (event.target.closest("[data-all-tools]")) {
        showAllTools = !showAllTools;
        draw();
      }
    };
  }

  async function load() {
    const id = ticket.next();
    try {
      const result = await api(`/api/mcp?${queryString({ period: scope.period, project: scope.project })}`);
      if (!ticket.valid(id) || !life.alive) return;
      data = result;
      draw();
    // * Agrégat en cours de recalcul : relu quelques fois, jamais après la sortie de la page.
      retries = result.stale ? retries + 1 : 0;
      if (result.stale && retries <= 5) life.later(() => refresh(), 3000);
    } catch (error) {
      if (ticket.valid(id) && life.alive) patch($("#mcp-status", main), "");
      if (ticket.valid(id) && life.alive) patch($("#mcp-body", main), empty("Le classement MCP ne peut pas être chargé.", esc(error.message)));
    }
  }

  function draw() {
    const d = data.data || {};
    patch($("#mcp-status", main), data.stale ? "Mise à jour en arrière-plan…" : data.error ? `Dernier calcul en erreur : ${esc(data.error)}` : "");
    if (d.available === false) return patch($("#mcp-body", main), observed(d));
    const servers = d.servers || [];
    if (!servers.length) {
      patch(
        $("#mcp-body", main),
        empty(
          `Aucun appel MCP sur cette période (${periodLabel(scope.period)}).`,
          "Les serveurs MCP apparaissent dès qu’une session en appelle un ou en charge les définitions.",
          `<a class="button" href="${buildHash("mcp", null, { period: "all", project: scope.project })}">Voir toute la période</a>`,
        ),
      );
      return;
    }
    patch(
      $("#mcp-body", main),
      `${cards(d)}${panel("Serveurs", serverTable(servers, toolsByServer(d.tools)), {
        note: "Classés par tokens (sorties ajoutées et relues, plus définitions estimées), puis temps passé, puis taux d’échec. Erreurs dures : isError ou échec ; douces : texte d’erreur sans isError, ou entrée refusée par la validation.",
      })}${panel("Outils", toolTable(d.tools || []), {
        aside:
          (d.tools || []).length > TOOL_LIMIT
            ? `<button type="button" class="link small" data-all-tools data-focus="all-tools" aria-expanded="${showAllTools}">${
                showAllTools ? "Réduire" : `Afficher les ${F.int(d.tools.length)}`
              }</button>`
            : "",
      })}${panel("Conseils", adviceList(d.advice || []), {
        note: "Gains estimés en tokens non cachés + sortie (fourchette basse – haute) ; une durée ne se convertit pas en tokens.",
      })}${methodBlock(d)}`,
    );
  }

  function cards(d) {
    const servers = d.servers || [];
    let calls = 0,
      hard = 0,
      soft = 0,
      tokens = 0,
      definitions = 0;
    for (const s of servers) {
      const e = mcpErrors(s);
      calls += Number(s.calls) || 0;
      hard += e.hard;
      soft += e.soft;
      tokens += (Number(s.tokens_added) || 0) + (Number(s.tokens_reread) || 0);
      definitions += Number(s.definitions?.tokens_reread_est || 0) + Number(s.definitions?.tokens_added_est || 0);
    }
    let low = 0,
      high = 0;
    for (const a of d.advice || []) {
      low += Number(a.savings?.uncached_low) || 0;
      high += Number(a.savings?.uncached_high) || 0;
    }
    const item = (label, value, caption = "") =>
      `<div class="card"><div class="card-label">${esc(label)}</div><div class="card-value">${value}</div>${
        caption ? `<div class="card-caption">${caption}</div>` : ""
      }</div>`;
    return `<div class="cards">${[
      item("Serveurs", esc(F.int(servers.length)), `${F.plural(d.sessions || 0, "session")}`),
      item("Appels MCP", esc(F.int(calls))),
      item("Erreurs", `${esc(F.int(hard))} <span class="muted small">dures</span> · ${esc(F.int(soft))} <span class="muted small">douces</span>`),
      item("Tokens des sorties", tok(tokens), "Ajoutés au contexte puis relus"),
      item("Définitions", tok(definitions), "Estimation : octets / 4"),
      item("Gain possible estimé", `<span class="num">${esc(F.range(low, high))}</span>`, `${F.plural((d.advice || []).length, "conseil")}`),
    ].join("")}</div>`;
  }

  function serverTable(servers, tools) {
    const rows = servers
      .map((s) => {
        const e = mcpErrors(s);
        const dur = s.durations || {};
        const def = s.definitions;
        const used = def ? (def.tools_used || []).length : s.tools_called;
        const loaded = def ? `${F.int(used)} / ${F.int(def.tools_loaded)}` : `${F.int(s.tools_called)} / ${F.DASH}`;
        const isOpen = open.has(s.server);
        const own = tools.get(s.server) || [];
        const line = `<tr${isOpen ? ' class="open"' : ""}><td><button type="button" class="link toggle" data-server-toggle="${esc(s.server)}" data-focus="srv-${esc(s.server)}" aria-expanded="${isOpen}" ${
          own.length ? "" : "disabled"
        }><span aria-hidden="true">${isOpen ? "▾" : "▸"}</span> ${esc(s.server)}</button></td><td class="r num">${esc(F.int(s.sessions))}</td><td class="r num">${esc(
          F.int(s.calls),
        )}</td><td class="r num" title="Médiane ${esc(ms(dur.median_ms))} · max ${esc(ms(dur.max_ms))}">${esc(ms(dur.p95_ms))}</td><td class="r num">${errorCell(
          e,
          s.failure_rate,
        )}</td><td class="r">${tok((Number(s.tokens_added) || 0) + (Number(s.tokens_reread) || 0))}</td><td class="r">${
          def ? `≈ ${tok(def.tokens_est)}` : '<span class="muted">non observé</span>'
        }</td><td class="r num" title="Outils utilisés / chargés">${esc(loaded)}</td><td class="r num">${esc(pct(s.in_script_share))}</td></tr>`;
        return isOpen && own.length
          ? `${line}<tr class="sub-row"><td colspan="9">${toolTable(own, { nested: true })}</td></tr>`
          : line;
      })
      .join("");
    return `<div class="table-wrap" data-keep="mcp-servers"><table class="table"><thead><tr><th scope="col">Serveur</th><th scope="col" class="r">Sessions</th><th scope="col" class="r">Appels</th><th scope="col" class="r">p95</th><th scope="col" class="r">Erreurs dures / douces</th><th scope="col" class="r">Tokens</th><th scope="col" class="r">Définitions</th><th scope="col" class="r">Utilisés / chargés</th><th scope="col" class="r">En script</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function errorCell(e, rate) {
    const text = `${F.int(e.hard)} / ${F.int(e.soft)}`;
    const warn = e.hard + e.soft > 0;
    return `<span class="${warn ? "warn-text" : ""}" title="Taux d’échec ${esc(pct(rate))}">${warn ? '<span aria-hidden="true">! </span>' : ""}${esc(text)}</span>`;
  }

  function toolTable(tools, { nested = false } = {}) {
    if (!tools.length) return empty("Aucun outil MCP appelé.");
    const shown = nested || showAllTools ? tools : tools.slice(0, TOOL_LIMIT);
    return `<div class="table-wrap"${nested ? "" : ' data-keep="mcp-tools"'}><table class="table${nested ? " compact" : ""}"><thead><tr><th scope="col">Outil</th><th scope="col" class="r">Sessions</th><th scope="col" class="r">Appels</th><th scope="col" class="r">p95</th><th scope="col" class="r">Erreurs dures / douces</th><th scope="col" class="r">Tokens ajoutés</th><th scope="col" class="r">Relus</th><th scope="col" class="r">Octets vers le modèle</th><th scope="col" class="r">En script</th></tr></thead><tbody>${shown
      .map((t) => {
        const dur = t.durations || {};
        const bytes = modelBytes(t);
        return `<tr><td class="clip" title="${esc(`${t.server}/${t.tool}`)}">${nested ? "" : `<span class="muted">${esc(t.server)} / </span>`}${esc(
          t.tool,
        )}</td><td class="r num">${esc(F.int(t.sessions))}</td><td class="r num">${esc(F.int(t.calls))}</td><td class="r num" title="Médiane ${esc(
          ms(dur.median_ms),
        )}">${esc(ms(dur.p95_ms))}</td><td class="r num">${errorCell(mcpErrors(t), t.failure_rate)}</td><td class="r">${tok(t.tokens_added)}</td><td class="r">${tok(
          t.tokens_reread,
        )}</td><td class="r num" title="${esc(bytes.basis)}">${esc(F.bytes(bytes.value))}</td><td class="r num">${esc(pct(t.in_script_share))}</td></tr>`;
      })
      .join("")}</tbody></table></div>`;
  }

  function adviceList(advice) {
    if (!advice.length) return empty("Aucun conseil : aucun seuil franchi sur cette période.");
    const items = advice.map(
      (a) => `<li class="finding"><div class="finding-head"><span class="badge badge-info"><span aria-hidden="true">i</span> ${esc(
          ADVICE[a.kind] || a.kind,
        )}</span><b>${esc(a.tool ? `${a.server} / ${a.tool}` : a.server)}</b><span class="finding-savings">${savingsLine(a.savings)}</span></div><p>${esc(
          a.text_fr || "",
        )}</p><details><summary>Faits mesurés</summary>${structured(a.evidence)}${
          a.savings?.method ? `<p class="muted small">${esc(a.savings.method)}</p>` : ""
        }</details></li>`,
    );
    return `<ol class="advice">${collapsed(items, { limit: 10, key: "advice-more", noun: "conseil", list: "ol", listClass: "advice" })}</ol>`;
  }

  function methodBlock(d) {
    const method = Object.values(d.method || {});
    const thresholds = d.thresholds || {};
    return `<details class="method"><summary>Méthode et seuils</summary><ul>${method.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>${
      Object.keys(thresholds).length ? structured(thresholds) : ""
    }</details>`;
  }

  /** Sans fusion A1 : mesures exactes des appels observés (latence, échecs, octets). */
  function observed(d) {
    const o = d.observed || {};
    const servers = o.servers || [],
      tools = o.tools || [];
    const note = `<p class="note">Classement détaillé indisponible : ${esc(d.detail || "fusion des statistiques MCP absente")}. Mesures observées ci-dessous.</p>`;
    if (!servers.length) return note + empty(`Aucun appel MCP sur cette période (${periodLabel(scope.period)}).`);
    const row = (r, label) =>
      `<tr><td class="clip" title="${esc(label)}">${esc(label)}</td><td class="r num">${esc(F.int(r.sessions))}</td><td class="r num">${esc(
        F.int(r.calls),
      )}</td><td class="r num" title="Médiane ${esc(ms(r.median_ms))}">${esc(ms(r.p95_ms))}</td><td class="r num">${esc(F.int(r.failures))}${
        r.failure_rate_pct != null ? ` <span class="muted">(${esc(F.num(r.failure_rate_pct))} %)</span>` : ""
      }</td><td class="r num">${esc(F.bytes(r.output_bytes))}</td></tr>`;
    const head = `<thead><tr><th scope="col">Nom</th><th scope="col" class="r">Sessions</th><th scope="col" class="r">Appels</th><th scope="col" class="r">p95</th><th scope="col" class="r">Échecs</th><th scope="col" class="r">Octets de sortie</th></tr></thead>`;
    return `${note}${panel("Serveurs observés", `<div class="table-wrap"><table class="table">${head}<tbody>${servers
      .map((s) => row(s, s.mcp))
      .join("")}</tbody></table></div>`)}${panel("Outils observés", `<div class="table-wrap"><table class="table">${head}<tbody>${tools
      .slice(0, 100)
      .map((t) => row(t, `${t.mcp} / ${t.tool}`))
      .join("")}</tbody></table></div>`)}<details class="method"><summary>Méthode</summary><ul>${Object.values(o.method || {})
      .map((m) => `<li>${esc(m)}</li>`)
      .join("")}</ul></details>`;
  }

  return {
    title: "MCP",
    async render() {
      frame();
      await load();
    },
    onQuery(next) {
      scope = scopeFrom(next);
      frame();
      load();
    },
    onLive(kind) {
      if (["session", "sessions", "resync"].includes(kind)) refresh();
    },
    destroy() {
      life.dispose();
      refresh.cancel();
      main.onclick = null;
    },
  };
}
