// Page Tokens : où partent les tokens sur la période (familles d'outils, serveurs MCP, agents, modèles, projets,
// outils), sorties les plus relues, cache (lecture, reconstructions) et sessions les plus consommatrices.
import * as F from "./format.js";
import { $, api, barList, card, empty, esc, panel, patch, tok } from "./dom.js";
import { bindScope, scopeBar, scopeFrom, sessionHref } from "./context.js";
import { agentLabel, bars, buildHash, familyLabel, latest, lifetime, periodLabel, queryString, throttle, unitTokens } from "./shape.js";

export default function tokensView({ main, query }) {
  let scope = scopeFrom(query);
  let data = null;
  const expanded = new Set();
  const ticket = latest();
  const life = lifetime();
  const refresh = throttle(() => load(), 8000);
  let retries = 0;

  function frame() {
    main.innerHTML = `<header class="page-head"><div><h1>Tokens</h1><p class="lead">Où partent les tokens : ce que les sorties d’outils ajoutent au contexte, ce qui est relu, et ce que coûte chaque modèle.</p></div>${scopeBar(
      scope,
    )}</header><div id="tk-status" class="status-line" aria-live="polite">Calcul en cours…</div><div id="tk-body"></div>`;
    bindScope(main, "tokens", scope);
    main.onclick = (event) => {
      const button = event.target.closest("[data-expand]");
      if (!button) return;
      const key = button.dataset.expand;
      if (expanded.has(key)) expanded.delete(key);
      else expanded.add(key);
      draw();
    };
  }

  async function load() {
    const id = ticket.next();
    const q = queryString({ period: scope.period, project: scope.project });
    try {
      const [tokens, overview] = await Promise.all([api(`/api/tokens?${q}`), api(`/api/overview?${q}`)]);
      if (!ticket.valid(id) || !life.alive) return;
      data = { tokens, overview };
      draw();
    // * Agrégat en cours de recalcul : relu quelques fois, jamais après la sortie de la page.
      retries = tokens.stale ? retries + 1 : 0;
      if (tokens.stale && retries <= 5) life.later(() => refresh(), 3000);
    } catch (error) {
      if (ticket.valid(id) && life.alive) patch($("#tk-status", main), "");
      if (ticket.valid(id) && life.alive) patch($("#tk-body", main), empty("La ventilation des tokens ne peut pas être chargée.", esc(error.message)));
    }
  }

  const more = (key, total, limit) =>
    total > limit
      ? `<button type="button" class="link small" data-expand="${key}" data-focus="expand-${key}" aria-expanded="${expanded.has(key)}">${
          expanded.has(key) ? "Réduire" : `Afficher les ${F.int(total)}`
        }</button>`
      : "";
  const limitOf = (key, base) => (expanded.has(key) ? 200 : base);

  function draw() {
    const t = data.tokens.data || {},
      o = data.overview.data || {};
    const totals = t.totals || {};
    patch($("#tk-status", main), data.tokens.stale ? "Mise à jour en arrière-plan…" : "");
    if (!totals.sessions) {
      patch(
        $("#tk-body", main),
        empty(
          `Aucune session sur cette période (${periodLabel(scope.period)}).`,
          "",
          `<a class="button" href="${buildHash("tokens", null, { period: "all", project: scope.project })}">Voir toute la période</a>`,
        ),
      );
      return;
    }
    const measured = totals.measured_sessions || 0;
    const header = `<div class="cards">${[
      card("Tokens non cachés + sortie", tok(totals.unit_tokens), "Unité des gains"),
      card("Entrée lue en cache", tok(totals.cached_input), "Relue à chaque requête, environ 10 % du tarif"),
      card("Écriture en cache", tok(totals.cache_write), "Comprise dans l’entrée non cachée"),
      card("Coût estimé", esc(F.usd(totals.cost_usd)), `${F.int(totals.priced_sessions)} sessions chiffrées · tarifs publics`),
      card("Lecture du cache", esc(F.percent(totals.cache_hit_ratio)), "Part de l’entrée lue en cache"),
      card("Sessions mesurées", `${esc(F.int(measured))} <span class="muted small">/ ${esc(F.int(totals.sessions))}</span>`, measured < totals.sessions ? "Les autres n’ont pas de relevé de tokens" : "Toutes ont un relevé"),
    ].join("")}</div>`;
    if (!measured) {
      patch(
        $("#tk-body", main),
        header +
          empty(
            "Aucun relevé de tokens sur cette période.",
            "Les tokens viennent des relevés écrits par le client (transcripts Claude Code, rollouts Codex). Vérifiez la collecte dans la page Santé.",
            `<a class="button" href="#/sante">Santé de la collecte</a>`,
          ),
      );
      return;
    }
    const both = (r) => (Number(r.tokens_added) || 0) + (Number(r.tokens_reread) || 0);
    const addedExtra = (b) =>
      `${tok(b.row.tokens_added)} ajoutés · ${tok(b.row.tokens_reread)} relus · ${F.plural(b.row.calls || 0, "appel")} · ${F.plural(b.row.sessions || 0, "session")}`;
    const unitExtra = (b) =>
      `${tok(b.row.uncached_input)} non cachés · ${tok(b.row.output)} sortie · ${tok(b.row.cached_input)} lus en cache${
        b.row.cost_usd ? ` · ${esc(F.usd(b.row.cost_usd))}` : ""
      }`;
    const block = (key, title, rows, value, opts, base = 10) =>
      panel(title, barList(bars(rows, value, { ...opts, limit: limitOf(key, base) }), opts), { aside: more(key, (rows || []).length, base) });
    const serverExtra = (b) =>
      `${addedExtra(b)}${b.row.definitions_reread_est ? ` · définitions ≈ ${tok(b.row.definitions_reread_est)} relus (estimation)` : ""}`;
    const projects = (o.by_project || []).map((p) => ({ ...p, key: p.id }));
    const body = `${header}
<div class="grid-2">${block("family", "Par famille d’outils", t.by_family, both, { label: (r) => familyLabel(r.key), extra: addedExtra })}${block(
      "server",
      "Par serveur MCP",
      t.by_mcp_server,
      both,
      { label: (r) => r.key, extra: serverExtra, link: () => buildHash("mcp", null, { period: scope.period, project: scope.project }) },
    )}</div>
<div class="grid-2">${block("agent", "Par agent", t.by_agent, unitTokens, { label: (r) => agentLabel(r.key), extra: unitExtra })}${block(
      "model",
      "Par modèle",
      t.by_model,
      unitTokens,
      { extra: unitExtra },
    )}</div>
<div class="grid-2">${block("project", "Par projet", projects, (r) => r.tokens, {
      label: (r) => r.name || "Sans projet",
      extra: (b) => `${F.plural(b.row.sessions, "session")} · ${F.plural(b.row.calls, "appel")}`,
      link: (b) => buildHash("tokens", null, { period: scope.period, project: b.row.id }),
    })}${block("tool", "Par outil", t.by_tool, both, { extra: addedExtra })}</div>
${panel("Sorties les plus relues", outputs(t.top_outputs), { note: "Une sortie ajoutée au contexte est relue par chaque requête suivante de la même fenêtre : c’est là que se cachent les gros volumes." })}
${panel("Cache", cache(t.cache), { note: esc(t.cache?.method || "") })}
${panel("Sessions les plus consommatrices", sessions(t.top_sessions))}
<details class="method"><summary>Méthode</summary><ul>${Object.values(t.method || {})
      .map((m) => `<li>${esc(m)}</li>`)
      .join("")}</ul></details>`;
    patch($("#tk-body", main), body);
  }

  function outputs(rows) {
    if (!rows?.length) return empty("Aucune sortie relue mesurée.");
    return `<div class="table-wrap" data-keep="outputs"><table class="table"><thead><tr><th scope="col">Outil</th><th scope="col">Appel</th><th scope="col">Session</th><th scope="col" class="r">Ajoutés</th><th scope="col" class="r">Relue par</th><th scope="col" class="r">Tokens relus</th><th scope="col" class="r">Taille</th></tr></thead><tbody>${rows
      .map(
        (r) =>
          `<tr><td>${esc(familyLabel(r.family) || r.tool)}</td><td class="clip" title="${esc(r.label || "")}">${esc(r.label || r.tool || "")}</td><td><a href="${esc(
            sessionHref(r.session),
          )}">${esc(r.session_label || r.session)}</a></td><td class="r">${tok(r.tokens_added)}</td><td class="r num">${esc(
            F.plural(r.later_requests || 0, "requête"),
          )}</td><td class="r">${tok(r.tokens_reread)}</td><td class="r num">${esc(F.bytes(r.output_bytes))}</td></tr>`,
      )
      .join("")}</tbody></table></div>`;
  }

  function cache(c) {
    if (!c) return empty("Données du cache indisponibles.");
    const rows = c.top_sessions || [];
    const table = rows.length
      ? `<div class="table-wrap"><table class="table"><thead><tr><th scope="col">Session</th><th scope="col" class="r">Reconstructions</th><th scope="col" class="r">Tokens réécrits</th><th scope="col" class="r">Surcoût estimé</th><th scope="col" class="r">Lecture du cache</th></tr></thead><tbody>${rows
          .map(
            (r) =>
              `<tr><td><a href="${esc(sessionHref(r.id))}">${esc(r.label || r.id)}</a></td><td class="r num">${esc(F.int(r.rebuilds))}</td><td class="r">${tok(
                r.rebuild_write_tokens,
              )}</td><td class="r num">${esc(F.usd(r.rebuild_extra_cost_usd_est))}</td><td class="r num">${esc(F.percent(r.hit_ratio))}</td></tr>`,
          )
          .join("")}</tbody></table></div>`
      : '<p class="muted small">Aucune reconstruction du cache détectée sur cette période.</p>';
    return `<div class="mini-cards">${[
      ["Lecture du cache", esc(F.percent(c.hit_ratio))],
      ["Reconstructions", esc(F.int(c.rebuilds))],
      ["Tokens réécrits", tok(c.rebuild_write_tokens)],
      ["Surcoût estimé", esc(F.usd(c.rebuild_extra_cost_usd_est))],
    ]
      .map(([k, v]) => `<div><span>${esc(k)}</span><b>${v}</b></div>`)
      .join("")}</div>${table}`;
  }

  function sessions(rows) {
    if (!rows?.length) return empty("Aucune session mesurée.");
    return `<div class="table-wrap"><table class="table"><thead><tr><th scope="col">Session</th><th scope="col">Projet</th><th scope="col" class="r">Appels</th><th scope="col" class="r">Non cachés + sortie</th><th scope="col" class="r">Lus en cache</th><th scope="col" class="r">Coût estimé</th><th scope="col" class="r">Gain possible</th></tr></thead><tbody>${rows
      .map(
        (s) =>
          `<tr><td><a href="${esc(sessionHref(s.id))}">${esc(s.label || s.id)}</a></td><td>${esc(s.project_name || "Sans projet")}</td><td class="r num">${esc(
            F.int(s.calls),
          )}</td><td class="r">${tok(s.tokens)}</td><td class="r">${tok(s.cached_input)}</td><td class="r num">${esc(F.usd(s.cost_usd))}</td><td class="r">${tok(
            s.savings_high,
          )}</td></tr>`,
      )
      .join("")}</tbody></table></div>`;
  }

  return {
    title: "Tokens",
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
