// Gantt d'une session sur <canvas> : un couloir par agent, appels colorés par catégorie (échecs marqués), requêtes au
// modèle en bandeau, zoom de toute la session jusqu'à 100 ms (molette, boutons, clavier), défilement à la souris ou
// au clavier, infobulle aux heures exactes. Les calculs sont dans gantt.js.
import * as F from "./format.js";
import { esc } from "./dom.js";
import * as G from "./gantt.js";

const GUTTER = 200,
  AXIS = 30,
  REQ_H = 7,
  TRACK_H = 15,
  GAP = 10,
  MAX_HEIGHT = 560;

export class GanttChart {
  constructor(host, { onOpen = () => {}, onWindow = () => {}, live = false } = {}) {
    this.host = host;
    this.onOpen = onOpen;
    this.onWindow = onWindow;
    this.lanes = [];
    this.originNs = 0;
    this.total = 0;
    this.view = null;
    this.follow = live;
    this.live = live;
    this.hover = null;
    this.layout = [];
    host.innerHTML = `<div class="gantt-tools" role="toolbar" aria-label="Zoom de la chronologie">
<button type="button" class="button small" data-zoom="out" title="Dézoomer (touche -)" aria-label="Dézoomer">−</button>
<button type="button" class="button small" data-zoom="in" title="Zoomer (touche +)" aria-label="Zoomer">+</button>
<button type="button" class="button small" data-zoom="all" title="Toute la session (touche 0)">Toute la session</button>
<label class="check small"><input type="checkbox" data-follow${live ? " checked" : ""}> Suivre le direct</label>
<span class="gantt-window muted small" aria-live="polite"></span></div>
<div class="gantt-scroll" data-keep="gantt"><canvas tabindex="0" role="img"></canvas></div>
<div class="gantt-tip" role="tooltip" hidden></div>
<div class="gantt-legend small">${Object.entries(G.CATEGORIES)
      .filter(([key]) => key !== "unknown")
      .map(([, c]) => `<span><i style="background:${c.color}"></i>${esc(c.label)}</span>`)
      .join("")}<span><i style="background:${G.REQUEST_COLOR}"></i>Requête au modèle</span><span><i class="fail"></i>Échec (bord et coin marqués)</span></div>`;
    this.canvas = host.querySelector("canvas");
    this.scroll = host.querySelector(".gantt-scroll");
    this.tip = host.querySelector(".gantt-tip");
    this.readout = host.querySelector(".gantt-window");
    this.followBox = host.querySelector("[data-follow]");
    this.bind();
    this.resizer = new ResizeObserver(() => this.draw());
    this.resizer.observe(this.scroll);
    this.scheme = window.matchMedia("(prefers-color-scheme: dark)");
    this.onScheme = () => this.draw();
    this.scheme.addEventListener("change", this.onScheme);
  }

  destroy() {
    this.resizer.disconnect();
    this.scheme.removeEventListener("change", this.onScheme);
  }

  /** Nouvelles données : la fenêtre affichée est gardée (décalée si l'origine change) ; en suivi du direct, elle
   * colle à la fin de la session. */
  setData({ lanes, originNs, total, live }) {
    if (live !== undefined) {
      // * Session en direct à l'ouverture : la fenêtre suit la fin tant que l'utilisateur ne la déplace pas.
      if (!this.view && live && !this.follow) this.follow = this.followBox.checked = true;
      this.live = live;
    }
    const shift = this.view ? (originNs - this.originNs) / 1e6 : 0;
    this.lanes = lanes;
    this.originNs = originNs;
    this.total = total;
    if (!this.view || this.wasFull) this.view = G.fullView(total);
    else {
      const moved = { start: this.view.start - shift, end: this.view.end - shift };
      this.view = this.follow ? G.followEnd(moved, total) : G.clampView(moved, total);
    }
    this.wasFull = G.isFullView(this.view, total);
    this.canvas.setAttribute(
      "aria-label",
      `Chronologie de ${F.plural(lanes.length, "agent")} sur ${F.duration(total)} ; ${F.plural(
        lanes.reduce((n, l) => n + l.calls.length, 0),
        "appel",
      )}. Flèches : défiler ; + et - : zoomer ; 0 : toute la session.`,
    );
    this.draw();
  }

  setView(view, notify = true) {
    this.view = G.clampView(view, this.total);
    this.wasFull = G.isFullView(this.view, this.total);
    this.draw();
    if (notify) this.onWindow(this.windowNs());
  }

  /** Fenêtre visible en ns absolues (null si toute la session est visible). */
  windowNs() {
    if (!this.view || this.wasFull) return null;
    return {
      since: Math.floor(this.originNs + this.view.start * 1e6),
      until: Math.ceil(this.originNs + this.view.end * 1e6),
    };
  }

  plotWidth() {
    return Math.max(100, this.scroll.clientWidth - GUTTER - 12);
  }

  bind() {
    const c = this.canvas;
    this.host.querySelector('[data-zoom="in"]').onclick = () => this.zoomCenter(0.5);
    this.host.querySelector('[data-zoom="out"]').onclick = () => this.zoomCenter(2);
    this.host.querySelector('[data-zoom="all"]').onclick = () => this.setView(G.fullView(this.total));
    this.followBox.onchange = () => {
      this.follow = this.followBox.checked;
      if (this.follow) this.setView(G.followEnd(this.view, this.total));
    };
    c.addEventListener(
      "wheel",
      (event) => {
        if (!this.view) return;
        // * Déjà en vue entière : la molette vers le bas fait défiler la page au lieu d'être avalée.
        if (G.isFullView(this.view, this.total) &&!event.shiftKey && event.deltaY > 0 && Math.abs(event.deltaY) >= Math.abs(event.deltaX)) return;
        event.preventDefault();
        const x = event.offsetX - GUTTER;
        if (event.shiftKey || Math.abs(event.deltaX) > Math.abs(event.deltaY)) {
          const delta = event.shiftKey ? event.deltaY : event.deltaX;
          this.setView(G.panBy(this.view, (delta / this.plotWidth()) * (this.view.end - this.view.start), this.total));
          return;
        }
        const anchor = G.xToTime(Math.max(0, x), this.view, this.plotWidth());
        this.stopFollow();
        this.setView(G.zoomAt(this.view, G.wheelFactor(event.deltaY, event.deltaMode), anchor, this.total));
      },
      { passive: false },
    );
    let drag = null;
    c.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || event.offsetX < GUTTER) return;
      drag = { x: event.clientX, view: this.view, moved: false };
      c.setPointerCapture(event.pointerId);
    });
    c.addEventListener("pointermove", (event) => {
      if (drag) {
        const dx = event.clientX - drag.x;
        if (Math.abs(dx) > 3) drag.moved = true;
        if (drag.moved) {
          this.stopFollow();
          this.hideTip();
          this.setView(G.panBy(drag.view, (-dx / this.plotWidth()) * (drag.view.end - drag.view.start), this.total), false);
          c.style.cursor = "grabbing";
        }
        return;
      }
      this.hoverAt(event.offsetX, event.offsetY);
    });
    c.addEventListener("pointerup", (event) => {
      const wasDrag = drag?.moved;
      drag = null;
      c.style.cursor = "";
      if (wasDrag) this.onWindow(this.windowNs());
      else {
        const hit = this.hitAt(event.offsetX, event.offsetY);
        if (hit && hit.item.kind !== "request") this.onOpen(hit.item);
      }
    });
    c.addEventListener("pointerleave", () => {
      if (!drag) this.hideTip();
    });
    c.addEventListener("dblclick", (event) => {
      if (event.offsetX < GUTTER) return;
      this.stopFollow();
      const anchor = G.xToTime(event.offsetX - GUTTER, this.view, this.plotWidth());
      this.setView(G.zoomAt(this.view, 0.4, anchor, this.total));
    });
    c.addEventListener("keydown", (event) => {
      if (!this.view) return;
      const span = this.view.end - this.view.start;
      const actions = {
        ArrowLeft: () => this.setView(G.panBy(this.view, -span * 0.15, this.total)),
        ArrowRight: () => this.setView(G.panBy(this.view, span * 0.15, this.total)),
        "+": () => this.zoomCenter(0.5),
        "=": () => this.zoomCenter(0.5),
        "-": () => this.zoomCenter(2),
        0: () => this.setView(G.fullView(this.total)),
        Home: () => {
          const { lo } = G.limits(this.total);
          this.setView({ start: lo, end: lo + span });
        },
        End: () => this.setView(G.followEnd(this.view, this.total)),
      };
      const action = actions[event.key];
      if (!action) return;
      event.preventDefault();
      if (event.key !== "End") this.stopFollow();
      action();
    });
  }

  stopFollow() {
    if (this.follow) {
      this.follow = false;
      this.followBox.checked = false;
    }
  }

  zoomCenter(factor) {
    if (!this.view) return;
    this.stopFollow();
    this.setView(G.zoomAt(this.view, factor, (this.view.start + this.view.end) / 2, this.total));
  }

  /** Intervalle sous le pointeur (coordonnées du canvas). */
  hitAt(x, y) {
    if (!this.view || x < GUTTER) return null;
    const lane = this.layout.find((l) => y >= l.top && y < l.top + l.height);
    if (!lane) return null;
    const width = this.plotWidth();
    const t = G.xToTime(x - GUTTER, this.view, width);
    const tol = (4 / width) * (this.view.end - this.view.start);
    this.hoverLane = lane.lane;
    if (y < lane.top + REQ_H + 3) return G.nearest(lane.lane.requests, t, tol, lane.lane.maxReq);
    const track = Math.floor((y - lane.top - REQ_H - 4) / TRACK_H);
    const list = lane.lane.byTrack[Math.max(0, Math.min(track, lane.lane.tracks - 1))];
    return G.nearest(list, t, tol, lane.lane.maxDur);
  }

  hoverAt(x, y) {
    const hit = this.hitAt(x, y);
    if (hit !== this.hover) {
      this.hover = hit;
      this.draw();
    }
    if (!hit) return this.hideTip();
    const originMs = this.originNs / 1e6;
    this.tip.innerHTML = `<dl>${G.describe(hit, originMs, { live: this.live })
      .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`)
      .join("")}</dl>${hit.item.kind !== "request" ? '<p class="muted small">Cliquer pour le détail</p>' : ""}`;
    this.tip.hidden = false;
    const box = this.host.getBoundingClientRect(),
      canvasBox = this.canvas.getBoundingClientRect();
    const left = Math.min(canvasBox.left - box.left + x + 14, this.host.clientWidth - this.tip.offsetWidth - 8);
    const top = canvasBox.top - box.top + y + 16;
    this.tip.style.left = `${Math.max(8, left)}px`;
    this.tip.style.top = `${top}px`;
    this.canvas.style.cursor = hit.item.kind === "request" ? "default" : "pointer";
  }

  hideTip() {
    this.tip.hidden = true;
    this.canvas.style.cursor = "";
    if (this.hover) {
      this.hover = null;
      this.draw();
    }
  }

  colors() {
    const style = getComputedStyle(this.host);
    const v = (name, fallback) => style.getPropertyValue(name).trim() || fallback;
    return {
      bg: v("--surface", "#fff"),
      band: v("--surface-2", "#f3f4f6"),
      ink: v("--ink", "#1b2430"),
      muted: v("--muted", "#5d6877"),
      line: v("--line", "#e3e7ec"),
      fail: v("--error", "#D55E00"),
      focus: v("--focus", "#1f6feb"),
    };
  }

  draw() {
    if (!this.view) return;
    const width = this.scroll.clientWidth;
    if (!width) return;
    const plot = this.plotWidth();
    this.layout = [];
    let y = AXIS;
    for (const lane of this.lanes) {
      const height = REQ_H + 4 + lane.tracks * TRACK_H + GAP;
      this.layout.push({ lane, top: y, height });
      y += height;
    }
    const height = Math.max(y + 4, AXIS + 40);
    const ratio = window.devicePixelRatio || 1;
    const c = this.canvas;
    c.style.width = `${width}px`;
    c.style.height = `${height}px`;
    if (c.width !== Math.round(width * ratio) || c.height !== Math.round(height * ratio)) {
      c.width = Math.round(width * ratio);
      c.height = Math.round(height * ratio);
    }
    this.scroll.style.maxHeight = `${MAX_HEIGHT}px`;
    const ctx = c.getContext("2d");
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    const col = this.colors();
    ctx.fillStyle = col.bg;
    ctx.fillRect(0, 0, width, height);
    this.drawAxis(ctx, col, plot, height);
    for (const [i, row] of this.layout.entries()) this.drawLane(ctx, col, row, plot, i);
    if (!this.lanes.length) {
      ctx.fillStyle = col.muted;
      ctx.font = "13px system-ui, sans-serif";
      ctx.fillText("Aucun appel horodaté dans cette session.", GUTTER, AXIS + 24);
    }
    const originMs = this.originNs / 1e6;
    this.readout.textContent = `${F.clockMs(originMs + this.view.start)} → ${F.clockMs(originMs + this.view.end)} · ${F.duration(
      this.view.end - this.view.start,
    )} affichées${this.wasFull ? " (toute la session)" : ""}`;
  }

  drawAxis(ctx, col, plot, height) {
    const originMs = this.originNs / 1e6;
    const marks = G.ticks(this.view, originMs, plot, { tzOffsetMin: new Date(originMs).getTimezoneOffset() });
    ctx.font = "11px system-ui, sans-serif";
    ctx.textBaseline = "middle";
    ctx.strokeStyle = col.line;
    ctx.lineWidth = 1;
    for (const mark of marks) {
      const x = GUTTER + Math.round(G.timeToX(mark.t, this.view, plot)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, AXIS - 6);
      ctx.lineTo(x, height);
      ctx.stroke();
      ctx.fillStyle = col.muted;
      ctx.textAlign = "center";
      ctx.fillText(G.tickLabel(mark.abs, mark.step), Math.min(Math.max(x, GUTTER + 30), GUTTER + plot - 30), AXIS / 2 - 2);
    }
    ctx.beginPath();
    ctx.moveTo(GUTTER, AXIS - 0.5);
    ctx.lineTo(GUTTER + plot, AXIS - 0.5);
    ctx.stroke();
  }

  drawLane(ctx, col, row, plot, index) {
    const { lane, top, height } = row;
    if (index % 2 === 1) {
      ctx.fillStyle = col.band;
      ctx.fillRect(0, top, GUTTER + plot + 12, height);
    }
    ctx.fillStyle = col.ink;
    ctx.font = `${lane.depth ? "" : "600 "}12px system-ui, sans-serif`;
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    const indent = 10 + Math.min(lane.depth, 6) * 12;
    ctx.fillText(fit(ctx, lane.label, GUTTER - indent - 8), indent, top + 4);
    ctx.fillStyle = col.muted;
    ctx.font = "11px system-ui, sans-serif";
    const sub = `${F.plural(lane.calls.length, "appel")}${lane.model ? " · " + lane.model : ""}`;
    ctx.fillText(fit(ctx, sub, GUTTER - indent - 8), indent, top + 19);
    ctx.save();
    ctx.beginPath();
    ctx.rect(GUTTER, top, plot, height);
    ctx.clip();
    const x = (t) => GUTTER + G.timeToX(t, this.view, plot);
    const [r0, r1] = G.visibleSlice(lane.requests, this.view.start, this.view.end, lane.maxReq);
    ctx.globalAlpha = 0.8;
    ctx.fillStyle = G.REQUEST_COLOR;
    for (let i = r0; i < r1; i++) {
      const r = lane.requests[i];
      const known = r.item.start_known !== false;
      const x0 = x(r.s),
        w = known ? Math.max(2, x(r.e) - x0) : 2;
      ctx.fillRect(known ? x0 : x(r.e) - 1, top + 2, w, REQ_H);
    }
    ctx.globalAlpha = 1;
    for (let track = 0; track < lane.tracks; track++) {
      const list = lane.byTrack[track];
      const [i0, i1] = G.visibleSlice(list, this.view.start, this.view.end, lane.maxDur);
      const y = top + REQ_H + 4 + track * TRACK_H;
      for (let i = i0; i < i1; i++) this.drawCall(ctx, col, list[i], x, y);
    }
    if (this.hover && this.hoverLane === lane) {
      const h = this.hover;
      const isReq = h.item.kind === "request";
      const y = isReq ? top + 2 : top + REQ_H + 4 + h.track * TRACK_H;
      ctx.strokeStyle = col.focus;
      ctx.lineWidth = 2;
      ctx.strokeRect(x(h.s) - 1, y - 1, Math.max(2, x(h.e) - x(h.s)) + 2, (isReq ? REQ_H : TRACK_H - 3) + 2);
    }
    ctx.restore();
  }

  drawCall(ctx, col, iv, x, y) {
    const x0 = x(iv.s),
      w = Math.max(2, x(iv.e) - x0),
      h = TRACK_H - 3;
    const failed = G.FAILED.has(iv.item.status);
    ctx.fillStyle = G.category(iv.item.category).color;
    ctx.fillRect(x0, y, w, h);
    if (failed) {
      ctx.strokeStyle = col.fail;
      ctx.lineWidth = 2;
      ctx.strokeRect(x0 + 1, y + 1, Math.max(0, w - 2), h - 2);
      if (w >= 6) {
        ctx.fillStyle = col.ink;
        ctx.beginPath();
        ctx.moveTo(x0 + w, y);
        ctx.lineTo(x0 + w - Math.min(7, w), y);
        ctx.lineTo(x0 + w, y + Math.min(7, h));
        ctx.closePath();
        ctx.fill();
      }
    } else if (iv.open) {
      ctx.setLineDash([3, 2]);
      ctx.strokeStyle = col.ink;
      ctx.lineWidth = 1;
      ctx.strokeRect(x0 + 0.5, y + 0.5, w - 1, h - 1);
      ctx.setLineDash([]);
    }
  }
}

/** Texte coupé avec « … » pour tenir dans `width` pixels. */
function fit(ctx, text, width) {
  const value = String(text ?? "");
  if (ctx.measureText(value).width <= width) return value;
  let lo = 0,
    hi = value.length;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (ctx.measureText(value.slice(0, mid) + "…").width <= width) lo = mid;
    else hi = mid - 1;
  }
  return value.slice(0, lo) + "…";
}
