// Page Chat : consulter Codex ou Claude sur un projet ou une session, avec un contexte choisi, préparé et visible
// avant l'envoi, puis conservé avec chaque message.
import * as F from "./format.js";
import { $, $$, api, empty, esc, openDialog, patch, toast } from "./dom.js";
import { projectName, projectOptions, sessionHref, store } from "./context.js";
import { buildHash, lifetime } from "./shape.js";
import { renderChatText } from "./messages.js";

const SECTIONS = {
  session: "Cette session",
  summary: "Synthèse du projet",
  plan: "Plan (PLAN.md, lecture seule)",
  mcp: "MCP",
  calls: "Appels récents",
  findings: "Signalements",
  coverage: "Couverture des mesures",
  agents: "Agents",
  events: "Observations",
  outputs: "Sorties conservées",
};
const DEFAULT = ["summary", "plan", "mcp", "calls", "findings", "coverage"];
const STATUS = {
  queued: ["pending", "En file"],
  running: ["pending", "En cours"],
  complete: ["ok", "Terminé"],
  error: ["error", "Erreur"],
  cancelled: ["off", "Annulé"],
  timeout: ["error", "Délai dépassé"],
};
const BUSY = new Set(["queued", "running"]);
const POLL_MS = 1500;

/** Résumé d'un contexte préparé : taille, sections, omissions, empreinte. */
export function contextSummary(d) {
  const sections = Object.keys(d?.bundle?.sections || {}).length;
  const omissions = (d?.bundle?.omissions || []).map((o) => {
    const label = SECTIONS[o.section] || o.section;
    return o.items ? `${label} : ${F.plural(o.items, "élément écarté", "éléments écartés")}` : `${label} : section omise`;
  });
  return {
    size: `${F.int(d?.chars)} caractères · ≈ ${F.tokens(d?.estimated_tokens)} tokens (estimation)`,
    sections: F.plural(sections, "section"),
    omissions: omissions.length ? omissions.join(", ") : "aucune section omise",
    digest: String(d?.digest || "").slice(0, 12),
  };
}

export default function chatView({ main, query }) {
  let project = query.project || "";
  let session = query.session || "";
  let conversation = "";
  let conversations = [];
  let context = null;
  let job = "";
  let pollTimer = null;
  let contextTicket = 0;
  const life = lifetime();
  let sections = session ? ["session", ...DEFAULT] : [...DEFAULT];

  const pid = () => project;
  const base = () => `/api/projects/${encodeURIComponent(pid())}`;

  function frame() {
    const providers = store.providers || [];
    const installed = providers.filter((p) => p.installed);
    const target = session
      ? `Session <a href="${esc(sessionHref(session))}"><code>${esc(session)}</code></a> · ${esc(projectName(project) || project)}`
      : esc(projectName(project) || "Aucun projet choisi");
    main.innerHTML = `<header class="page-head"><div><h1>Chat</h1><p class="lead">Consultez Codex ou Claude avec un contexte choisi : il est préparé, affiché avant l’envoi et conservé avec la réponse.</p></div><div class="scope"><label class="field inline"><span>Projet</span><select id="ch-project">${[
      ["", "Choisir un projet"],
      ...projectOptions(),
    ]
      .map(([id, label]) => `<option value="${esc(id)}"${id === project ? " selected" : ""}>${esc(label)}</option>`)
      .join("")}</select></label></div></header>
${installed.length ? "" : `<div class="banner banner-warn" role="alert"><div class="banner-icon" aria-hidden="true">!</div><div><strong>Aucun CLI de chat trouvé.</strong> Installez <code>codex</code> ou <code>claude</code> et vérifiez qu’il est dans le PATH, puis rechargez la page.</div></div>`}
<div class="chat-layout"><section class="panel chat-main" aria-label="Conversation"><div class="chat-toolbar"><label class="field inline"><span>Modèle</span><select id="ch-provider">${providers
      .map((p) => `<option value="${esc(p.id)}"${p.installed ? "" : " disabled"}>${esc(p.name)}${p.installed ? "" : " (non installé)"}</option>`)
      .join("")}</select></label><label class="field inline"><span class="sr-only">Modèle précis (facultatif)</span><input id="ch-model" placeholder="Modèle du CLI (par défaut)" autocomplete="off"></label><label class="field inline"><span class="sr-only">Conversation</span><select id="ch-conversation"><option value="">Nouvelle conversation</option></select></label><button type="button" class="button ghost" id="ch-new">Nouvelle</button></div>
<div class="messages" id="ch-messages" data-keep="messages" aria-live="polite"></div>
<form class="composer" id="ch-form"><label class="sr-only" for="ch-message">Votre question</label><textarea id="ch-message" rows="3" placeholder="Que s’est-il passé ? Quels MCP ont servi ? Où le temps est-il parti ?" required></textarea><div class="composer-actions"><span class="muted small">Ctrl + Entrée pour envoyer · consultation seule : aucune commande n’est exécutée</span><span><button type="button" class="button ghost" id="ch-cancel" hidden>Annuler</button> <button type="submit" class="button accent" id="ch-send" disabled>Envoyer</button></span></div><p id="ch-error" class="warn-text" role="alert"></p></form></section>
<aside class="panel chat-context" aria-label="Contexte transmis"><header class="panel-head"><h2>Contexte transmis</h2></header><div class="panel-body"><p class="small">${target}</p><fieldset class="checks"><legend>Sections jointes</legend>${Object.entries(SECTIONS)
      .filter(([id]) => id !== "session" || session)
      .map(
        ([id, label]) =>
          `<label class="check"><input type="checkbox" name="ch-section" value="${id}"${sections.includes(id) ? " checked" : ""}> ${esc(label)}</label>`,
      )
      .join("")}</fieldset><div class="field-row"><label class="field"><span>Appels récents (max.)</span><input type="number" id="ch-limit" min="1" max="200" value="100"></label><label class="field"><span>Budget en caractères</span><input type="number" id="ch-budget" min="8000" max="240000" step="8000" value="80000"></label></div><button type="button" class="button" id="ch-prepare">Préparer le contexte</button><div id="ch-context" class="context-summary" aria-live="polite">Le contexte apparaîtra ici avant l’envoi.</div><details data-key="ch-preview"><summary>Aperçu exact du contexte joint</summary><pre class="context-preview" id="ch-preview" data-keep="preview"></pre></details></div></aside></div>`;
    bind();
  }

  function bind() {
    $("#ch-project", main).onchange = (event) => {
      location.hash = buildHash("chat", null, { project: event.target.value });
    };
    $("#ch-conversation", main).onchange = (event) => {
      conversation = event.target.value;
      job = "";
      loadMessages();
    };
    $("#ch-new", main).onclick = () => {
      conversation = "";
      job = "";
      $("#ch-conversation", main).value = "";
      drawMessages([]);
    };
    $("#ch-prepare", main).onclick = () => prepare();
    for (const input of $$("input[name=ch-section], #ch-limit, #ch-budget", main)) input.onchange = invalidate;
    $("#ch-form", main).onsubmit = send;
    $("#ch-cancel", main).onclick = cancel;
    $("#ch-message", main).onkeydown = (event) => {
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        $("#ch-form", main).requestSubmit();
      }
    };
    $("#ch-messages", main).onclick = (event) => {
      const button = event.target.closest("[data-message-context]");
      if (button) showMessageContext(button.dataset.messageContext);
    };
  }

  function invalidate() {
    contextTicket++;
    context = null;
    sections = $$("input[name=ch-section]:checked", main).map((e) => e.value);
    $("#ch-context", main).textContent = "Sélection modifiée : préparez le nouveau contexte.";
    $("#ch-preview", main).textContent = "";
    updateButtons();
  }

  function updateButtons() {
    const send = $("#ch-send", main),
      cancelButton = $("#ch-cancel", main);
    if (!send) return;
    send.disabled = !context || Boolean(job) || !pid();
    cancelButton.hidden = !job;
  }

  async function prepare() {
    if (!pid()) return;
    const ticket = ++contextTicket;
    context = null;
    updateButtons();
    const button = $("#ch-prepare", main);
    button.disabled = true;
    $("#ch-context", main).textContent = "Préparation…";
    const options = {
      sections: $$("input[name=ch-section]:checked", main).map((e) => e.value),
      call_limit: Number($("#ch-limit", main).value) || 100,
      budget_chars: Number($("#ch-budget", main).value) || 80000,
      page: "chat",
      ...(session ? { session } : { project: pid() }),
    };
    try {
      const d = await api("/api/context", options);
      if (ticket !== contextTicket || !life.alive) return;
      context = d;
      const s = contextSummary(d);
      $("#ch-context", main).innerHTML = `<b>${esc(s.size)}</b><br>${esc(s.sections)} · ${esc(s.omissions)}<br>Empreinte <code>${esc(s.digest)}</code>`;
      $("#ch-preview", main).textContent = JSON.stringify(d.bundle, null, 2);
    } catch (error) {
      if (ticket === contextTicket) $("#ch-context", main).textContent = error.message;
    } finally {
      if (life.alive) button.disabled = false;
      updateButtons();
    }
  }

  async function loadConversations() {
    if (!pid()) return;
    try {
      conversations = await api(`${base()}/conversations`);
    } catch {
      conversations = [];
    }
    const select = $("#ch-conversation", main);
    if (!select) return;
    select.innerHTML = `<option value="">Nouvelle conversation</option>${conversations
      .map((c) => `<option value="${esc(c.id)}">${esc(c.title)} · ${esc(F.dateTime(F.toMs(c.created_ns)))}</option>`)
      .join("")}`;
    select.value = conversation;
  }

  async function loadMessages() {
    life.clear(pollTimer);
    if (!conversation) return drawMessages([]);
    const cid = conversation;
    let messages;
    try {
      messages = await api(`${base()}/conversation/${encodeURIComponent(cid)}`);
    } catch (error) {
      $("#ch-error", main).textContent = error.message;
      return;
    }
    if (cid !== conversation || !life.alive) return;
    job = messages.find((m) => BUSY.has(m.status))?.id || "";
    drawMessages(messages);
    updateButtons();
    if (job) pollTimer = life.later(loadMessages, POLL_MS);
  }

  function drawMessages(messages) {
    const box = $("#ch-messages", main);
    if (!box) return;
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    const labels = Object.fromEntries((store.providers || []).map((p) => [p.id, p.name]));
    box.innerHTML = messages.length
      ? messages
          .map((m) => {
            const [kind, label] = STATUS[m.status] || ["info", m.status || ""];
            const who = m.role === "user" ? "Vous" : labels[m.provider] || m.provider || "Modèle";
            const body = m.role === "assistant" ? (m.content && m.content !== m.error ? renderChatText(m.content) : "") : `<p>${esc(m.content)}</p>`;
            return `<article class="message ${m.role === "user" ? "from-user" : "from-model"}"><div class="message-meta"><b>${esc(who)}</b><span>${esc(
              F.dateTime(F.toMs(m.created_ns)),
            )}</span>${m.role === "assistant" ? `<span class="badge badge-${kind}">${esc(label)}</span>` : ""}${
              m.digest && m.role === "user"
                ? `<button type="button" class="link small" data-message-context="${esc(m.id)}">Contexte ${esc(m.digest.slice(0, 8))}</button>`
                : ""
            }</div><div class="message-body">${body}</div>${
              BUSY.has(m.status) ? '<p class="muted small typing">Le modèle consulte le contexte…</p>' : ""
            }${m.error ? `<p class="warn-text">${esc(m.error)}</p>` : ""}</article>`;
          })
          .join("")
      : empty("Une conversation ancrée dans vos traces", "Choisissez le contexte à droite, préparez-le, puis posez votre question.");
    if (nearBottom || !messages.length) box.scrollTop = box.scrollHeight;
  }

  async function send(event) {
    event.preventDefault();
    const text = $("#ch-message", main).value.trim();
    if (!text || job) return;
    if (!context) return toast("Préparez le contexte avant l’envoi.", true);
    $("#ch-error", main).textContent = "";
    $("#ch-send", main).disabled = true;
    try {
      const result = await api("/api/chat", {
        provider: $("#ch-provider", main).value,
        model: $("#ch-model", main).value.trim(),
        message: text,
        context_id: context.id,
        conversation: conversation || null,
      });
      conversation = result.conversation;
      job = result.message;
      $("#ch-message", main).value = "";
      await loadConversations();
      await loadMessages();
    } catch (error) {
      $("#ch-error", main).textContent = error.message;
      updateButtons();
    }
  }

  async function cancel() {
    if (!job) return;
    try {
      await api(`${base()}/cancel`, { message: job });
      toast("Annulation demandée.");
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function showMessageContext(mid) {
    try {
      const d = await api(`${base()}/message-context/${encodeURIComponent(mid)}`);
      openDialog(
        "Contexte joint au message",
        `<p class="small">Empreinte <code>${esc(String(d.digest || "").slice(0, 12))}</code> · ${esc(F.dateTime(F.toMs(d.created_ns)))}</p><pre class="context-preview">${esc(
          JSON.stringify(d.bundle, null, 2),
        )}</pre>`,
      );
    } catch (error) {
      toast(error.message, true);
    }
  }

  return {
    title: "Chat",
    async render() {
      frame();
      if (!pid()) {
        $("#ch-messages", main).innerHTML = empty("Choisissez un projet.", "Le chat s’appuie sur les traces d’un projet ou d’une de ses sessions.");
        return;
      }
      drawMessages([]);
      await loadConversations();
      await prepare();
    },
    destroy() {
      life.dispose();
      contextTicket++;
    },
  };
}
