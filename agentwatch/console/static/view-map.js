// Page Carte : carte du travail d'un projet (agenttrail embarqué), servie par la console. Ses fichiers d'état
// restent sous le dossier de l'application : rien n'est écrit dans le dossier du projet.
import { $, api, empty, esc, patch } from "./dom.js";
import { projectOptions, store } from "./context.js";
import { buildHash, latest, NO_PROJECT } from "./shape.js";

const SAVED = "agentwatch.map.project";

export default function mapView({ main, query }) {
  let project = query.project || remembered() || "";
  const ticket = latest();

  function remembered() {
    try {
      const id = localStorage.getItem(SAVED) || "";
      return store.projects.some((p) => p.id === id) ? id : "";
    } catch {
      return "";
    }
  }

  function frame() {
    const options = projectOptions().filter(([id]) => id !== NO_PROJECT);
    main.innerHTML = `<header class="page-head"><div><h1>Carte</h1><p class="lead">Le plan, les composants et les fichiers touchés par les agents d’un projet. Le travail déclaré et l’activité observée restent distincts.</p></div><div class="scope"><label class="field inline"><span>Projet</span><select id="mp-project">${[
      ["", "Choisir un projet"],
      ...options,
    ]
      .map(([id, label]) => `<option value="${esc(id)}"${id === project ? " selected" : ""}>${esc(label)}</option>`)
      .join("")}</select></label></div></header><div id="mp-body"></div>`;
    $("#mp-project", main).onchange = (event) => {
      try {
        localStorage.setItem(SAVED, event.target.value);
      } catch {
        /* stockage local indisponible */
      }
      location.hash = buildHash("carte", null, { project: event.target.value });
    };
  }

  async function load() {
    const body = $("#mp-body", main);
    if (!project) {
      patch(body, empty("Choisissez un projet.", "La carte se construit à partir du dossier du projet et de ses sessions."));
      return;
    }
    const id = ticket.next();
    try {
      const d = await api(`/api/map?project=${encodeURIComponent(project)}`);
      if (!ticket.valid(id)) return;
      if (!d.available) {
        patch(
          body,
          empty(
            "Carte indisponible pour ce projet.",
            `${esc(d.reason || "")}${d.note ? `<br><span class="muted small">${esc(d.note)}</span>` : ""}`,
          ),
        );
        return;
      }
      body.innerHTML = `<div class="map-bar"><span class="muted small">Dossier : <code class="path">${esc(d.root || "")}</code> · état de la carte : <code class="path">${esc(
        d.state_dir || "",
      )}</code></span><a class="button ghost" href="${esc(d.url)}" target="_blank" rel="noopener">Ouvrir dans un onglet</a></div><iframe class="map-frame" src="${esc(
        d.url,
      )}" title="Carte du travail du projet"></iframe>${d.note ? `<p class="note">${esc(d.note)}</p>` : ""}`;
    } catch (error) {
      if (ticket.valid(id)) patch(body, empty("La carte ne peut pas être chargée.", esc(error.message)));
    }
  }

  return {
    title: "Carte",
    async render() {
      frame();
      await load();
    },
    destroy() {
      ticket.next(); // * reponse en vol ignoree apres la sortie de la page
    },
  };
}
