// Page Répétitions : tâches répétées d'une session à l'autre (mine_patterns), classées par gain estimé, avec leurs
// étapes mécaniques ou de jugement, et un bouton qui écrit un brouillon (skill, outil MCP, règle) à relire.
import * as F from "./format.js";
import { $, api, code, empty, esc, panel, patch, toast } from "./dom.js";
import { bindScope, scopeBar, scopeFrom } from "./context.js";
import { ARTIFACTS, buildHash, clientLabel, latest, lifetime, normalizePattern, periodLabel, queryString, throttle } from "./shape.js";

const KINDS = {
  call_sequence: "Suite d’appels",
  mcp_chain: "Chaîne MCP",
  command: "Commande",
  delegation: "Délégation",
  guidance: "Consigne redonnée",
};

/** Étiquette d'une étape : icône + texte, jamais la couleur seule. */
export function stepTag(mechanical) {
  if (mechanical === true) return '<span class="step-kind mech"><span aria-hidden="true">⚙</span> mécanique</span>';
  if (mechanical === false) return '<span class="step-kind judge"><span aria-hidden="true">◆</span> jugement</span>';
  return '<span class="step-kind"><span aria-hidden="true">?</span> non classée</span>';
}

export default function repetitionsView({ main, query }) {
  let scope = scopeFrom(query);
  let data = null;
  const drafts = new Map(); // clé du motif -> {busy, result, error}
  const ticket = latest();
  const life = lifetime();
  const refresh = throttle(() => load(), 30000);
  let retries = 0;

  function frame() {
    main.innerHTML = `<header class="page-head"><div><h1>Répétitions</h1><p class="lead">Ce que les agents refont d’une session à l’autre : chaque motif dit ce qu’il coûte, quelles étapes sont mécaniques et quel outil le remplacerait.</p></div>${scopeBar(
      scope,
    )}</header><div id="rp-status" class="status-line" aria-live="polite">Calcul en cours…</div><div id="rp-body"></div>`;
    bindScope(main, "repetitions", scope);
    main.onclick = (event) => {
      const button = event.target.closest("[data-draft]");
      if (button) draft(button.dataset.draft);
    };
  }

  async function load() {
    const id = ticket.next();
    try {
      const result = await api(`/api/repetitions?${queryString({ period: scope.period, project: scope.project })}`);
      if (!ticket.valid(id) || !life.alive) return;
      data = result;
      draw();
    // * Agrégat en cours de recalcul : relu quelques fois, jamais après la sortie de la page.
      retries = result.stale ? retries + 1 : 0;
      if (result.stale && retries <= 5) life.later(() => refresh(), 3000);
    } catch (error) {
      if (ticket.valid(id) && life.alive) patch($("#rp-status", main), "");
      if (ticket.valid(id) && life.alive) patch($("#rp-body", main), empty("Les tâches répétées ne peuvent pas être chargées.", esc(error.message)));
    }
  }

  async function draft(key) {
    const state = drafts.get(key);
    if (state?.busy) return;
    drafts.set(key, { busy: true });
    draw();
    try {
      const result = await api(`/api/repetitions/${encodeURIComponent(key)}/draft`, { project: scope.project, period: scope.period });
      drafts.set(key, { result });
      toast(`${F.plural(result.paths?.length || 0, "fichier")} écrit${(result.paths?.length || 0) > 1 ? "s" : ""}`);
    } catch (error) {
      drafts.set(key, { error: error.message });
    }
    if (life.alive && data) draw();
  }

  function draw() {
    const d = data.data || {};
    patch($("#rp-status", main), data.stale ? "Mise à jour en arrière-plan…" : data.error ? `Dernier calcul en erreur : ${esc(data.error)}` : "");
    if (d.available === false) {
      patch(
        $("#rp-body", main),
        empty(
          "La détection des tâches répétées est indisponible dans cette version.",
          `${esc(d.detail || "")} Les autres pages restent complètes ; cette section s’affichera dès que la fonction d’analyse sera présente.`,
        ),
      );
      return;
    }
    const patterns = (d.patterns || []).map((p) => ({ raw: p, n: normalizePattern(p) }));
    if (!patterns.length) {
      patch(
        $("#rp-body", main),
        empty(
          `Aucune tâche répétée dans au moins ${F.int(d.min_sessions || 3)} sessions sur cette période (${periodLabel(scope.period)}).`,
          "Un motif doit revenir dans plusieurs sessions distinctes pour être retenu. Élargissez la période ou le projet.",
          scope.period !== "all"
            ? `<a class="button" href="${buildHash("repetitions", null, { period: "all", project: scope.project })}">Voir toute la période</a>`
            : "",
        ),
      );
      return;
    }
    patch($("#rp-body", main), `${cards(patterns)}${panel("Motifs classés par gain estimé", `<ol class="patterns">${patterns.map(item).join("")}</ol>`, {
      note: "Gains estimés en tokens non cachés + sortie, fourchette basse – haute, sur les occurrences observées. Les brouillons sont écrits sous le dossier de l’application ; rien n’est installé ni activé.",
    })}`);
  }

  function cards(patterns) {
    let low = 0,
      high = 0,
      mech = 0,
      steps = 0;
    for (const { n } of patterns) {
      low += Number(n.totalLow) || 0;
      high += Number(n.totalHigh) || 0;
      mech += Number(n.mechanicalSteps) || 0;
      steps += n.steps.length;
    }
    const card = (label, value, caption = "") =>
      `<div class="card"><div class="card-label">${esc(label)}</div><div class="card-value">${value}</div>${
        caption ? `<div class="card-caption">${esc(caption)}</div>` : ""
      }</div>`;
    return `<div class="cards">${[
      card("Motifs", esc(F.int(patterns.length))),
      card("Gain possible estimé", `<span class="num">${esc(F.range(low, high))}</span>`, "Tokens non cachés + sortie"),
      card("Étapes mécaniques", `${esc(F.int(mech))} <span class="muted small">/ ${esc(F.int(steps))}</span>`, "Automatisables sans jugement"),
    ].join("")}</div>`;
  }

  function item({ n }) {
    const state = drafts.get(n.key) || {};
    const artifact = ARTIFACTS[n.artifact] || n.artifact || "Outil";
    const stats = [
      F.plural(n.occurrences, "occurrence"),
      F.plural(n.sessions, "session"),
      F.plural(n.projects, "projet"),
      n.roundTrips != null ? `${F.plural(n.roundTrips, "aller-retour", "allers-retours")} du modèle` : "",
      n.lastSeen ? `vu en dernier ${F.dateTime(Date.parse(n.lastSeen))}` : "",
    ]
      .filter(Boolean)
      .join(" · ");
    const time = n.timeLow != null || n.timeHigh != null ? ` · ${esc(F.range(n.timeLow, n.timeHigh, F.duration))} d’attente` : "";
    const per = n.perLow != null || n.perHigh != null ? `<span class="muted small">soit ${esc(F.range(n.perLow, n.perHigh))} par occurrence</span>` : "";
    const steps = n.steps.length
      ? `<ol class="steps">${n.steps
          .map(
            (s) =>
              `<li>${stepTag(s.mechanical)} <span class="step-label">${esc(s.label)}</span>${s.variable ? ' <span class="muted small">(cible variable)</span>' : ""}${
                s.reason ? `<div class="sub-line">${esc(s.reason)}</div>` : ""
              }</li>`,
          )
          .join("")}</ol>`
      : "";
    const written = state.result?.paths || n.drafts;
    const draftBlock = state.error
      ? `<p class="warn-text" role="alert"><span aria-hidden="true">! </span>${esc(state.error)}</p>`
      : written?.length
        ? `<div class="draft-paths"><b>${state.result ? "Brouillons écrits" : "Brouillons déjà écrits"}</b>${
            state.result?.dir ? ` dans <code>${esc(state.result.dir)}</code>` : ""
          }<ul>${written.map((p) => `<li><code>${esc(p)}</code></li>`).join("")}</ul>${
            state.result?.note ? `<p class="muted small">${esc(state.result.note)}</p>` : ""
          }</div>`
        : "";
    return `<li class="pattern"><div class="pattern-head"><span class="rank num">${esc(n.rank ?? "")}</span><div class="pattern-title"><h3>${esc(n.title)}</h3><div class="sub-line">${esc(
      KINDS[n.kind] || n.kind || "Motif",
    )} · ${esc(stats)}</div></div><div class="pattern-savings"><b class="num">${esc(F.range(n.totalLow, n.totalHigh))}</b> tokens${time}<br>${per}</div></div>
${steps}
<p class="rationale"><span class="badge badge-info"><span aria-hidden="true">i</span> ${esc(artifact)} conseillé</span> ${code(n.rationale)}</p>
<div class="pattern-actions"><button type="button" class="button accent" data-draft="${esc(n.key)}" data-focus="draft-${esc(n.key)}"${state.busy ? " disabled aria-busy=\"true\"" : ""}>${
      state.busy ? "Écriture…" : "Générer un brouillon"
    }</button><span class="muted small">Skill, contrat d’outil MCP et règle (${esc(
      n.clients.map(clientLabel).join(", ") || "AGENTS.md",
    )}) à relire</span></div>${draftBlock}
<details data-key="pattern-${esc(n.key)}"><summary>Projets, exemples et méthode</summary>${
      n.projectNames.length ? `<p><b>Projets :</b> ${n.projectNames.map((p) => `<code>${esc(p)}</code>`).join(", ")}</p>` : ""
    }${
      n.examples.length
        ? `<ul class="examples">${n.examples
            .map(
              (e) =>
                `<li>${esc(clientLabel(e.client))} · ${esc(e.last_time ? F.dateTime(Date.parse(e.last_time)) : "")} · <code>${esc(
                  e.session_id || "",
                )}</code>${e.project ? ` · ${esc(e.project)}` : ""}</li>`,
            )
            .join("")}</ul>`
        : ""
    }${n.method ? `<p class="muted small">${esc(n.method)}</p>` : ""}</details></li>`;
  }

  return {
    title: "Répétitions",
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
      if (["sessions", "resync"].includes(kind)) refresh();
    },
    destroy() {
      life.dispose();
      refresh.cancel();
      main.onclick = null;
    },
  };
}
