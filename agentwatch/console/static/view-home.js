// Accueil : chiffres clés de la période, ce qui consomme le plus, gains possibles, sessions en direct et bandeau de
// collecte. Rafraîchi en place par le flux (au plus toutes les 5 s).
import * as F from "./format.js";
import { $, api, badge, barList, card, code, empty, esc, issuesBanner, panel, patch, tok } from "./dom.js";
import { bindScope, scopeBar, scopeFrom, sessionHref, store } from "./context.js";
import {
  agentLabel,
  allTokens,
  bars,
  buildHash,
  clientLabel,
  familyLabel,
  gains,
  healthIssues,
  costCaption,
  latest,
  lifetime,
  periodLabel,
  queryString,
  throttle,
  unitTokens,
} from "./shape.js";

export default function home({ main, query }) {
  let scope = scopeFrom(query);
  const ticket = latest();
  const life = lifetime();
  let retries = 0;
  const refresh = throttle(() => load(), 5000);

  async function load() {
    const id = ticket.next();
    const q = queryString({ period: scope.period, project: scope.project });
    const [overview, tokens, patterns, live, health] = await Promise.allSettled([
      api(`/api/overview?${q}`),
      api(`/api/tokens?${q}`),
      api(`/api/repetitions?${q}`),
      api(`/api/sessions?${queryString({ live: 1, limit: 8, project: scope.project })}`),
      api("/api/health"),
    ]);
    if (!ticket.valid(id) || !life.alive) return;
    const value = (r) => (r.status === "fulfilled" ? r.value : null);
    const data = {
      overview: value(overview),
      tokens: value(tokens),
      patterns: value(patterns),
      live: value(live),
      health: value(health),
      error: overview.status === "rejected" ? overview.reason.message : null,
    };
    if (data.health) store.health = data.health;
    draw(data);
    const stale = [data.overview, data.tokens, data.patterns].some((d) => d?.stale);
    if (stale && retries++ < 5) life.later(() => refresh(), 3000);
    else if (!stale) retries = 0;
  }

  function frame() {
    main.innerHTML = `<header class="page-head"><div><h1>Accueil</h1><p class="lead">Ce qui consomme des tokens, ce qui pourrait être économisé et ce qui tourne en ce moment.</p></div>${scopeBar(
      scope,
    )}</header><div id="home-banner"></div><div id="home-status" class="status-line" aria-live="polite">Calcul des chiffres…</div><div id="home-cards" class="cards"></div><div class="grid-2"><div id="home-consume"></div><div id="home-gains"></div></div><div id="home-live"></div>`;
    bindScope(main, "accueil", scope);
  }

  function draw(d) {
    patch($("#home-banner", main), issuesBanner(healthIssues(d.health)));
    if (d.error) {
      patch($("#home-status", main), "");
      patch($("#home-cards", main), empty("Les chiffres ne peuvent pas être calculés.", esc(d.error)));
      return;
    }
    const o = d.overview?.data || {},
      t = o.totals || {};
    patch(
      $("#home-status", main),
      [d.overview, d.tokens].some((x) => x?.stale) ? "Mise à jour des chiffres en arrière-plan…" : "",
    );
    if (!t.sessions) {
      patch($("#home-cards", main), noSessions(d.health));
      for (const id of ["#home-consume", "#home-gains", "#home-live"]) patch($(id, main), "");
      return;
    }
    patch($("#home-cards", main), cards(t, d.live));
    patch($("#home-consume", main), consumption(d.tokens?.data, o));
    patch($("#home-gains", main), gainsPanel(o, d.patterns?.data));
    patch($("#home-live", main), livePanel(d.live));
  }

  function noSessions(health) {
    if (scope.period !== "all" || scope.project) {
      const href = buildHash("accueil", null, { period: "all", project: "" });
      return empty(
        `Aucune session sur cette période (${periodLabel(scope.period)}).`,
        "Les sessions sont rattachées à une période par leur dernière activité.",
        `<a class="button" href="${href}">Voir toutes les sessions</a>`,
      );
    }
    const rows = (health?.collection || []).filter((r) => r && r.client);
    const detail = rows.length
      ? `<ul class="plain">${rows
          .map(
            (r) =>
              `<li>${badge(r.state === "ok" ? "ok" : r.state === "stale" ? "error" : "warn", clientLabel(r.client))} ${esc(
                r.detail_fr || "",
              )}${r.fix_fr ? `<br><span class="fix">Pour l’activer : ${code(r.fix_fr)}</span>` : ""}</li>`,
          )
          .join("")}</ul>`
      : "";
    return empty(
      "Aucune session collectée pour l’instant.",
      `Lancez <code>agentwatch start</code> : la collecte lit les transcripts Claude Code et les rollouts Codex, sans hook. Travaillez ensuite avec un agent ; la session apparaît ici en quelques secondes.${detail}`,
      `<a class="button" href="#/sante">Voir l’état de la collecte</a>`,
    );
  }

  function cards(t, live) {
    const unit = unitTokens(t),
      all = allTokens(t);
    const errorRate = t.calls ? t.errors / t.calls : null;
    return [
      card(
        "Tokens non cachés + sortie",
        tok(unit),
        `Total avec lectures en cache : ${tok(all)}`,
        { hint: "Unité des gains : entrée non mise en cache + sortie. L’entrée lue en cache coûte environ 10 % du tarif." },
      ),
      card(
        "Coût estimé",
        esc(F.usd(t.cost_usd)),
        esc(costCaption(t)),
        { hint: "Estimation aux tarifs publics ; aucune donnée de facturation n’est lue." },
      ),
      card(
        "Gain possible estimé",
        `<span class="num" title="${esc(`${F.int(t.savings_low)} à ${F.int(t.savings_high)} tokens`)}">${esc(
          F.range(t.savings_low, t.savings_high),
        )}</span>`,
        "Tokens non cachés + sortie, hors faux positifs",
        { tone: "accent", hint: "Somme des estimations des signalements, plafonnée par session." },
      ),
      card(
        "Sessions",
        esc(F.int(t.sessions)),
        `${F.int(live?.total ?? 0)} en direct${t.pending ? ` · ${F.int(t.pending)} en analyse` : ""}`,
      ),
      card("Appels d’outils", esc(F.int(t.calls)), `${F.int(t.requests)} requêtes au modèle`),
      card(
        "Erreurs",
        esc(F.int(t.errors)),
        errorRate === null ? "" : `${F.percent(errorRate, 1)} des appels`,
        { tone: errorRate > 0.05 ? "warn" : "" },
      ),
    ].join("");
  }

  function consumption(tokens, overview) {
    if (!tokens) return panel("Ce qui consomme le plus", empty("Ventilation indisponible."));
    const both = (r) => (Number(r.tokens_added) || 0) + (Number(r.tokens_reread) || 0);
    const addedExtra = (b) =>
      `<span title="Tokens ajoutés au contexte par les sorties, puis relus par les requêtes suivantes">${tok(
        b.row.tokens_added,
      )} ajoutés · ${tok(b.row.tokens_reread)} relus</span>`;
    const unitExtra = (b) => `${F.int(b.row.requests)} requêtes · ${tok(b.row.cached_input)} lus en cache`;
    const families = bars(tokens.by_family, both, { label: (r) => familyLabel(r.key), limit: 6 });
    const servers = bars(tokens.by_mcp_server, both, { label: (r) => r.key, limit: 6 });
    const agents = bars(tokens.by_agent, unitTokens, { label: (r) => agentLabel(r.key), limit: 6 });
    const models = bars(tokens.by_model?.length ? tokens.by_model : (overview.by_model || []).map((m) => ({ ...m, key: m.model })), unitTokens, {
      limit: 6,
    });
    const block = (title, list, opts) => `<div class="sub"><h3>${esc(title)}</h3>${barList(list, opts)}</div>`;
    return panel(
      "Ce qui consomme le plus",
      `<div class="grid-2 tight">${block("Familles d’outils", families, {
        extra: addedExtra,
        empty: "Aucune sortie d’outil mesurée.",
      })}${block("Serveurs MCP", servers, {
        extra: addedExtra,
        link: () => buildHash("mcp", null, { period: scope.period, project: scope.project }),
        empty: "Aucun appel MCP mesuré.",
      })}${block("Agents", agents, { extra: unitExtra, empty: "Aucun relevé par agent." })}${block("Modèles", models, {
        extra: unitExtra,
        empty: "Aucun relevé par modèle.",
      })}</div>`,
      {
        aside: `<a href="${buildHash("tokens", null, { period: scope.period, project: scope.project })}">Détail des tokens</a>`,
        note: "Outils : tokens ajoutés au contexte par leurs sorties et relus ensuite. Agents et modèles : entrée non mise en cache + sortie.",
      },
    );
  }

  function gainsPanel(overview, patterns) {
    const items = gains(overview.top_findings, patterns?.available ? patterns.patterns : [], 8);
    const body = items.length
      ? `<ol class="gains">${items
          .map((g) => {
            const href = g.kind === "finding" ? sessionHref(g.session) : buildHash("repetitions", null, { period: scope.period, project: scope.project });
            return `<li><a href="${esc(href)}"><span class="gain-title">${esc(g.title)}</span><span class="gain-meta">${
              g.kind === "finding" ? badge("info", "Signalement") : badge("ok", "Tâche répétée")
            } ${esc(g.where)}</span></a><span class="gain-value num" title="Gain estimé en tokens non cachés + sortie">${esc(
              F.range(g.low, g.high),
            )}</span></li>`;
          })
          .join("")}</ol>`
      : empty(
          "Aucun gain chiffré sur cette période.",
          "Les signalements apparaissent quand une session répète des lectures, sonde en boucle ou renvoie de grosses sorties.",
        );
    const patternNote = patterns && patterns.available === false ? " Tâches répétées : indisponibles dans cette version." : "";
    return panel("Gains possibles", body, {
      note: `Estimations en tokens non cachés + sortie (fourchette basse – haute).${patternNote}`,
    });
  }

  function livePanel(live) {
    const items = live?.items || [];
    const body = items.length
      ? `<table class="table"><thead><tr><th scope="col">Session</th><th scope="col">Client</th><th scope="col" class="r">Appels</th><th scope="col" class="r">Tokens</th><th scope="col">Dernière activité</th></tr></thead><tbody>${items
          .map(
            (s) =>
              `<tr><td><a href="${esc(sessionHref(s.id))}">${esc(s.label || s.id)}</a></td><td>${esc(clientLabel(s.client))}</td><td class="r num">${esc(
                F.int(s.calls),
              )}</td><td class="r">${tok(s.tokens)}</td><td title="${esc(F.fullDate(F.toMs(s.last_ns)))}">${esc(F.ago(F.toMs(s.last_ns)))}</td></tr>`,
          )
          .join("")}</tbody></table>`
      : `<p class="muted">Aucune session active dans les ${F.int(Math.round(store.liveWindowS / 60))} dernières minutes.</p>`;
    return panel("Sessions en direct", body, {
      aside: `<a href="${buildHash("sessions", null, { live: "1" })}">Toutes les sessions en direct</a>`,
    });
  }

  return {
    title: "Accueil",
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
      if (kind === "session" || kind === "sessions" || kind === "health" || kind === "resync") refresh();
    },
    destroy() {
      life.dispose();
      refresh.cancel();
    },
  };
}
