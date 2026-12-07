// Liste des sessions : recherche, filtres (projet, client, période, en direct), pagination par curseur.
// En direct : les lignes annoncées par le flux sont mises à jour en place, les nouvelles ajoutées en tête ; les pages
// déjà chargées et le défilement sont conservés.
import * as F from "./format.js";
import { $, $$, api, badge, empty, esc, select, tok, toast } from "./dom.js";
import { projectOptions, sessionHref, store } from "./context.js";
import { CLIENTS, PERIODS, buildHash, clientLabel, debounce, latest, lifetime, mergeSessions, queryString, sessionState, throttle } from "./shape.js";

const FILTERS = ["q", "project", "client", "period", "live"];

export default function sessions({ main, query }) {
  let filters = pick(query);
  let items = [],
    cursor = null,
    total = 0;
  const ticket = latest();
  const life = lifetime();
  const pending = new Set();
  let timer = null;

  function pick(q) {
    const out = {};
    for (const key of FILTERS) if (q[key]) out[key] = q[key];
    return out;
  }

  const apiQuery = (extra = {}) =>
    queryString({
      text: filters.q,
      project: filters.project,
      client: filters.client,
      period: filters.period,
      live: filters.live ? 1 : "",
      ...extra,
    });

  function frame() {
    main.innerHTML = `<header class="page-head"><div><h1>Sessions</h1><p class="lead">Chaque session observée, la plus récente d’abord. Ouvrez-en une pour voir ses agents, sa chronologie et ses gains possibles.</p></div></header>
<form class="filters" id="session-filters" role="search">
<label class="field grow" for="f-q"><span>Rechercher</span><input id="f-q" type="search" placeholder="Projet, identifiant, modèle…" value="${esc(filters.q || "")}" autocomplete="off"></label>
${select("f-project", "Projet", projectOptions(), filters.project, { all: "Tous les projets" })}
${select("f-client", "Client", Object.entries(CLIENTS).filter(([k]) => k !== "claude"), filters.client, { all: "Tous les clients" })}
${select("f-period", "Période", PERIODS, filters.period || "all")}
<label class="check"><input type="checkbox" id="f-live"${filters.live ? " checked" : ""}> En direct seulement</label>
</form>
<div id="sessions-body"></div>`;
    const apply = () => {
      const next = {
        q: $("#f-q", main).value.trim(),
        project: $("#f-project", main).value,
        client: $("#f-client", main).value,
        period: $("#f-period", main).value === "all" ? "" : $("#f-period", main).value,
        live: $("#f-live", main).checked ? "1" : "",
      };
      history.replaceState(null, "", buildHash("sessions", null, next));
      filters = pick(next);
      reload();
    };
    $("#session-filters", main).onsubmit = (event) => event.preventDefault();
    const typed = debounce(apply, 300);
    $("#f-q", main).oninput = typed;
    for (const id of ["#f-project", "#f-client", "#f-period", "#f-live"]) $(id, main).onchange = apply;
  }

  async function reload() {
    const id = ticket.next();
    try {
      const page = await api(`/api/sessions?${apiQuery({ limit: 50 })}`);
      if (!ticket.valid(id) || !life.alive) return;
      items = page.items;
      cursor = page.cursor;
      total = page.total;
      draw();
    } catch (error) {
      if (ticket.valid(id) && life.alive) $("#sessions-body", main).innerHTML = empty("La liste ne peut pas être chargée.", esc(error.message));
    }
  }

  async function more(button) {
    button.disabled = true;
    try {
      const page = await api(`/api/sessions?${apiQuery({ limit: 50, cursor })}`);
      if (!life.alive) return;
      const known = new Set(items.map((s) => s.id));
      const fresh = page.items.filter((s) => !known.has(s.id));
      items = items.concat(fresh);
      cursor = page.cursor;
      $("#sessions-rows", main).insertAdjacentHTML("beforeend", fresh.map(row).join(""));
      footer();
    } catch (error) {
      toast(error.message, true);
      button.disabled = false;
    }
  }

  function isLive(s) {
    return Boolean(s.last_ns) && Date.now() - F.toMs(s.last_ns) <= store.liveWindowS * 1000;
  }

  function stateBadge(s) {
    const st = sessionState({ ...s, live: isLive(s) });
    return badge({ live: "live", pending: "pending", error: "error", done: "ok" }[st.kind] || "info", st.label);
  }

  function row(s) {
    const span = s.start_ms && s.end_ms ? s.end_ms - s.start_ms : null;
    const savings = s.savings_high ? F.range(s.savings_low, s.savings_high) : "—";
    return `<tr data-id="${esc(s.id)}"><td><a href="${esc(sessionHref(s.id))}" data-focus="s-${esc(s.id)}">${esc(s.label || s.id)}</a><div class="sub-line" title="${esc(
      s.project_path || "",
    )}">${esc(s.project_name || "Sans projet")}${(s.models || []).length ? " · " + esc(s.models.slice(0, 2).join(", ")) : ""}</div></td><td>${esc(
      clientLabel(s.client),
    )}</td><td title="${esc(F.fullDate(s.start_ms))}">${esc(F.dateTime(s.start_ms))}</td><td class="r num">${esc(F.duration(span))}</td><td class="r num">${esc(
      F.int(s.calls),
    )}</td><td class="r num${s.errors ? " warn-text" : ""}">${esc(F.int(s.errors))}</td><td class="r">${tok(s.tokens)}</td><td class="r num" title="Gain estimé, tokens non cachés + sortie">${esc(
      savings,
    )}</td><td data-state>${stateBadge(s)}</td></tr>`;
  }

  function footer() {
    const box = $("#sessions-footer", main);
    if (!box) return;
    box.innerHTML = `<span class="muted">${F.int(items.length)} sur ${F.plural(total, "session")}</span>${
      cursor ? `<button type="button" class="button" id="sessions-more">Charger la suite</button>` : ""
    }`;
    const button = $("#sessions-more", main);
    if (button) button.onclick = () => more(button);
  }

  function draw() {
    const body = $("#sessions-body", main);
    if (!items.length) {
      const filtered = Object.keys(filters).length > 0;
      body.innerHTML = filtered
        ? empty("Aucune session ne correspond à ces filtres.", "", `<a class="button" href="#/sessions">Effacer les filtres</a>`)
        : empty(
            "Aucune session collectée pour l’instant.",
            "Lancez <code>agentwatch start</code> puis travaillez avec Claude Code ou Codex : chaque session apparaît ici en quelques secondes.",
            `<a class="button" href="#/sante">Voir l’état de la collecte</a>`,
          );
      return;
    }
    body.innerHTML = `<div class="table-wrap" data-keep="sessions"><table class="table sessions-table"><caption class="sr-only">Sessions observées</caption><thead><tr><th scope="col">Session</th><th scope="col">Client</th><th scope="col">Début</th><th scope="col" class="r">Durée</th><th scope="col" class="r">Appels</th><th scope="col" class="r">Erreurs</th><th scope="col" class="r" title="Tokens non cachés + sortie">Tokens</th><th scope="col" class="r">Gain possible</th><th scope="col">État</th></tr></thead><tbody id="sessions-rows">${items
      .map(row)
      .join("")}</tbody></table></div><div class="table-footer" id="sessions-footer"></div>`;
    footer();
  }

  /** Lignes annoncées par le flux : relues avec les filtres actifs, mises à jour en place ou ajoutées en tête. */
  async function applyLive(ids) {
    const fresh = ids
      ? (await api(`/api/sessions?${apiQuery({ ids: ids.join(","), limit: 200 })}`)).items
      : (await api(`/api/sessions?${apiQuery({ limit: Math.min(200, Math.max(50, items.length)) })}`)).items;
    if (!life.alive) return;
    if (!items.length) {
      if (fresh.length) reload();
      return;
    }
    const { updated, added } = mergeSessions(items, fresh);
    const rows = $("#sessions-rows", main);
    for (const s of updated) {
      items[items.findIndex((x) => x.id === s.id)] = s;
      const tr = rows?.querySelector(`tr[data-id="${CSS.escape(s.id)}"]`);
      if (tr) tr.outerHTML = row(s);
    }
    if (added.length && rows) {
      items = added.concat(items);
      total += added.length;
      rows.insertAdjacentHTML("afterbegin", added.map(row).join(""));
      for (const s of added) rows.querySelector(`tr[data-id="${CSS.escape(s.id)}"]`)?.classList.add("flash");
      footer();
    }
  }

  const flush = throttle(async () => {
    const ids = pending.has("*") ? null : [...pending];
    pending.clear();
    try {
      await applyLive(ids);
    } catch {
      /* nouvel essai au prochain événement */
    }
  }, 1000);

  /** Badges « en direct » : une session sans événement depuis la fenêtre du direct redevient « analysée ». */
  function refreshStates() {
    for (const tr of $$("#sessions-rows tr[data-id]", main)) {
      const s = items.find((x) => x.id === tr.dataset.id);
      const cell = tr.querySelector("[data-state]");
      if (s && cell) cell.innerHTML = stateBadge(s);
    }
  }

  return {
    title: "Sessions",
    async render() {
      frame();
      await reload();
      if (life.alive) timer = setInterval(refreshStates, 30000);
    },
    onQuery(next) {
      const picked = pick(next);
      if (JSON.stringify(picked) === JSON.stringify(filters)) return;
      filters = picked;
      frame();
      reload();
    },
    onLive(kind, data) {
      if (kind === "session" && data?.id) pending.add(data.id);
      else if (kind === "sessions" || kind === "resync") pending.add("*");
      else return;
      flush();
    },
    destroy() {
      life.dispose();
      ticket.next();
      flush.cancel();
      clearInterval(timer);
    },
  };
}
