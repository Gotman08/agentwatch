// Page Santé : battement du collecteur, collecte par client avec la correction à appliquer, taille du store et de la
// base de la console, état de la lecture et de l'analyse, agrégats, flux en direct et versions.
import * as F from "./format.js";
import { $, api, badge, code, empty, esc, issuesBanner, panel, patch } from "./dom.js";
import { sessionHref, store } from "./context.js";
import { clientLabel, healthIssues, lifetime, throttle } from "./shape.js";

const COLLECTION = {
  ok: ["ok", "Collecte à jour"],
  stale: ["error", "En retard"],
  partial: ["warn", "Partielle"],
  off: ["off", "Désactivée"],
};
const SOURCES = { hooks: "Hooks", transcripts: "Transcripts", rollouts: "Rollouts", mixed: "Mixte" };
const READER = {
  starting: ["pending", "Démarrage"],
  backfill: ["pending", "Rattrapage"],
  watching: ["ok", "À jour"],
  error: ["error", "En erreur"],
};
const AGGREGATES = { overview: "Accueil", tokens: "Tokens", mcp: "MCP", patterns: "Répétitions" };
// * État du collecteur intégré, lu dans son battement (serveur : embedded_collector).
const EMBEDDED = {
  running: ["ok", "Lancé par la console"],
  standby: ["info", "En attente : un autre collecteur tourne"],
  starting: ["pending", "Démarrage"],
  stopped: ["warn", "Arrêté"],
  disabled: ["off", "Désactivé"],
};

/** Badge du collecteur intégré (état calculé par le serveur ; repli sur les anciens champs). */
export function embeddedState(e) {
  const state = e?.state || (!e?.enabled ? "disabled" : e.running ? "running" : "stopped");
  const [kind, label] = EMBEDDED[state] || ["info", state];
  return { kind, label: e?.restarts ? `${label} · ${e.restarts} relance${e.restarts > 1 ? "s" : ""}` : label };
}

/** Âge en secondes d'un battement, quelle que soit la forme du statut du collecteur (contrat K1 ou suivi historique). */
export function heartbeatAge(collector, now = Date.now()) {
  if (!collector) return null;
  for (const key of ["last_tick_age_s", "heartbeat_age_s", "age_s"]) if (collector[key] != null) return Number(collector[key]);
  for (const key of ["last_tick_at", "last_tick", "heartbeat_at", "last_heartbeat"]) {
    const value = collector[key];
    if (value == null) continue;
    const ms = typeof value === "number" ? (value > 1e14 ? value / 1e6 : value > 1e11 ? value : value * 1000) : Date.parse(value);
    if (Number.isFinite(ms)) return Math.max(0, (now - ms) / 1000);
  }
  return null;
}

const NOTE =
  "La console lit le store AgentWatch et analyse chaque session en arrière-plan. Elle n’écrit rien dans les dossiers des projets et n’installe aucun hook à votre insu.";

export default function healthView({ main }) {
  let health = null;
  let timer = null;
  const life = lifetime();
  const refresh = throttle(() => load(false), 5000);

  function frame() {
    main.innerHTML = `<header class="page-head"><div><h1>Santé</h1><p class="lead">La collecte, la lecture du store et l’analyse en arrière-plan : ce qui tourne, ce qui coince et comment le corriger.</p></div><div class="scope"><button type="button" class="button" id="hl-refresh">Actualiser</button></div></header><div id="hl-body"></div>`;
    $("#hl-refresh", main).onclick = () => load(true);
  }

  async function load(force) {
    const button = $("#hl-refresh", main);
    if (force && button) button.setAttribute("aria-busy", "true");
    try {
      const result = await api(`/api/health${force ? "?refresh=1" : ""}`);
      if (!life.alive) return;
      health = result;
      store.health = health;
      draw();
    } catch (error) {
      if (life.alive) patch($("#hl-body", main), empty("L’état de la console ne peut pas être lu.", esc(error.message)));
    } finally {
      button?.removeAttribute("aria-busy");
    }
  }

  function draw() {
    const h = health;
    const issues = healthIssues(h);
    patch(
      $("#hl-body", main),
      `${issuesBanner(issues, { link: false })}${issues.length ? "" : `<div class="banner banner-ok" role="status"><div class="banner-icon" aria-hidden="true">✓</div><div><strong>Tout fonctionne.</strong> La collecte est à jour et la console lit le store.</div></div>`}
<div class="grid-2">${panel("Collecteur", collector(h))}${panel("Collecte par client", collection(h.collection))}</div>
<div class="grid-2">${panel("Lecture du store", reader(h.reader))}${panel("Analyse en arrière-plan", analysis(h.analysis))}</div>
<div class="grid-2">${panel("Stockage", storage(h))}${panel("Flux en direct", stream(h))}</div>
<div class="grid-2">${panel("Agrégats", aggregates(h.aggregates))}${panel("Versions", versions(h.versions))}</div>
<p class="note">${esc(NOTE)}</p><p class="muted small">État calculé ${esc(F.ago(F.toMs(h.computed_ns)))} · heures en ${esc(F.timeZone())}</p>`,
    );
  }

  const meta = (rows) =>
    `<dl class="meta-grid">${rows
      .filter(Boolean)
      .map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${v}</dd></div>`)
      .join("")}</dl>`;

  function collector(h) {
    const c = h.collector || {};
    const e = h.embedded_collector || {};
    if (c.error) return `<p>${badge("error", "Illisible")}</p><p class="warn-text">${esc(c.error)}</p>`;
    const alive = c.alive ?? c.running;
    const age = heartbeatAge(c);
    return `${meta([
      ["État", alive ? badge("ok", "En marche") : alive === false ? badge("off", "Arrêté") : badge("info", "Inconnu")],
      ["Dernier battement", age == null ? F.DASH : esc(age < 1 ? "à l’instant" : `il y a ${F.duration(age * 1000)}`)],
      c.interval_s != null && ["Intervalle", esc(F.duration(Number(c.interval_s) * 1000))],
      c.pid && ["Processus", `<span class="num">${esc(c.pid)}</span>`],
      c.cycles != null && ["Cycles", esc(F.int(c.cycles))],
      ["Collecteur intégré", badge(embeddedState(e).kind, embeddedState(e).label)],
      c.source && ["Source", esc(c.source)],
      c.version && ["Version", esc(c.version)],
    ])}${c.last_error ? `<p class="warn-text"><span aria-hidden="true">! </span>Dernière erreur : ${esc(c.last_error)}</p>` : ""}${
      e.error ? `<p class="warn-text"><span aria-hidden="true">! </span>${esc(e.error)}</p>` : ""
    }${
      alive === false
        ? `<p class="fix">Correction : ${code("Lancez `agentwatch start` (collecte et console).")}</p>`
        : ""
    }`;
  }

  function collection(rows) {
    if (!rows) return empty("État de la collecte indisponible dans cette version.");
    if (!rows.length) return empty("Aucun client suivi.");
    return `<ul class="collection">${rows
      .map((r) => {
        if (r.error) return `<li>${badge("error", "Illisible")} ${esc(r.error)}</li>`;
        const [kind, label] = COLLECTION[r.state] || ["info", r.state || "Inconnu"];
        const last = r.last_event_ns ? F.toMs(r.last_event_ns) : r.last_event_iso ? Date.parse(r.last_event_iso) : null;
        return `<li><div class="collection-head"><b>${esc(clientLabel(r.client))}</b> ${badge(kind, label)} <span class="muted small">${esc(
          SOURCES[r.source] || r.source || "",
        )}${last ? ` · dernier événement ${esc(F.ago(last))}` : ""}</span></div>${r.detail_fr ? `<p>${code(r.detail_fr)}</p>` : ""}${
          r.fix_fr && r.state !== "ok" ? `<p class="fix">Correction : ${code(r.fix_fr)}</p>` : ""
        }</li>`;
      })
      .join("")}</ul>`;
  }

  function reader(r) {
    if (!r) return empty("Lecteur indisponible.");
    const state = typeof r === "string" ? r : r.state;
    const [kind, label] = READER[state] || ["info", state || "Inconnu"];
    const errors = r.errors || [];
    return `${meta([
      ["État", badge(kind, label)],
      ["Événements lus", esc(F.int(r.read))],
      ["Insérés", esc(F.int(r.inserted))],
      ["Doublons", esc(F.int(r.duplicates))],
      ["Invalides", esc(F.int(r.invalid))],
      ["Fichiers relus", esc(F.int(r.files))],
      r.pending_dirs ? ["Dossiers à lire", esc(F.int(r.pending_dirs))] : null,
      r.last_scan_ns && ["Dernier passage", `${esc(F.ago(F.toMs(r.last_scan_ns)))} (${esc(F.duration(r.scan_ms))})`],
    ])}<p class="muted small">Compteurs depuis le démarrage de la console ; le volume total est dans « Stockage ».</p>${
      errors.length ? `<ul class="warn-text">${errors.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""
    }`;
  }

  function analysis(a) {
    if (!a) return empty("Analyse indisponible.");
    return `${meta([
      ["En attente", a.pending ? badge("pending", F.plural(a.pending, "session")) : badge("ok", "Aucune")],
      ["Analysées depuis le démarrage", esc(F.int(a.analysed))],
      ["En erreur", a.failed ? badge("error", F.int(a.failed)) : esc("0")],
      a.requeued ? ["Remises en file", `${esc(F.int(a.requeued))} <span class="muted small">(nouvelle version d’analyse)</span>`] : null,
      a.last_session && ["Dernière", `<a href="${esc(sessionHref(a.last_session))}">${esc(a.last_session)}</a> en ${esc(F.duration(a.last_ms))}`],
    ])}${a.last_error ? `<p class="warn-text"><span aria-hidden="true">! </span>${esc(a.last_error)}</p>` : ""}${
      (a.settings_warnings || []).length
        ? `<ul class="warn-text">${a.settings_warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`
        : ""
    }`;
  }

  function storage(h) {
    const s = h.store || {},
      db = h.console_db || {};
    return meta([
      ["Store", `${esc(F.bytes(s.bytes))} · ${esc(F.plural(s.files || 0, "fichier"))}`],
      ["Sessions", esc(F.int(s.sessions))],
      ["Événements", esc(F.int(s.events))],
      ["Base de la console", `${esc(F.bytes(db.bytes))}`],
      ["Dossier des données", `<code class="path">${esc(h.source_home || "")}</code>`],
      ["Base", `<code class="path">${esc(db.path || h.storage || "")}</code>`],
    ]);
  }

  function stream(h) {
    const s = h.stream || {};
    const state = $("#live")?.dataset.state || "connecting";
    const labels = { live: ["ok", "Connecté"], connecting: ["pending", "Connexion"], reconnecting: ["warn", "Reconnexion"], offline: ["error", "Hors ligne"] };
    const [kind, label] = labels[state] || labels.connecting;
    return meta([
      ["Cette page", badge(kind, label)],
      ["Clients connectés", esc(F.int(s.clients))],
      ["Battement du flux", esc(F.duration((Number(s.heartbeat_s) || 0) * 1000))],
      ["Session « en direct »", `activité depuis moins de ${esc(F.duration((Number(h.live_window_s) || store.liveWindowS) * 1000))}`],
    ]);
  }

  function aggregates(rows) {
    if (!rows?.length) return empty("Aucun agrégat calculé pour l’instant.");
    return `<div class="table-wrap"><table class="table compact"><thead><tr><th scope="col">Vue</th><th scope="col" class="r">Génération</th><th scope="col">Calculé</th><th scope="col" class="r">Durée</th><th scope="col">État</th></tr></thead><tbody>${rows
      .map(
        (r) =>
          `<tr><td>${esc(AGGREGATES[r.name] || r.name)}</td><td class="r num">${esc(F.int(r.generation))}</td><td>${esc(
            r.computed_ns ? F.ago(F.toMs(r.computed_ns)) : "jamais",
          )}</td><td class="r num">${esc(F.duration(r.duration_ms))}</td><td>${r.error ? `${badge("error", "Erreur")} <span class="small">${esc(r.error)}</span>` : badge("ok", "OK")}</td></tr>`,
      )
      .join("")}</tbody></table></div>`;
  }

  function versions(v) {
    if (!v) return empty("Versions indisponibles.");
    const apis = Object.entries(v.apis || {});
    return `${meta([
      ["AgentWatch", esc(v.agentwatch || store.version || F.DASH)],
      ["Analyse de la console", esc(v.console_worker ?? F.DASH)],
      ["Schéma de la base", esc(v.console_schema ?? F.DASH)],
      ["Python", esc(v.python || F.DASH)],
    ])}${
      apis.length
        ? `<details data-key="health-apis"><summary>Fonctions d’analyse : ${esc(
            `${apis.filter(([, ok]) => ok).length} / ${apis.length} présentes`,
          )}</summary><ul class="apis">${apis
            .map(([name, ok]) => `<li>${ok ? badge("ok", "présente") : badge("off", "absente")} <code>${esc(name)}</code></li>`)
            .join("")}</ul><p class="muted small">Une fonction absente rend sa section « indisponible » sans bloquer le reste.</p></details>`
        : ""
    }`;
  }

  return {
    title: "Santé",
    async render() {
      frame();
      await load(false);
      if (life.alive) timer = setInterval(() => refresh(), 15000);
    },
    onLive(kind) {
      if (kind === "health" || kind === "hello" || kind === "resync") refresh();
    },
    destroy() {
      life.dispose();
      clearInterval(timer);
      refresh.cancel();
    },
  };
}
