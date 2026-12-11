// Sections de la page d'une session, rendues en HTML : arbre d'agents, budget de temps par couloir, tokens,
// signalements (proposition, preuves, gain) et détail d'un appel.
import * as F from "./format.js";
import { badge, barList, collapsed, empty, esc, numCell, prose, structured, tok } from "./dom.js";
import { agentInfo, agentLabel, bars, cleanLabel, familyLabel, treeChildren, unitTokens } from "./shape.js";
import { budgetSegments, BUDGET, category, laneBudget, statusLabel, FAILED } from "./gantt.js";

// ------------------------------------------------------------------ arbre d'agents
export function agentTree(tree, tokensByAgent) {
  if (!tree) return empty("Arbre d’agents indisponible.");
  const node = (n, depth) => {
    const info = agentInfo(n, tokensByAgent);
    const children = treeChildren(n);
    const meta = [
      info.type ? esc(info.type) : "",
      info.model ? `<span class="model">${esc(info.model)}</span>` : "",
      info.calls !== null ? `${F.plural(info.calls, "appel")}` : "",
      info.tokens !== null ? `${tok(info.tokens)} tokens` : "",
      info.duration !== null ? esc(F.duration(info.duration)) : "",
    ]
      .filter(Boolean)
      .join(" · ");
    const head = `<span class="agent-name">${esc(info.label)}</span><span class="agent-meta">${meta}</span>`;
    if (!children.length) return `<li class="agent leaf"><div class="agent-row">${head}</div></li>`;
    const items = collapsed(
      children.map((c) => node(c, depth + 1)),
      { key: `agents-more-${info.id}`, noun: "sous-agent" },
    );
    return `<li class="agent"><details data-key="agent-${esc(info.id)}"${depth < 2 ? " open" : ""}><summary class="agent-row">${head}<span class="agent-count">${F.plural(
      children.length,
      "sous-agent",
    )}</span></summary><ul>${items}</ul></details></li>`;
  };
  const roots = tree.id === "session" ? treeChildren(tree) : [tree];
  return `<ul class="agent-tree">${roots.map((r) => node(r, 0)).join("")}</ul>${
    tree.source === "console" ? '<p class="muted small">Arbre reconstruit par la console (agent_tree indisponible dans cette version).</p>' : ""
  }`;
}

// ------------------------------------------------------------------ où part le temps
export function timeBudget(timing, lanes, { live = true } = {}) {
  const rows = [];
  const source = Array.isArray(timing?.lanes) && timing.lanes.some((l) => l.budget) ? "timing" : "console";
  if (source === "timing")
    for (const l of timing.lanes) rows.push({ label: cleanLabel(l.label) || agentLabel(l.agent_id), budget: l.budget });
  else for (const lane of lanes) rows.push({ label: lane.label, budget: laneBudget(lane, { live }) });
  const shown = rows.filter((r) => budgetSegments(r.budget).length);
  if (!shown.length) return empty("Aucun intervalle mesuré.");
  const legend = BUDGET.filter(([key]) => source === "timing" || !["wait_ms", "pre_exec_ms"].includes(key))
    .map(([, label, color]) => `<span><i style="background:${color}"></i>${esc(label)}</span>`)
    .join("");
  const items = shown.map((r) => {
    const parts = budgetSegments(r.budget);
    const total = parts.reduce((n, p) => n + p.ms, 0);
    const summary = parts.map((p) => `${p.label} ${F.duration(p.ms)} (${F.percent(p.share)})`).join(", ");
    return `<li><div class="budget-head"><span>${esc(r.label)}</span><span class="num muted">${esc(F.duration(total))}</span></div><div class="stack" role="img" aria-label="${esc(
      `${r.label} : ${summary}`,
    )}">${parts
      .map((p) => `<span style="width:${(p.share * 100).toFixed(2)}%;background:${p.color}" title="${esc(`${p.label} : ${F.duration(p.ms)} (${F.percent(p.share)})`)}"></span>`)
      .join("")}</div></li>`;
  });
  const body = collapsed(items, { key: "budget-more", noun: "couloir", list: "ol", listClass: "budget" });
  const note =
    source === "timing"
      ? "Chaque instant d’un couloir compte une seule fois (session_timing)."
      : `Calcul de la console (session_timing indisponible) : un instant compte une fois, échec > outil > modèle ; attente et avant exécution non mesurées${live ? "" : " ; appels sans fin observée : seul leur début compte"}.`;
  return `<div class="legend small">${legend}</div><ol class="budget">${body}</ol><p class="muted small">${esc(note)}</p>`;
}

// ------------------------------------------------------------------ tokens
export function tokenSection(t) {
  if (!t) return empty("Ventilation des tokens indisponible pour cette session.");
  const totals = t.totals || {};
  const cache = t.cache || {};
  const head = t.measured
    ? `<div class="mini-cards">${[
        ["Entrée non cachée", tok(totals.uncached_input)],
        ["Sortie", tok(totals.output)],
        ["Entrée lue en cache", tok(totals.cached_input)],
        ["Écriture en cache", tok(totals.cache_write)],
        ["Coût estimé", esc(totals.cost_usd_low != null && totals.cost_usd_high != null && totals.cost_usd_low !== totals.cost_usd_high ? F.range(totals.cost_usd_low, totals.cost_usd_high, F.usd) : F.usd(totals.cost_usd_est))],
        ["Lecture du cache", esc(F.percent(cache.hit_ratio))],
      ]
        .map(([k, v]) => `<div><span>${esc(k)}</span><b>${v}</b></div>`)
        .join("")}</div>`
    : `<div class="note">Tokens non mesurés pour cette session : ${esc(
        (t.provenance || "aucun relevé du client").slice(0, 400),
      )} Les tailles de sortie restent affichées.</div>`;
  const both = (r) => (Number(r.tokens_added) || 0) + (Number(r.tokens_reread) || 0);
  const sizeOrTokens = t.measured ? both : (r) => Number(r.output_bytes) || 0;
  const fmt = t.measured ? tok : (v) => numCell(F.bytes(v));
  const addedExtra = (b) => (t.measured ? `${tok(b.row.tokens_added)} ajoutés · ${tok(b.row.tokens_reread)} relus · ${F.plural(b.row.calls, "appel")}` : F.plural(b.row.calls, "appel"));
  const unitExtra = (b) => `${F.int(b.row.requests)} requêtes · ${tok(b.row.cached_input)} lus en cache`;
  const families = bars(t.by_family, sizeOrTokens, { label: (r) => familyLabel(r.family), limit: 10 });
  const servers = bars(t.by_mcp_server, sizeOrTokens, { label: (r) => r.server, limit: 8 });
  const models = bars(t.by_model, unitTokens, { label: (r) => r.model, limit: 6 });
  const agents = bars(t.by_agent, unitTokens, { label: (r) => cleanLabel(r.label) || agentLabel(r.agent_id), limit: 8 });
  const block = (title, list, opts) => `<div class="sub"><h3>${esc(title)}</h3>${barList(list, opts)}</div>`;
  return `${head}<div class="grid-2 tight">${block(t.measured ? "Familles d’outils" : "Taille des sorties par famille", families, {
    fmt,
    extra: addedExtra,
    empty: "Aucune sortie d’outil.",
  })}${block("Serveurs MCP", servers, { fmt, extra: addedExtra, empty: "Aucun appel MCP." })}${block("Modèles", models, {
    extra: unitExtra,
    empty: "Aucun relevé par modèle.",
  })}${block("Agents", agents, { extra: unitExtra, empty: "Aucun relevé par agent." })}</div>${topOutputs(t.top_outputs)}${cacheBlock(cache)}`;
}

function topOutputs(rows) {
  if (!rows?.length) return "";
  return `<div class="sub"><h3>Sorties les plus relues</h3><div class="table-wrap"><table class="table"><thead><tr><th scope="col">Outil</th><th scope="col">Appel</th><th scope="col" class="r">Ajoutés</th><th scope="col" class="r">Relue par</th><th scope="col" class="r">Tokens relus</th><th scope="col" class="r">Taille</th></tr></thead><tbody>${rows
    .slice(0, 15)
    .map(
      (r) =>
        `<tr><td>${esc(familyLabel(r.family) || r.tool)}</td><td class="clip"><button type="button" class="link" data-call-key="${esc(r.key)}" title="${esc(
          r.label || "",
        )}">${esc(r.label || r.tool || "appel")}</button></td><td class="r">${tok(r.tokens_added)}</td><td class="r num">${esc(F.plural(r.later_requests, "requête"))}</td><td class="r">${tok(
          r.tokens_reread,
        )}</td><td class="r num">${esc(F.bytes(r.output_bytes))}</td></tr>`,
    )
    .join("")}</tbody></table></div></div>`;
}

function cacheBlock(cache) {
  if (!cache || !cache.requests) return "";
  const rebuilds = cache.rebuilds || [];
  const list = rebuilds.length
    ? `<div class="table-wrap"><table class="table"><thead><tr><th scope="col">Heure</th><th scope="col">Agent</th><th scope="col" class="r">Entrée</th><th scope="col" class="r">Réécrite en cache</th><th scope="col" class="r">Pause avant</th><th scope="col" class="r">Surcoût estimé</th></tr></thead><tbody>${rebuilds
        .slice(0, 10)
        .map(
          (r) =>
            `<tr><td class="num">${esc(F.clockMs(F.toMs(r.ns)))}</td><td>${esc(agentLabel(r.agent_id))}</td><td class="r">${tok(r.input_tokens)}</td><td class="r">${tok(
              r.cache_write_tokens,
            )} <span class="muted">(${esc(F.percent(r.share))})</span></td><td class="r num">${esc(F.duration(r.idle_gap_ms))}</td><td class="r num">${esc(
              F.usd(r.extra_cost_usd_est),
            )}</td></tr>`,
        )
        .join("")}</tbody></table></div>`
    : '<p class="muted small">Aucune reconstruction du cache détectée.</p>';
  return `<div class="sub"><h3>Cache</h3><p>Lecture du cache : <b>${esc(F.percent(cache.hit_ratio))}</b> de l’entrée · ${esc(
    F.plural(cache.rebuilds_total || 0, "reconstruction"),
  )} (${tok(cache.rebuild_write_tokens)} tokens réécrits${cache.rebuild_extra_cost_usd_est ? `, surcoût estimé ${esc(F.usd(cache.rebuild_extra_cost_usd_est))}` : ""}).</p>${list}<p class="muted small">${esc(
    cache.note || "",
  )}</p></div>`;
}

// ------------------------------------------------------------------ signalements
const CONFIDENCE = { high: "Confiance élevée", medium: "Confiance moyenne", low: "Confiance faible" };

export function savingsLine(s) {
  if (!s || typeof s !== "object") return '<span class="muted">Gain non chiffré</span>';
  const parts = [];
  if (s.uncached_low != null || s.uncached_high != null)
    parts.push(`<b class="num" title="Tokens non cachés + sortie">${esc(F.range(s.uncached_low, s.uncached_high))} tokens</b>`);
  if (s.time_ms_low != null || s.time_ms_high != null) parts.push(`${esc(F.range(s.time_ms_low, s.time_ms_high, F.duration))} d’attente`);
  if (s.cost_usd_low != null || s.cost_usd_high != null) parts.push(esc(F.range(s.cost_usd_low, s.cost_usd_high, F.usd)));
  return parts.length ? parts.join(" · ") : '<span class="muted">Gain non chiffré</span>';
}

function evidenceTable(refs) {
  if (!refs?.length) return "";
  return `<div class="table-wrap"><table class="table compact"><thead><tr><th scope="col">#</th><th scope="col">Outil</th><th scope="col">Cible</th><th scope="col">Statut</th><th scope="col" class="r">Durée</th><th scope="col" class="r">Sortie</th></tr></thead><tbody>${refs
    .map(
      (r) =>
        `<tr><td class="num">${esc(r.seq ?? "")}</td><td>${esc(r.tool || "")}</td><td class="clip" title="${esc(r.target || r.label || "")}">${esc(r.target || r.label || "")}</td><td>${statusBadge(
          r.status,
        )}</td><td class="r num">${esc(F.duration(r.duration_ms))}</td><td class="r num">${esc(F.bytes(r.output_size_bytes))}</td></tr>`,
    )
    .join("")}</tbody></table></div>`;
}

export function findingCard(f) {
  const id = f.finding_id || f.id;
  const mark = f.feedback?.mark;
  const proposal = f.proposal?.text
    ? `<div class="proposal"><b>Proposition :</b> ${prose(f.proposal.text)}${
        f.proposal.requires_judgment ? `<div class="muted small">À vérifier : ${prose(f.proposal.requires_judgment)}</div>` : ""
      }</div>`
    : "";
  const refs = f.call_refs || [];
  const counter = f.counter_indications?.length
    ? `<details data-key="ci-${esc(id)}"><summary>Contre-indications (${f.counter_indications.length})</summary><ul>${f.counter_indications
        .map((c) => `<li>${prose(c)}</li>`)
        .join("")}</ul></details>`
    : "";
  return `<article class="finding${mark === "false-positive" ? " dismissed" : ""}" data-finding="${esc(id)}">
<header><h3>${esc(f.title || f.rule_id || "Signalement")}</h3><div class="tags">${badge("info", f.rule_id || f.kind || "règle")}${
    f.confidence ? badge(f.confidence === "high" ? "ok" : f.confidence === "low" ? "off" : "pending", CONFIDENCE[f.confidence] || f.confidence) : ""
  }${mark ? badge(mark === "false-positive" ? "off" : "ok", mark === "false-positive" ? "Faux positif" : "Utile") : ""}</div></header>
<p class="savings-line">Gain possible : ${savingsLine(f.savings)}</p>
${f.explanation ? `<p>${prose(f.explanation)}</p>` : ""}${proposal}
<details data-key="ev-${esc(id)}"><summary>Preuves${refs.length ? ` (${F.plural(f.call_refs_total || refs.length, "appel")})` : ""}</summary>${evidenceTable(refs)}${
    f.evidence ? `<div class="evidence">${structured(f.evidence)}</div>` : ""
  }</details>
${f.savings?.method ? `<details data-key="me-${esc(id)}"><summary>Méthode de l’estimation</summary><p class="small">${prose(f.savings.method)}</p>${f.savings.basis ? `<p class="muted small">${prose(f.savings.basis)}</p>` : ""}</details>` : ""}
${counter}
<footer class="finding-actions"><button type="button" class="button small" data-feedback="relevant" data-id="${esc(id)}">Utile</button><button type="button" class="button small" data-feedback="false-positive" data-id="${esc(
    id,
  )}">Faux positif</button>${mark ? `<button type="button" class="link small" data-feedback="clear" data-id="${esc(id)}">Effacer l’avis</button>` : ""}<button type="button" class="link small" data-finding-detail="${esc(
    id,
  )}">Détail complet</button></footer></article>`;
}

// ------------------------------------------------------------------ appels
export const statusBadge = (status) =>
  badge(FAILED.has(status) ? "error" : status === "success" ? "ok" : status === "open" ? "pending" : "off", statusLabel(status));

export const toolName = (c) =>
  c.mcp_server ? `${c.mcp_server} / ${c.mcp_tool || c.tool_name}` : c.tool_name || c.tool || "Outil inconnu";

export function callRow(c, agentName) {
  const start = F.toMs(c.start_ns ?? c.end_ns);
  const reliable = c.duration_reliable !== false;
  return `<tr data-call="${esc(c.id)}"><td class="num" title="${esc(F.fullDate(start))}">${esc(F.clockMs(start))}</td><td>${esc(agentName(c.agent_id))}</td><td class="clip"><span class="cat" style="background:${
    category(c.category).color
  }" aria-hidden="true"></span><button type="button" class="link" data-call-id="${esc(c.id)}">${esc(toolName(c))}</button><div class="sub-line" title="${esc(
    c.target || c.label || "",
  )}">${esc(c.label || c.target || "")}</div></td><td>${statusBadge(c.status)}${c.error_summary ? `<div class="sub-line warn-text" title="${esc(c.error_summary)}">${esc(c.error_summary)}</div>` : ""}</td><td class="r num" title="${esc(
    c.duration_source || "",
  )}">${reliable ? esc(F.duration(c.duration_ms)) : '<span class="muted" title="Durée reconstruite peu fiable">?</span>'}</td><td class="r num">${esc(F.bytes(c.output_size_bytes))}</td><td class="r">${tok(c.tokens)}</td></tr>`;
}

export function callDetail(d) {
  const c = d.call || {};
  const start = F.toMs(c.start_ns),
    end = F.toMs(c.end_ns);
  const meta = [
    ["Début", F.clockMs(start)],
    ["Fin", F.clockMs(end)],
    ["Durée", `${F.duration(c.duration_ms)}${c.duration_source ? ` (${c.duration_source})` : ""}`],
    ["Sortie", `${F.bytes(c.output_size_bytes)}${c.output_truncated ? " · tronquée" : ""}`],
    ["Tokens", c.tokens == null ? "non mesurés" : F.int(c.tokens)],
    ["Modèle", c.model_observed || c.model || "inconnu"],
    ["Agent", c.agent_id ? agentLabel(c.agent_id) : "Agent principal"],
    ["Catégorie", category(c.category).label],
  ];
  return `<div class="detail-head">${statusBadge(c.status)}<h3>${esc(toolName(c))}</h3></div><p class="muted break">${esc(c.target || c.label || "")}</p>
<dl class="meta-grid">${meta.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>
${c.error_summary ? `<div class="note warn">${esc(c.error_summary)}</div>` : ""}
<section class="sub"><h3>Sortie native</h3><pre class="output" id="native-output">${esc(
    d.output?.text || "La sortie n’est pas conservée dans les observations. Elle peut être relue dans le journal natif du client, secrets masqués ; rien n’est exécuté.",
  )}</pre><div class="row"><button type="button" class="button small" id="capture-output" data-project="${esc(d.project)}" data-call="${esc(c.id)}">Relire la sortie native (masquée)</button><span class="muted small" id="native-note">${esc(
    d.output ? (d.output.complete ? "Sortie entière conservée" : "Extrait conservé") : d.output_note || "",
  )}</span></div></section>
<details><summary>Paramètres</summary>${structured(c.params)}</details>
<details><summary>Preuves et avertissements</summary>${structured({ preuves: c.evidence, avertissements: c.warnings, code_de_sortie: c.exit_code })}</details>
<details><summary>Observations sources (${F.int((d.events || []).length)})</summary>${structured(d.events)}</details>
<details><summary>Export complet de l’appel</summary>${structured(c)}</details>`;
}
