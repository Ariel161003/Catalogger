// Small SVG chart helpers (no libraries): time axis, stacked time bars, sparklines, tooltip.
"use strict";

const T = {
  MIN: 60e3, HOUR: 3600e3, DAY: 86400e3,
  parse(s) { if (!s) return null; s = String(s).trim().replace(" ", "T"); if (!/[zZ]|[+-]\d\d:?\d\d$/.test(s)) s += "Z"; const v = Date.parse(s); return isNaN(v) ? null : v; },
  fmt(ms, withSec = true) { if (ms == null) return ""; const s = new Date(ms).toISOString().replace("T", " "); return withSec ? s.slice(0, 19) : s.slice(0, 16); },
  input(ms) { return ms == null ? "" : new Date(ms).toISOString().slice(0, 19); },  // datetime-local value (UTC)
  dur(ms) {
    const m = Math.round(ms / T.MIN);
    if (m < 60) return `${m} min`;
    if (m < 2880) return `${+(m / 60).toFixed(m % 60 ? 1 : 0)} h`;
    return `${+(m / 1440).toFixed(1)} days`;
  },
};
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const nf = new Intl.NumberFormat("en-US");
const fmtN = (n) => (n == null ? "" : nf.format(n));
const fmtShort = (n) => n >= 1e6 ? (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(n >= 1e4 ? 0 : 1) + "k" : String(n);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const Charts = {
  TICKS: [1, 5, 15, 30, 60, 180, 360, 720, 1440, 2880, 10080, 43200].map((m) => m * 60e3),

  ticks(x0, x1, width, minPx = 90) {
    const span = x1 - x0;
    const step = Charts.TICKS.find((s) => (s / span) * width >= minPx) || Charts.TICKS[Charts.TICKS.length - 1];
    const out = [];
    for (let t = Math.ceil(x0 / step) * step; t <= x1; t += step) out.push(t);
    return { step, ticks: out };
  },

  tickLabel(t, step, prev) {
    const d = new Date(t);
    const day = `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`;
    if (step >= T.DAY) return day;
    const hm = d.toISOString().slice(11, 16);
    const newDay = prev == null || new Date(prev).getUTCDate() !== d.getUTCDate();
    return newDay ? `${day} ${hm}` : hm;
  },

  // x-axis row (labels only); gridlines are drawn inside each lane
  axis(el, x0, x1) {
    const w = el.clientWidth || 800, h = 22;
    const { step, ticks } = Charts.ticks(x0, x1, w);
    let prev = null, s = "";
    for (const t of ticks) {
      const x = ((t - x0) / (x1 - x0)) * w;
      s += `<text x="${x.toFixed(1)}" y="14" font-size="11" fill="var(--muted)" text-anchor="${x < 40 ? "start" : x > w - 40 ? "end" : "middle"}">${esc(Charts.tickLabel(t, step, prev))}</text>`;
      prev = t;
    }
    el.innerHTML = `<svg viewBox="0 0 ${w} ${h}" height="${h}" preserveAspectRatio="none">${s}</svg>`;
  },

  /** Stacked bars over time.
   *  buckets: Map(ms -> {key: n}); keys: bottom->top; colors: key -> css color */
  stack(el, { buckets, keys, colors, x0, x1, bucketMs, height = 64, max: fixedMax }) {
    const w = el.clientWidth || 800;
    const pxPer = w / (x1 - x0);
    const bw = bucketMs * pxPer;
    const gap = bw > 5 ? 1 : 0;
    let max = fixedMax || 0;
    if (!fixedMax) for (const v of buckets.values()) { let s = 0; for (const k of keys) s += v[k] || 0; if (s > max) max = s; }
    const top = 6, base = height - 1, ph = base - top;
    let s = "";
    // gridlines at tick positions + baseline
    const { ticks } = Charts.ticks(x0, x1, w);
    for (const t of ticks) { const x = ((t - x0) * pxPer).toFixed(1); s += `<line x1="${x}" x2="${x}" y1="0" y2="${height}" stroke="var(--grid)" stroke-width="1"/>`; }
    s += `<line x1="0" x2="${w}" y1="${base + 0.5}" y2="${base + 0.5}" stroke="var(--axis)" stroke-width="1"/>`;
    if (max > 0) {
      for (const [b, v] of buckets) {
        const x = (b - x0) * pxPer;
        if (x + bw < 0 || x > w) continue;
        let y = base;
        for (const k of keys) {
          const n = v[k] || 0;
          if (!n) continue;
          const hgt = Math.max((n / max) * ph, 1.5);
          y -= hgt;
          s += `<rect x="${(x + gap / 2).toFixed(2)}" y="${y.toFixed(2)}" width="${Math.max(bw - gap, 0.8).toFixed(2)}" height="${(hgt - (gap && hgt > 3 ? 0.5 : 0)).toFixed(2)}" fill="${colors[k]}"/>`;
        }
      }
      s += `<text x="4" y="${top + 4}" font-size="10" fill="var(--muted)">${esc(fmtShort(max))}</text>`;
    } else {
      s += `<text x="4" y="${height / 2 + 4}" font-size="11" fill="var(--muted)">nothing in this range</text>`;
    }
    el.innerHTML = `<svg viewBox="0 0 ${w} ${height}" height="${height}" preserveAspectRatio="none">${s}</svg>`;
    return max;
  },

  /** A status strip over time: one block per bucket, coloured by its state.
   *  buckets: Map(ms -> state); colors: state -> css color. Buckets with no state are left empty. */
  status(el, { buckets, colors, x0, x1, bucketMs, height = 18 }) {
    const w = el.clientWidth || 800;
    const pxPer = w / (x1 - x0), bw = bucketMs * pxPer;
    let s = `<rect x="0" y="2" width="${w}" height="${height - 4}" rx="3" fill="var(--surface-2)"/>`;   // no data
    for (const [b, st] of buckets) {
      const x = (b - x0) * pxPer;
      if (x + bw < 0 || x > w || !colors[st]) continue;
      const a = Math.max(x, 0), z = Math.min(x + bw, w);
      s += `<rect x="${a.toFixed(2)}" y="2" width="${Math.max(z - a, 1).toFixed(2)}" height="${height - 4}" fill="${colors[st]}"/>`;
    }
    el.innerHTML = `<svg viewBox="0 0 ${w} ${height}" height="${height}" preserveAspectRatio="none">${s}</svg>`;
  },

  // tiny sparkline: errors (bars, critical colour) over warnings (bars, warning colour)
  spark(spark, w = 120, h = 22) {
    if (!spark) return "";
    const n = spark.errors.length, bw = w / n;
    const max = Math.max(1, ...spark.errors.map((e, i) => e + spark.warnings[i]));
    let s = `<line x1="0" x2="${w}" y1="${h - 0.5}" y2="${h - 0.5}" stroke="var(--axis)"/>`;
    for (let i = 0; i < n; i++) {
      const e = spark.errors[i], wn = spark.warnings[i];
      const he = e ? Math.max((e / max) * (h - 2), 1.5) : 0, hw = wn ? Math.max((wn / max) * (h - 2), 1.5) : 0;
      if (he) s += `<rect x="${(i * bw).toFixed(1)}" y="${(h - 1 - he).toFixed(1)}" width="${Math.max(bw - 0.6, 0.8).toFixed(1)}" height="${he.toFixed(1)}" fill="var(--sev-error)"/>`;
      if (hw) s += `<rect x="${(i * bw).toFixed(1)}" y="${(h - 1 - he - hw).toFixed(1)}" width="${Math.max(bw - 0.6, 0.8).toFixed(1)}" height="${hw.toFixed(1)}" fill="var(--sev-warning)"/>`;
    }
    return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">${s}</svg>`;
  },
};

const Tip = {
  el: null,
  show(html, ev) {
    this.el = this.el || document.getElementById("tip");
    this.el.innerHTML = html;
    this.el.style.display = "block";
    const r = this.el.getBoundingClientRect();
    let x = ev.clientX + 14, y = ev.clientY + 14;
    if (x + r.width > innerWidth - 8) x = ev.clientX - r.width - 14;
    if (y + r.height > innerHeight - 8) y = ev.clientY - r.height - 14;
    this.el.style.left = Math.max(4, x) + "px";
    this.el.style.top = Math.max(4, y) + "px";
  },
  hide() { if (this.el) this.el.style.display = "none"; },
};
