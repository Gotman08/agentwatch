// Page d'une session : chiffres clés, chronologie (Gantt par agent), arbre d'agents, où part le temps, tokens,
// signalements et tableau des appels filtrable. En direct, chaque partie est rafraîchie en place : zoom du Gantt,
// filtres, pages chargées du tableau et défilement sont conservés.
import * as F from "./format.js";
import { $, api, badge, card, collapsed, empty, esc, openDialog, panel, patch, select, structured, tok, toast } from "./dom.js";
import { store } from "./context.js";
import { GanttChart } from "./gantt-view.js";
import { boundsOf, buildLanes, sessionBounds } from "./gantt.js";
import { agentTree, callDetail, callRow, findingCard, timeBudget, tokenSection } from "./session-parts.js";
import {
  agentLabel,
  agentTokens,
  allTokens,
  buildHash,
  cleanLabel,
  clientLabel,
  debounce,
  laneSince,
  latest,
  lifetime,
  liveUpdate,
  queryString,
  sessionState,
  throttle,
} from "./shape.js";

const LANE_PAGE = 20000,
  LANE_MAX = 120000,
  CALL_PAGE = 100,
  OPEN_MAX = 200;

export default function session({ main, id: sid }) {
  let detail = null;
  let chart = null;
  let lanes = [];
  let laneMeta = null;
  let laneItems = new Map(); // * intervalles charges, par identifiant (relecture partielle en direct)
  const calls = { items: [], cursor: null, total: 0, facets: null, filters: { order: "asc" }, windowOnly: false, fresh: 0 };
  const callTicket = latest();
  const life = lifetime();
  // * Rechargement seulement quand une analyse est publiée : son rythme est déjà borné par l'analyse de fond
  //   (2 s, 10 s ou 30 s selon la taille de la session), d'où un délai court ici.
  const refresh = throttle(() => reloadAll(), 1000);

  const agentName = (aid) => {
    if (!aid || aid === "main") return "Agent principal";
    const row = (detail?.agents || []).find((a) => a.agent_id === aid);
    return cleanLabel(row?.label) || agentLabel(aid);
  };

  function frame() {
    main.innerHTML = `<nav class="crumbs" aria-label="Fil d’Ariane"><a href="#/sessions">Sessions</a><span aria-hidden="true">›</span><span id="s-crumb">Session</span></nav>
<div id="s-head"></div><div id="s-notes"></div><div id="s-cards" class="cards"></div>
${panel("Chronologie", `<div id="s-gantt" class="gantt"></div>`, { id: "s-gantt-panel", note: `<span id="s-gantt-note"></span> Heures locales (${esc(F.timeZone())}). Molette : zoom · glisser : défiler · double-clic : zoomer.` })}
<div class="grid-2"><div>${panel("Agents et sous-agents", `<div id="s-tree"></div>`)}</div><div>${panel("Où part le temps", `<div id="s-budget"></div>`)}</div></div>
${panel("Tokens", `<div id="s-tokens"></div>`, { note: "Unité des gains : entrée non mise en cache + sortie. L’entrée lue en cache est donnée à part." })}
${panel("Gains possibles", `<div id="s-findings"></div>`, { note: "Chaque gain est une estimation (fourchette basse – haute) ; la méthode est donnée avec la preuve." })}
${panel("Appels", `<div id="s-call-filters"></div><div id="s-calls"></div>`)}`;
    chart = new GanttChart($("#s-gantt", main), {
      onOpen: (item) => openCall(item.key),
      onWindow: () => {
        if (calls.windowOnly) windowChanged();
      },
    });
    main.addEventListener("click", onClick);
  }

  // ------------------------------------------------------------------ chargement
  async function loadDetail() {
    const fresh = await api(`/api/sessions/${encodeURIComponent(sid)}`);
    if (!life.alive) return;
    detail = fresh;
    const s = detail.session;
    document.title = `${s.label || "Session"} · AgentWatch`;
    $("#s-crumb", main).textContent = s.label || sid;
    patch($("#s-head", main), head(s));
    patch($("#s-notes", main), notes(detail));
    patch($("#s-cards", main), cards(s));
    patch($("#s-tree", main), agentTree(detail.agent_tree, agentTokens(detail.tokens)));
    patch($("#s-tokens", main), tokenSection(detail.tokens));
    patch($("#s-findings", main), findings(detail.findings));
  }

  /** Intervalles du Gantt. `partial` (session en direct, tout déjà chargé) : seuls ceux qui peuvent avoir changé
   * (ouverts, ou finissant après le dernier connu) sont relus et fusionnés ; un compte différent du serveur
   * (intervalle disparu ou arrivé en retard) provoque une relecture complète. */
  async function loadLanes(partial = false) {
    const since = partial && laneMeta && !laneMeta.truncated ? laneSince([...laneItems.values()]) : null;
    let fetched = [],
      cursor = null,
      meta = null;
    do {
      meta = await api(`/api/sessions/${encodeURIComponent(sid)}/lanes?${queryString({ limit: LANE_PAGE, cursor, since_ns: since })}`);
      if (!life.alive) return;
      fetched = fetched.concat(meta.items);
      cursor = meta.cursor;
    } while (cursor && fetched.length < LANE_MAX);
    if (since != null) {
      for (const item of fetched) laneItems.set(item.id, item);
      if (cursor || laneItems.size !== meta.intervals) return loadLanes(false);
    } else laneItems = new Map(fetched.map((item, n) => [item.id ?? n, item]));
    const items = [...laneItems.values()];
    laneMeta = { ...meta, truncated: Boolean(cursor), loaded: items.length };
    const { originNs, total } = boundsOf(items, sessionBounds(meta.bounds, detail?.session));
    lanes = buildLanes(meta.lanes, items, originNs, total);
    chart.setData({ lanes, originNs, total, live: Boolean(detail?.session?.live) });
    patch($("#s-budget", main), timeBudget(detail?.timing, lanes, { live: Boolean(detail?.session?.live) }));
    const source = meta.source || {};
    $("#s-gantt-note", main).textContent = [
      laneMeta.truncated ? `${F.int(items.length)} premiers intervalles sur ${F.int(meta.intervals)}.` : `${F.plural(items.length, "intervalle")}.`,
      source.status && source.status !== "ok" ? "Intervalles reconstruits par la console (lane_intervals indisponible)." : "",
    ]
      .filter(Boolean)
      .join(" ");
  }

  function callQuery(extra = {}) {
    const f = calls.filters;
    const window = calls.windowOnly ? chart?.windowNs() : null;
    return queryString({
      fields: "lite",
      agent: f.agent,
      tool: f.tool,
      mcp: f.mcp,
      status: f.status,
      model: f.model,
      text: f.text,
      order: f.order === "desc" ? "desc" : "",
      since_ns: window?.since,
      until_ns: window?.until,
      ...extra,
    });
  }

  async function loadCalls() {
    const ticket = callTicket.next();
    const page = await api(`/api/sessions/${encodeURIComponent(sid)}/calls?${callQuery({ limit: CALL_PAGE, facets: calls.facets ? "" : 1 })}`);
    if (!callTicket.valid(ticket) || !life.alive) return;
    if (page.facets) {
      calls.facets = page.facets;
      drawCallFilters();
    }
    Object.assign(calls, { items: page.items, cursor: page.cursor, total: page.total, fresh: 0 });
    drawCalls();
  }

  async function moreCalls(button) {
    button.disabled = true;
    try {
      const page = await api(`/api/sessions/${encodeURIComponent(sid)}/calls?${callQuery({ limit: CALL_PAGE, cursor: calls.cursor })}`);
      if (!life.alive) return;
      appendCalls(page.items);
      calls.cursor = page.cursor;
      calls.total = page.total;
      callsFooter();
    } catch (error) {
      toast(error.message, true);
      button.disabled = false;
    }
  }

  function appendCalls(items) {
    const known = new Set(calls.items.map((c) => c.id));
    const fresh = items.filter((c) => !known.has(c.id));
    calls.items = calls.items.concat(fresh);
    $("#s-call-rows", main)?.insertAdjacentHTML("beforeend", fresh.map((c) => callRow(c, agentName)).join(""));
  }

  /** Appels relus par identifiant : lignes remplacées en place, ou retirées si elles ne répondent plus aux filtres. */
  function replaceCalls(ids, fresh) {
    const byId = new Map(fresh.map((c) => [c.id, c]));
    const asked = new Set(ids);
    const rows = $("#s-call-rows", main);
    calls.items = calls.items.flatMap((c) => {
      if (!asked.has(c.id)) return [c];
      const next = byId.get(c.id);
      const tr = rows?.querySelector(`tr[data-call="${CSS.escape(c.id)}"]`);
      if (tr) {
        if (next) tr.outerHTML = callRow(next, agentName);
        else tr.remove();
      }
      return next ? [next] : [];
    });
  }

  /** En direct, sans toucher aux pages chargées ni au défilement : les appels encore ouverts sont relus par
   * identifiant (session en direct seulement : ceux d'une session finie resteront ouverts), puis le tableau
   * chronologique complet reçoit la suite après sa dernière ligne. Autre ordre ou pages restantes : un bandeau
   * annonce les nouveaux appels. */
  async function refreshCalls() {
    const base = `/api/sessions/${encodeURIComponent(sid)}/calls?`;
    const open = detail?.session?.live ? calls.items.filter((c) => c.end_ns == null).map((c) => c.id).slice(0, OPEN_MAX) : [];
    if (open.length) {
      const page = await api(base + callQuery({ ids: open.join(","), limit: open.length }));
      if (!life.alive) return;
      replaceCalls(open, page.items);
    }
    if (calls.filters.order !== "desc" && !calls.cursor) {
      const last = calls.items[calls.items.length - 1];
      const page = await api(base + callQuery({ limit: 500, cursor: last ? `${last.at_ms}:${last.id}` : "" }));
      if (!life.alive) return;
      const rows = $("#s-call-rows", main);
      appendCalls(page.items);
      calls.cursor = page.cursor;
      calls.total = page.total;
      if (!rows) drawCalls();
      else callsFooter();
      return;
    }
    const probe = await api(base + callQuery({ limit: 1 }));
    if (!life.alive) return;
    calls.fresh = Math.max(0, probe.total - calls.total);
    callsFooter();
  }

  async function reloadAll() {
    try {
      await loadDetail();
      // * Session en direct : relecture partielle des intervalles ; après une reanalyse, relecture complète.
      if (life.alive) await loadLanes(Boolean(detail?.session?.live));
      if (life.alive) await refreshCalls();
    } catch (error) {
      if (life.alive) toast(error.message, true);
    }
  }

  /** En-tête et notes redessinés depuis l'état local (session marquée en attente, sans rechargement). */
  function drawState() {
    patch($("#s-head", main), head(detail.session));
    patch($("#s-notes", main), notes(detail));
  }

  // ------------------------------------------------------------------ rendu
  function head(s) {
    const live = s.last_ns && Date.now() - F.toMs(s.last_ns) <= store.liveWindowS * 1000;
    const st = sessionState({ ...s, live });
    const models = (s.models || []).join(", ");
    const chat = buildHash("chat", null, { session: sid, project: s.project });
    const report = `/api/projects/${encodeURIComponent(s.project)}/report/${encodeURIComponent(sid)}`;
    return `<header class="page-head"><div><h1>${esc(s.label || sid)}</h1><p class="lead">${esc(clientLabel(s.client))} · <span title="${esc(
      s.project_path || "",
    )}">${esc(s.project_name || "Sans projet")}</span>${models ? ` · ${esc(models)}` : ""} · <span title="${esc(F.fullDate(s.start_ms))}">${esc(
      F.dateTime(s.start_ms),
    )}</span> → <span title="${esc(F.fullDate(s.end_ms))}">${esc(F.spanEnd(s.start_ms, s.end_ms))}</span></p><div class="tags">${badge(
      { live: "live", pending: "pending", error: "error", done: "ok" }[st.kind],
      st.label,
    )}${s.error ? `<span class="warn-text small">${esc(s.error)}</span>` : ""}</div></div><div class="actions"><a class="button" href="${esc(
      chat,
    )}">Discuter de cette session</a><button type="button" class="button" data-reanalyse>Recalculer</button><a class="button ghost" href="${esc(
      report,
    )}?format=json" download>JSON</a><a class="button ghost" href="${esc(report)}?format=md" download>Markdown</a></div></header>`;
  }

  function notes(d) {
    const out = [];
    const scope = d.scope || {};
    if (scope.truncated)
      out.push(
        `Analyse limitée aux ${F.int(scope.events_analysed)} derniers événements sur ${F.int(scope.events_retained)} (début de session et relevés de tokens tous gardés) : chronologie, appels et signalements ne couvrent que les appels les plus récents. Les traces restent conservées.`,
      );
    const missing = Object.entries(d.sections || {})
      .filter(([, v]) => v && v.status && v.status !== "ok")
      .map(([k, v]) => `${k} (${v.status})`);
    if (missing.length) out.push(`Sections indisponibles dans cette version : ${missing.join(", ")}.`);
    if (d.session.pending) out.push("De nouvelles observations sont en cours d’analyse ; la page se mettra à jour seule.");
    return out.length ? `<div class="note">${out.map(esc).join("<br>")}</div>` : "";
  }

  function cards(s) {
    const span = s.start_ms && s.end_ms ? s.end_ms - s.start_ms : null;
    return [
      card("Tokens non cachés + sortie", tok(s.tokens), `Total avec lectures en cache : ${tok(allTokens(s))}`),
      card("Coût estimé", esc(F.usd(s.cost_usd)), s.tokens_source ? "Tarifs publics, estimation" : "Tokens non mesurés"),
      card("Gain possible estimé", `<span class="num">${esc(F.range(s.savings_low, s.savings_high))}</span>`, "Hors faux positifs", { tone: "accent" }),
      card("Durée", esc(F.duration(span)), esc(F.spanLabel(s.start_ms, s.end_ms))),
      card("Appels d’outils", esc(F.int(s.calls)), `${F.plural(s.errors || 0, "erreur")}`, { tone: s.calls && s.errors / s.calls > 0.05 ? "warn" : "" }),
      card("Agents", esc(F.int(s.agents)), `${F.plural(s.requests || 0, "requête")} au modèle`),
    ].join("");
  }

  function findings(list) {
    if (!list?.length)
      return empty(
        "Aucun signalement pour cette session.",
        "Cela décrit les observations disponibles et les règles actives ; cela ne prouve pas l’absence de gaspillage.",
      );
    return collapsed(list.map(findingCard), { limit: 10, key: "findings-more", noun: "signalement", list: null });
  }

  function drawCallFilters() {
    const f = calls.filters,
      facets = calls.facets || {};
    const opts = (rows, label = (v) => v) => (rows || []).map(([v, n]) => [v, `${label(v)} (${F.int(n)})`]);
    const statuses = [["failure", "Tous les échecs"], ...opts(facets.statuses)];
    $("#s-call-filters", main).innerHTML = `<form class="filters" id="call-filters">
<label class="field grow" for="c-text"><span>Rechercher</span><input id="c-text" type="search" value="${esc(f.text || "")}" placeholder="Outil, cible, commande…" autocomplete="off"></label>
${select("c-agent", "Agent", opts(facets.agents, agentName), f.agent, { all: "Tous" })}
${select("c-tool", "Outil", opts(facets.tools), f.tool, { all: "Tous" })}
${select("c-mcp", "Serveur MCP", opts(facets.mcp), f.mcp, { all: "Tous" })}
${select("c-status", "Statut", statuses, f.status, { all: "Tous" })}
${select("c-model", "Modèle", opts(facets.models), f.model, { all: "Tous" })}
${select("c-order", "Ordre", [["asc", "Chronologique"], ["desc", "Plus récents d’abord"]], f.order)}
<label class="check"><input type="checkbox" id="c-window"${calls.windowOnly ? " checked" : ""}> Fenêtre visible de la chronologie</label>
</form>`;
    const form = $("#call-filters", main);
    form.onsubmit = (event) => event.preventDefault();
    const apply = () => {
      calls.filters = {
        text: $("#c-text", main).value.trim(),
        agent: $("#c-agent", main).value,
        tool: $("#c-tool", main).value,
        mcp: $("#c-mcp", main).value,
        status: $("#c-status", main).value,
        model: $("#c-model", main).value,
        order: $("#c-order", main).value,
      };
      calls.windowOnly = $("#c-window", main).checked;
      loadCalls().catch((error) => toast(error.message, true));
    };
    $("#c-text", main).oninput = debounce(apply, 300);
    for (const id of ["#c-agent", "#c-tool", "#c-mcp", "#c-status", "#c-model", "#c-order", "#c-window"]) $(id, main).onchange = apply;
  }

  const windowChanged = debounce(() => loadCalls().catch((error) => toast(error.message, true)), 400);

  function drawCalls() {
    const box = $("#s-calls", main);
    if (!calls.items.length) {
      const filtered = calls.windowOnly || Object.entries(calls.filters).some(([k, v]) => v && k !== "order");
      box.innerHTML = filtered
        ? empty("Aucun appel ne correspond à ces filtres.", calls.windowOnly ? "La fenêtre visible de la chronologie limite aussi la liste." : "")
        : empty("Aucun appel d’outil dans cette session.");
      return;
    }
    box.innerHTML = `<div class="table-wrap" data-keep="calls"><table class="table calls-table"><caption class="sr-only">Appels de la session</caption><thead><tr><th scope="col">Début</th><th scope="col">Agent</th><th scope="col">Outil et cible</th><th scope="col">Statut</th><th scope="col" class="r">Durée</th><th scope="col" class="r">Sortie</th><th scope="col" class="r">Tokens</th></tr></thead><tbody id="s-call-rows">${calls.items
      .map((c) => callRow(c, agentName))
      .join("")}</tbody></table></div><div class="table-footer" id="s-calls-footer"></div>`;
    callsFooter();
  }

  function callsFooter() {
    const box = $("#s-calls-footer", main);
    if (!box) return;
    box.innerHTML = `<span class="muted">${F.int(calls.items.length)} sur ${F.plural(calls.total, "appel")}</span>${
      calls.fresh ? `<button type="button" class="button small accent" id="s-calls-fresh">${F.plural(calls.fresh, "nouvel appel", "nouveaux appels")} · afficher</button>` : ""
    }${calls.cursor ? `<button type="button" class="button" id="s-calls-more">Charger la suite</button>` : ""}`;
    const more = $("#s-calls-more", main);
    if (more) more.onclick = () => moreCalls(more);
    const fresh = $("#s-calls-fresh", main);
    if (fresh) fresh.onclick = () => loadCalls().catch((error) => toast(error.message, true));
  }

  // ------------------------------------------------------------------ actions
  async function openCall(ref) {
    try {
      const d = await api(`/api/sessions/${encodeURIComponent(sid)}/calls/${encodeURIComponent(ref)}`);
      if (!life.alive) return;
      const body = openDialog("Détail de l’appel", callDetail(d));
      const button = $("#capture-output", body);
      if (button) button.onclick = () => capture(button);
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function capture(button) {
    button.disabled = true;
    try {
      const o = await api(`/api/projects/${encodeURIComponent(button.dataset.project)}/source`, { call: button.dataset.call, limit_chars: 20000 });
      $("#native-output").textContent = o.text;
      $("#native-note").textContent = `${o.complete ? "Sortie entière conservée" : "Extrait conservé"} · ${o.source?.file || ""}`;
    } catch (error) {
      $("#native-note").textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  /** Réanalyse demandée (Recalculer, avis) : la page passe aussitôt « en cours d'analyse » ; la publication de la
   * même révision est annoncée par le flux (date d'analyse) et recharge la page. */
  function markPending() {
    if (!detail || !life.alive) return;
    detail.session.pending = true;
    drawState();
  }

  async function reanalyse() {
    try {
      await api(`/api/sessions/${encodeURIComponent(sid)}/analyse`, {});
      markPending();
      toast("Nouvelle analyse demandée : la page se mettra à jour seule.");
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function feedback(button) {
    try {
      await api(`/api/projects/${encodeURIComponent(detail.session.project)}/feedback`, { id: button.dataset.id, mark: button.dataset.feedback });
      markPending();
      toast(button.dataset.feedback === "clear" ? "Avis effacé." : "Avis enregistré ; la session va être réanalysée.");
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function findingDetail(fid) {
    try {
      const d = await api(`/api/sessions/${encodeURIComponent(sid)}/findings/${encodeURIComponent(fid)}`);
      if (!life.alive) return;
      openDialog(d.title || "Signalement", structured(d));
    } catch (error) {
      toast(error.message, true);
    }
  }

  function onClick(event) {
    const target = event.target.closest("[data-call-id],[data-call-key],[data-feedback],[data-finding-detail],[data-reanalyse]");
    if (!target) return;
    if (target.hasAttribute("data-reanalyse")) reanalyse();
    else if (target.dataset.callId) openCall(target.dataset.callId);
    else if (target.dataset.callKey) openCall(target.dataset.callKey);
    else if (target.dataset.feedback) feedback(target);
    else if (target.dataset.findingDetail) findingDetail(target.dataset.findingDetail);
  }

  return {
    title: "Session",
    async render() {
      frame();
      try {
        await loadDetail();
      } catch (error) {
        if (life.alive) main.innerHTML = empty("Session introuvable.", `${esc(error.message)} <a href="#/sessions">Retour aux sessions</a>`);
        return;
      }
      if (!life.alive) return;
      await Promise.all([loadLanes(), loadCalls()]).catch((error) => life.alive && toast(error.message, true));
    },
    onLive(kind, data) {
      if (!life.alive) return;
      const action = liveUpdate(kind, data, sid, detail?.session);
      if (action === "reload") return refresh();
      if (action === "pending") {
        // * Observations lues ou reanalyse demandée, analyse pas encore publiée : l'état suffit, sans recharger.
        Object.assign(detail.session, { revision: data.revision, pending: true, last_ns: data.last_ns ?? detail.session.last_ns });
        drawState();
      }
    },
    destroy() {
      life.dispose();
      refresh.cancel();
      windowChanged.cancel();
      chart?.destroy();
      main.removeEventListener("click", onClick);
    },
  };
}
