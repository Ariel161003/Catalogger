// Catalogger web UI (plain JS, no build step).
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const SEVS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];
const LAYER_ORDER = { network: 0, edge: 1, backend: 2 };
const LAYER_LABEL = { network: "Network (switches)", edge: "Edge (Ana / Int)", backend: "Backend (BE cluster)" };
const SEV_COLOR = { DEBUG: "var(--sev-debug)", INFO: "var(--sev-info)", WARNING: "var(--sev-warning)", ERROR: "var(--sev-error)", CRITICAL: "var(--sev-critical)" };
const ALERT_COLOR = { L1: "var(--alert-l1)", L2: "var(--alert-l2)", L3: "var(--alert-l3)" };
const LAYER_COLOR = { network: "var(--layer-network)", edge: "var(--layer-edge)", backend: "var(--layer-backend)" };
const CAT_COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"];
const TL_ORIGIN = Date.UTC(2000, 0, 3);   // must match the server's time_bucket origin

const S = { system: null, systems: [], meta: null, lo: null, hi: null, vlo: null, vhi: null, rangeAsk: 0, from: null, to: null, tab: "timeline", dirty: new Set(), catalog: null, qid: null, qparams: {} };

// ============================================================ API
async function api(path, opts) {
  const r = await fetch(path, opts);
  let j;
  try { j = await r.json(); } catch { j = { error: r.statusText }; }
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
const clean = (o) => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== "" && v != null && v !== false));
// every request is for the system chosen on the start screen
// ...and, with "Hide noise" on, only for the edge services picked in its list (svc_add / svc_drop: the
// changes to the default list; the report's Edge part follows the list even with the button off)
const selParams = () => ({ svc_add: S.sel?.add?.length ? JSON.stringify(S.sel.add) : "",
                           svc_drop: S.sel?.drop?.length ? JSON.stringify(S.sel.drop) : "" });
const get = (path, params = {}) => api(path + "?" + new URLSearchParams(clean({ system: S.system, important: S.important ? "1" : "", ...selParams(), ...params })));
const post = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ system: S.system, ...body }) });
const showErr = (el, e) => { el.innerHTML = `<div class="err">${esc(e.message || e)}</div>`; };
const busy = (el, text = "Loading…") => { el.innerHTML = `<div class="busy">${esc(text)}</div>`; };
const rangeParams = () => ({ from: T.fmt(S.from), to: T.fmt(S.to) });

// ============================================================ state <-> URL
function readHash() {
  const h = new URLSearchParams(location.hash.slice(1));
  if (h.get("tab")) S.tab = h.get("tab") === "status" ? "critical" : h.get("tab");
  if (h.get("from")) S.from = T.parse(h.get("from"));
  if (h.get("to")) S.to = T.parse(h.get("to"));
  if (h.get("q")) S.qid = h.get("q");
  if (h.get("sys")) S.system = h.get("sys");
}
function writeHash() {
  const h = new URLSearchParams({ sys: S.system || "", tab: S.tab, from: T.fmt(S.from), to: T.fmt(S.to) });
  if (S.tab === "queries" && S.qid) h.set("q", S.qid);
  history.replaceState(null, "", "#" + h.toString());
}

function setRange(from, to, { render = true } = {}) {
  from = Math.max(from, S.lo); to = Math.min(to, S.hi);
  if (to - from < T.MIN) to = from + T.MIN;
  S.from = from; S.to = to;
  $("#g-from").value = T.input(from); $("#g-to").value = T.input(to);
  ["timeline", "critical", "report", "events"].forEach((t) => S.dirty.add(t));
  writeHash();
  if (render) renderTab();
}

// Tabs kept in the code but not offered to users (their buttons are `hidden` in index.html).
const HIDDEN_TABS = new Set(["queries", "sql"]);

function showTab(tab) {
  if (HIDDEN_TABS.has(tab) || !$("#v-" + tab)) tab = "timeline";   // e.g. an old link with #tab=sql
  S.tab = tab;
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$("section.view").forEach((s) => s.classList.toggle("active", s.id === "v-" + tab));
  writeHash();
  renderTab();
}
function renderTab(force = false) {
  const t = S.tab;
  if (!force && !S.dirty.has(t) && $("#v-" + t).dataset.loaded) return;
  S.dirty.delete(t);
  $("#v-" + t).dataset.loaded = "1";
  ({ timeline: renderTimeline, critical: renderCritical, report: renderReport, events: () => loadEvents(false), queries: renderQueries, sql: renderSqlSchema, data: renderData })[t]?.();
}

// ============================================================ selects
const hostsOf = (layer) => [...new Map(S.meta.components.filter((c) => !layer || c.layer === layer).map((c) => [c.host, c])).values()]
  .sort((a, b) => LAYER_ORDER[a.layer] - LAYER_ORDER[b.layer] || a.host.localeCompare(b.host));
// components of a host, or of every host in a layer when no host is chosen
const compsOf = (host, layer) => [...new Set(S.meta.components.filter((c) => (!host || c.host === host) && (!layer || c.layer === layer)).map((c) => c.component))].sort();

function fillSelect(sel, items, any = "All") {
  const cur = sel.value;
  sel.innerHTML = (any != null ? `<option value="">${esc(any)}</option>` : "") +
    items.map((i) => (typeof i === "string" ? `<option>${esc(i)}</option>` : `<option value="${esc(i.value)}">${esc(i.label)}</option>`)).join("");
  if ([...sel.options].some((o) => o.value === cur)) sel.value = cur;
}
function fillHosts(sel, layer) {
  fillSelect(sel, hostsOf(layer).map((c) => ({ value: c.host, label: `${c.host} (${c.layer})` })));
}
function initSelects() {
  $$(".sel-layer").forEach((s) => fillSelect(s, S.meta.layers.map((l) => ({ value: l, label: LAYER_LABEL[l] || l }))));
  $$(".sel-host").forEach((s) => fillHosts(s));
  $$(".sel-component").forEach((s) => fillSelect(s, compsOf()));
  $$(".sel-sev").forEach((s) => fillSelect(s, SEVS.map((v) => ({ value: v, label: v + " and worse" })), "Any"));
}

// ============================================================ tables
const NUM_T = /INT|DOUBLE|FLOAT|DECIMAL|REAL|NUMERIC/;
const MSG_COLS = new Set(["message", "example", "pattern", "switch_message", "last_error", "note", "content"]);

function renderTable(el, res, { onRow, highlight, csvName } = {}) {
  const { columns, types, rows } = res;
  if (!rows.length) { el.innerHTML = `<div class="sub" style="padding:10px 0">No rows.</div>`; return; }
  let order = null, data = rows.slice();
  const kind = columns.map((c, i) => (/TIMESTAMP/.test(types[i]) ? "ts" : NUM_T.test(types[i]) ? "num" : MSG_COLS.has(c) ? "msg" : c === "sev" ? "sev" : ""));
  const cell = (v, k) => {
    if (v == null) return `<td class="${k}"></td>`;
    if (k === "ts") return `<td class="ts"><span class="tslink" data-ts="${esc(v)}" title="Show the timeline ±15 min around this moment">${esc(String(v).slice(0, 23))}</span></td>`;
    if (k === "num") return `<td class="num">${typeof v === "number" ? fmtN(v) : esc(v)}</td>`;
    if (k === "sev") return `<td><span class="sevtag ${esc(v)}">${esc(v)}</span></td>`;
    if (typeof v === "object") v = JSON.stringify(v);
    return `<td class="${k}">${esc(v)}</td>`;
  };
  const draw = () => {
    el.innerHTML = `<div class="table-wrap"><table class="data"><thead><tr>${columns.map((c, i) =>
      `<th class="${kind[i] === "num" ? "num" : ""}" data-i="${i}" title="Sort">${esc(c)}${order && order.i === i ? (order.dir > 0 ? " ▲" : " ▼") : ""}</th>`).join("")}</tr></thead><tbody>${
      data.map((r, ri) => `<tr data-r="${ri}" class="${onRow ? "click" : ""} ${highlight && highlight(r) ? "hl" : ""}">${r.map((v, i) => cell(v, kind[i])).join("")}</tr>`).join("")}</tbody></table></div>`;
  };
  draw();
  el.onclick = (e) => {
    const th = e.target.closest("th");
    if (th) {
      const i = +th.dataset.i;
      order = { i, dir: order && order.i === i ? -order.dir : kind[i] === "num" ? -1 : 1 };
      data.sort((a, b) => (a[i] == null) - (b[i] == null) || (a[i] < b[i] ? -1 : a[i] > b[i] ? 1 : 0) * order.dir);
      return draw();
    }
    const ts = e.target.closest(".tslink");
    if (ts) { const t = T.parse(ts.dataset.ts); setRange(t - 15 * T.MIN, t + 15 * T.MIN, { render: false }); return showTab("timeline"); }
    const tr = e.target.closest("tr[data-r]");
    if (tr && onRow) onRow(Object.fromEntries(columns.map((c, i) => [c, data[+tr.dataset.r][i]])));
  };
  return {
    csv() {
      const q = (v) => (v == null ? "" : /[",\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v));
      const text = [columns.map(q).join(","), ...data.map((r) => r.map(q).join(","))].join("\n");
      const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(new Blob([text], { type: "text/csv" })), download: (csvName || "result") + ".csv" });
      a.click(); URL.revokeObjectURL(a.href);
    },
  };
}

// ============================================================ TIMELINE
const TL = { res: null };

async function renderTimeline() {
  const body = $("#tl-body");
  busy(body);
  const metric = $("#tl-metric").value;
  const width = Math.max(300, (body.clientWidth || 1000) - 190);
  const buckets = Math.round(Math.min(600, width / 4));
  // the BIT strip belongs to the edge: shown unless the lanes are limited to another layer
  const withBit = S.meta.layers.includes("edge") && ["", "edge"].includes($("#tl-layer").value);
  // the bars are drawn as soon as they arrive; the BIT strip fills in when its own request returns
  const seq = (TL.seq = (TL.seq || 0) + 1);
  const bitP = withBit ? get("/api/bit_status", { ...rangeParams(), buckets }).catch(() => null) : null;
  try {
    const res = await get("/api/timeline", {
      ...rangeParams(), group: $("#tl-group").value, layer: $("#tl-layer").value,
      min_sev: metric === "problems" ? "WARNING" : metric === "errors" ? "ERROR" : "", buckets,
      hide_noise: S.important ? "1" : "0",
    });
    if (seq !== TL.seq) return;              // a newer request is on its way
    TL.res = res; TL.bit = null; TL.bitLoading = !!bitP;
  } catch (e) { if (seq === TL.seq) showErr(body, e); return; }
  drawTimeline();
  if (bitP) {
    const bit = await bitP;
    if (seq !== TL.seq) return;
    TL.bit = bit; TL.bitLoading = false;
    drawTimeline();
  }
}

function laneMeta(group, g) {
  if (group === "layer") return { layer: g, title: LAYER_LABEL[g] || g, filter: { layer: g } };
  if (group === "host") { const c = S.meta.components.find((x) => x.host === g); return { layer: c?.layer, title: g, sub: c?.layer, filter: { host: g } }; }
  const [host, comp] = g.split(" / ");
  const c = S.meta.components.find((x) => x.host === host && x.component === comp);
  return { layer: c?.layer, title: comp, sub: host, filter: { host, component: comp } };
}

// BIT result codes (pz BIT): what the common ones mean, for the strip's tooltip
const BIT_CODES = { 401: "a queue is filling", 502: "data missing in a queue", 504: "UI not consuming alerts", 505: "hardware down", 510: "fiber warning", 513: "fiber not healthy" };
const bitCode = (c) => `${c}${BIT_CODES[c] ? ` (${BIT_CODES[c]})` : +c >= 510 ? " (warning)" : +c >= 300 && +c < 500 ? " (caution)" : +c >= 500 ? " (fatal)" : ""}`;

// per timeline bar: green = every BIT verdict OK, red = any machine reported BIT errors
function bitBars(res) {
  const m = new Map();
  for (const [b, host, ok, bad, codes] of res.rows) {
    const t = T.parse(b);
    const v = m.get(t) || m.set(t, { ok: 0, bad: 0, codes: new Set(), hosts: {} }).get(t);
    v.ok += ok; v.bad += bad;
    (codes || []).forEach((c) => String(c).split(",").forEach((x) => x.trim() && v.codes.add(x.trim())));
    const h = v.hosts[host] || (v.hosts[host] = { ok: 0, bad: 0 });
    h.ok += ok; h.bad += bad;
  }
  return m;
}

// ---- switch reboots (/api/switch_boots), loaded when a system opens
async function loadBoots() {
  try { S.boots = await get("/api/switch_boots"); } catch { S.boots = null; }
}
// every reboot of these switches: [{host, at (ms), b}]
function rebootsOf(hosts) {
  const out = [];
  for (const sw of S.boots?.switches || []) {
    if (!hosts.includes(sw.host)) continue;
    for (const b of sw.boots) { const at = T.parse(b.t || b.requested_at); if (at) out.push({ host: sw.host, at, b }); }
  }
  return out.sort((a, b) => a.at - b.at);
}
// which switches a timeline lane stands for
function laneSwitches(l) {
  if (l.layer !== "network") return [];
  if (l.filter?.host) return [l.filter.host];
  return (S.boots?.switches || []).map((s) => s.host);
}
function rebootText(x) {
  const b = x.b;
  return `${x.host} ${b.t ? "booted" : "reboot requested"} ${T.fmt(x.at, false)} UTC` +
    (b.reason ? ` · reason: ${b.reason}` : "") + (b.requested ? ` · requested: ${b.requested}` : "") +
    ` · from: ${b.how.join(", ")}`;
}

function drawTimeline() {
  const r = TL.res, body = $("#tl-body");
  const x0 = T.parse(r.from), x1 = T.parse(r.to), bucketMs = r.bucket_minutes * T.MIN;
  const lanes = new Map();
  for (const [b, g, sev, n] of r.rows) {
    if (!lanes.has(g)) lanes.set(g, new Map());
    const m = lanes.get(g), t = T.parse(b);
    (m.get(t) || m.set(t, {}).get(t))[sev] = n;
  }
  let names = [...lanes.keys()].map((g) => ({ g, ...laneMeta(r.group, g) }));
  if (r.group === "layer") names = S.meta.layers.filter((l) => !$("#tl-layer").value || l === $("#tl-layer").value).map((g) => ({ g, ...laneMeta("layer", g) }));
  names.sort((a, b) => (LAYER_ORDER[a.layer] ?? 9) - (LAYER_ORDER[b.layer] ?? 9) || a.title.localeCompare(b.title) || (a.sub || "").localeCompare(b.sub || ""));
  if (r.group === "component") {   // most problematic first within the cap
    names = names.map((l) => ({ ...l, total: [...(lanes.get(l.g)?.values() || [])].reduce((s, v) => s + Object.values(v).reduce((a, b) => a + b, 0), 0) }));
    if (names.length > 40) names = names.sort((a, b) => b.total - a.total).slice(0, 40).sort((a, b) => (LAYER_ORDER[a.layer] ?? 9) - (LAYER_ORDER[b.layer] ?? 9) || b.total - a.total);
  }
  const keys = ["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"];
  const usedSev = new Set(r.rows.map((x) => x[2]));

  $("#tl-legend").innerHTML = keys.filter((k) => usedSev.has(k)).map((k) => `<span><i style="background:${SEV_COLOR[k]}"></i>${k}</span>`).join("") +
    `<span class="sub" style="margin-left:auto">${esc(T.fmt(x0, false))} → ${esc(T.fmt(x1, false))} UTC · ${esc(T.dur(x1 - x0))} · one bar = ${esc(T.dur(bucketMs))}</span>`;

  // lane height: fill most of the window when there are few lanes, stay readable when there are many
  const avail = Math.max(320, innerHeight - 330);
  const minH = r.group === "layer" ? 120 : r.group === "host" ? 80 : 56;
  const h = Math.round(Math.min(260, Math.max(minH, avail / Math.max(names.length, 1))));
  const laneHtml = (l, i) => `<div class="lane" data-i="${i}"><div class="name" title="${esc(l.title)}${l.sub ? " · " + esc(l.sub) : ""}">` +
    `<b><span class="swatch" style="background:${LAYER_COLOR[l.layer] || "var(--muted)"}"></span>${esc(l.title)}</b>${l.sub ? `<span>${esc(l.sub)}</span>` : ""}</div><div class="plot"></div></div>`;
  const all = [...names];
  if (!names.length) { body.innerHTML = `<div class="sub">Nothing logged in this range with these filters.</div>`; return; }
  const bit = TL.bit?.has_bit ? bitBars(TL.bit) : null;
  const bitHtml = TL.bitLoading ? `<div class="lane bitlane"><div class="name"><b>BIT status</b><span>full edge</span></div><div class="plot bit-wait"><span class="busy">Loading BIT status…</span></div></div>`
    : bit ? `<div class="lane bitlane"><div class="name" title="BIT verdicts of the edge machines (bit_status): green = all OK, red = any errors, empty = no BIT result">` +
    `<b>BIT status</b><span>full edge <i class="bk g"></i>OK <i class="bk r"></i>errors</span></div><div class="plot"></div></div>` : "";
  body.innerHTML = `<div class="lanes">${bitHtml}${all.map(laneHtml).join("")}<div class="brush"></div><div class="hoverline"></div></div><div class="axis-row"><div></div><div class="axis"></div></div>`;
  if (r.group === "component" && lanes.size > 40) body.insertAdjacentHTML("beforeend", `<div class="sub" style="margin-top:6px">Showing the 40 busiest of ${lanes.size} components. Filter by layer or host to see the rest.</div>`);

  const plots = $$(".lane:not(.bitlane) .plot", body);
  if (bit) {
    const states = new Map([...bit].map(([t, v]) => [t, v.bad ? "red" : v.ok ? "green" : null]));
    Charts.status($(".bitlane .plot", body), { buckets: states, colors: { green: "var(--good)", red: "var(--sev-critical)" }, x0, x1, bucketMs });
  }
  all.forEach((l, i) => {
    l.data = lanes.get(l.g) || new Map();
    l.keys = keys;
    Charts.stack(plots[i], { buckets: l.data, keys, colors: SEV_COLOR, x0, x1, bucketMs, height: h });
    // switch reboots: a dashed line with ↻ at the time the switch came up
    l.reboots = rebootsOf(laneSwitches(l)).filter((x) => x.at >= x0 && x.at <= x1);
    const svg = $("svg", plots[i]);
    if (svg && l.reboots.length) {
      const w = plots[i].clientWidth || 800;
      svg.insertAdjacentHTML("beforeend", l.reboots.map((x) => {
        const xx = ((x.at - x0) / (x1 - x0) * w).toFixed(1);
        return `<line x1="${xx}" x2="${xx}" y1="0" y2="${h}" stroke="var(--accent)" stroke-width="1.5" stroke-dasharray="3 2"/>` +
          `<text x="${+xx + 3}" y="12" font-size="12" font-weight="700" fill="var(--accent)">↻${laneSwitches(l).length > 1 ? " " + esc(x.host) : ""}</text>`;
      }).join(""));
    }
  });
  Charts.axis($(".axis", body), x0, x1);

  // ---- interaction: hover tooltip, drag to zoom, click to open events
  const lanesEl = $(".lanes", body), brush = $(".brush", body), hl = $(".hoverline", body);
  const geo = () => { const p = plots[0].getBoundingClientRect(), c = lanesEl.getBoundingClientRect(); return { left: p.left, width: p.width, off: p.left - c.left }; };
  const msAt = (clientX) => { const g = geo(); return x0 + ((clientX - g.left) / g.width) * (x1 - x0); };
  const bucketAt = (ms) => TL_ORIGIN + Math.floor((ms - TL_ORIGIN) / bucketMs) * bucketMs;
  let drag = null;
  lanesEl.onmousedown = (e) => { if (!e.target.closest(".plot")) return; drag = { x: e.clientX }; e.preventDefault(); };
  lanesEl.onmousemove = (e) => {
    const g = geo(), inside = e.clientX >= g.left && e.clientX <= g.left + g.width;
    if (drag) {
      const a = Math.max(Math.min(drag.x, e.clientX), g.left), b = Math.min(Math.max(drag.x, e.clientX), g.left + g.width);
      Object.assign(brush.style, { display: "block", left: a - g.left + g.off + "px", width: b - a + "px" });
      Tip.hide(); return;
    }
    const laneEl = e.target.closest(".lane");
    if (!inside || !laneEl) { hl.style.display = "none"; Tip.hide(); return; }
    Object.assign(hl.style, { display: "block", left: e.clientX - g.left + g.off + "px" });
    if (laneEl.classList.contains("bitlane")) {
      if (!bit) { Tip.hide(); return; }
      const b = bucketAt(msAt(e.clientX)), v = bit.get(b);
      const when = `<div class="sub">${esc(T.fmt(b, false))} – ${esc(T.fmt(b + bucketMs, false).slice(11))} UTC</div>`;
      if (!v) return Tip.show(`<div class="t">BIT status</div>${when}<div class="sub">no BIT result in this bar</div>`, e);
      const tot = v.ok + v.bad;
      const hostRows = Object.entries(v.hosts).map(([h, x]) =>
        `<tr><td><i style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${x.bad ? "var(--sev-critical)" : "var(--good)"}"></i> ${esc(h)}</td><td class="n">${x.bad ? `${fmtN(x.bad)} with errors` : "all OK"}</td></tr>`).join("");
      return Tip.show(`<div class="t">BIT status: ${v.bad ? `<span style="color:var(--sev-critical)">errors</span>` : `<span style="color:var(--good)">OK</span>`}</div>${when}` +
        (v.bad ? `<div>${Math.round((100 * v.bad) / tot)}% of ${fmtN(tot)} BIT results had errors</div>` : `<div>${fmtN(tot)} BIT results, all OK</div>`) +
        `<table>${hostRows}</table>` + (v.codes.size ? `<div class="sub" style="margin-top:4px">Codes: ${[...v.codes].sort().map(bitCode).map(esc).join(", ")}</div>` : "") +
        `<div class="sub" style="margin-top:4px">Click to open the BIT results · drag to zoom</div>`, e);
    }
    const l = all[+laneEl.dataset.i], b = bucketAt(msAt(e.clientX)), v = l.data.get(b) || {};
    const rows = l.keys.filter((k) => v[k]).map((k) => `<tr><td><i style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${SEV_COLOR[k]}"></i> ${k}</td><td class="n">${fmtN(v[k])}</td></tr>`).join("");
    const rb = (l.reboots || []).filter((x) => x.at >= b && x.at < b + bucketMs);
    Tip.show(`<div class="t">${esc(l.title)}${l.sub ? ` <span class="sub">${esc(l.sub)}</span>` : ""}</div><div class="sub">${esc(T.fmt(b, false))} – ${esc(T.fmt(b + bucketMs, false).slice(11))} UTC</div>` +
      (rb.length ? `<div style="color:var(--accent);margin:4px 0">${rb.map((x) => "↻ " + esc(rebootText(x))).join("<br>")}</div>` : "") +
      (rows ? `<table>${rows}</table>` : `<div class="sub">nothing logged</div>`) + `<div class="sub" style="margin-top:4px">Click to open these events · drag to zoom</div>`, e);
  };
  lanesEl.onmouseleave = () => { hl.style.display = "none"; Tip.hide(); };
  window.onmouseup = (e) => {
    if (!drag || S.tab !== "timeline") { drag = null; return; }
    const d = drag; drag = null; brush.style.display = "none";
    if (Math.abs(e.clientX - d.x) > 4) {
      const a = msAt(Math.min(d.x, e.clientX)), b = msAt(Math.max(d.x, e.clientX));
      return setRange(Math.floor(a / 1000) * 1000, Math.ceil(b / 1000) * 1000);
    }
    const laneEl = e.target.closest(".lane");
    if (!laneEl) return;
    if (laneEl.classList.contains("bitlane")) {
      if (!bit) return;
      // a red bar opens the failed verdicts; any other bar all verdicts ("Component " with the space
      // leaves out the "Metric not found ... component_name" lines)
      const b = bucketAt(msAt(e.clientX)), v = bit.get(b);
      return openEvents({ layer: "edge", component: "bit_status", text: v?.bad ? "errors: {" : "Component " }, Math.max(b, S.lo), Math.min(b + bucketMs, S.hi));
    }
    const l = all[+laneEl.dataset.i];
    const b = bucketAt(msAt(e.clientX)), metric = $("#tl-metric").value;
    openEvents({ ...l.filter, layer: l.filter.layer || $("#tl-layer").value,
      min_sev: metric === "problems" ? "WARNING" : metric === "errors" ? "ERROR" : "" }, Math.max(b, S.lo), Math.min(b + bucketMs, S.hi));
  };
}

// ============================================================ CRITICAL EVENTS
// Map of the system in signal order Edge -> Network -> Backend, showing which hosts / components had
// errors (or went silent) between the header's From and To; the Edge timeline below shows the events.
const CR = { sel: null, res: null, seq: 0 };
const MAP_ORDER = ["edge", "network", "backend"];
const MAP_LABEL = { edge: "Edge", network: "Network", backend: "Backend" };
const MAP_SUB = { edge: "Ana / Int machines", network: "Juniper switches", backend: "BE Kubernetes cluster" };

async function renderCritical() {
  const map = $("#cr-map");
  busy(map, "Looking for critical events…");
  CT.res = null;
  renderCriticalTimeline();     // in parallel with the map
  const seq = ++CR.seq;
  let r;
  try {
    r = await get("/api/critical", { ...rangeParams(), ignore_bit: S.ignoreBit ? "1" : "0",
      warnings: $("#cr-warn").checked ? "1" : "0", hide_noise: S.important ? "1" : "0" });
  } catch (e) { if (seq === CR.seq) showErr(map, e); return; }
  if (seq !== CR.seq) return;
  CR.res = r;
  drawCritical();
}

// ---------------------------------------------------------- critical events timeline + RCA drill-in
// The errors (and restarts / reboots) of the From – To range in time order, repeats collapsed. Clicking a
// line shows what happened upstream of that service 15 min before to 5 min after it (backend/rca.py,
// dependency graph in backend/dependencies.toml) and the earliest new upstream problem: a first RCA.
const CT = { res: null, seq: 0, open: null, dseq: 0 };
const CT_ICON = (x) => x.cat === "cold_start" ? "⏻" : x.kind === "lifecycle" ? "↻" : x.kind === "reboot" ? "⏻" : x.kind === "silent" ? "◌"
  : x.kind === "marker" ? (x.cat === "amqp_up" || x.cat === "recorder" ? "✓" : x.cat === "hardware" ? "⚙" : "⇅")
  : x.sev === "CRITICAL" ? "‼" : x.sev === "ERROR" ? "✖" : x.sev === "WARNING" ? "▲" : "•";
const ctCls = (x) => "ct-" + (x.kind === "silent" ? "silent" : x.sev === "CRITICAL" ? "crit" : x.sev === "ERROR" ? "err" : x.sev === "WARNING" ? "warn" : "info");
const hhmmss = (s) => String(s).slice(11, 19);
// the edge machines' wall-clock time (the zone the loader read their logs in; sent by the server as `tz`)
const _lfmt = {};
const localHms = (s, tz) => {
  if (!tz || !s) return "";
  try {
    _lfmt[tz] ??= new Intl.DateTimeFormat("en-GB", { timeZone: tz, hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
    return _lfmt[tz].format(new Date(T.parse(s)));
  } catch { return ""; }
};
const ROLE_TIP = { hard_break: "hard break: anchors the timeline", cause: "likely underlying cause", stress: "software-layer stress",
  symptom: "symptom of something else", operational: "operational alert", config_debt: "pre-existing config debt", recovery: "recovery",
  error: "error", noise: "noise" };
const catBadge = (x) => x.cat_label ? `<span class="sevtag ct-cat r-${esc(x.role || "error")}" title="${esc(ROLE_TIP[x.role] || "")}">${esc(x.cat_label)}</span>` : "";
// distance of a drill-in line from the clicked service (null: same machine, not upstream)
const hopText = (h) => h === null ? "same machine" : h === 0 ? "this service" : `${h} hop${h > 1 ? "s" : ""} up`;

async function renderCriticalTimeline() {
  const el = $("#cr-tl");
  busy(el, "Building the timeline…");
  const seq = ++CT.seq;
  CT.open = null;
  try {
    CT.res = await get("/api/critical_timeline", { ...rangeParams(), ignore_bit: S.ignoreBit ? "1" : "0",
      warnings: $("#cr-warn").checked ? "1" : "0", hide_noise: S.important ? "1" : "0" });
  } catch (e) { if (seq === CT.seq) showErr(el, e); return; }
  if (seq === CT.seq) drawCriticalTimeline();
}

// [line, its index] for the lines that match the map's selection (layer / host / component chip)
function ctLines() {
  const sel = CR.sel;
  return CT.res.lines.map((x, i) => [x, i]).filter(([x]) => !sel || ((!sel.layer || x.layer === sel.layer) &&
    (!sel.host || x.host === sel.host) && (!sel.component || x.component === sel.component)));
}

function ctRow(x, i, extra = "", cls = "") {
  const tz = CT.res?.tz;
  const until = x.t1 && String(x.t1).slice(0, 19) !== String(x.t0).slice(0, 19)
    ? ` · until ${String(x.t1).slice(0, 10) === String(x.t0).slice(0, 10) ? hhmmss(x.t1) : short(x.t1)}` : "";
  const who = x.service_label || `${x.host} ${x.component}`;
  return `<div class="ct-row ${ctCls(x)} ${x.kind} ${x.role === "hard_break" ? "hard" : ""} ${cls}" data-i="${i}" title="${esc(x.example || x.text)}">
    <span class="ct-t">${hhmmss(x.t0)}</span><span class="ct-tl" title="${esc(tz || "")} local time">${localHms(x.t0, tz)}</span><span class="ct-i">${CT_ICON(x)}</span>
    <span class="ct-who" title="${esc(x.host)} / ${esc(x.component)}">${esc(who)}</span>
    <span class="ct-msg">${catBadge(x)}${esc(x.text)}</span>
    <span class="ct-n">${x.n > 1 ? `×${fmtShort(x.n)}` : ""}${until}${x.parts > 1 ? ` · ${x.parts}-line report` : ""}</span>${extra}</div>`;
}

function drawCriticalTimeline() {
  const el = $("#cr-tl"), r = CT.res;
  if (!r) return;
  const lines = ctLines();
  // important services (important_services.toml: the data path + Int broker / recorder) first, each part in time order
  const part = (ls, title, sub) => {
    if (!ls.length) return "";
    let day = "", h = `<div class="ct-sec"><b>${title}</b> <span class="sub">${sub} · ${fmtN(ls.length)}</span></div>`;
    ls.forEach(([x, i]) => {
      const d = String(x.t0).slice(0, 10);
      if (d !== day) { day = d; h += `<div class="ct-day">${esc(d)}</div>`; }
      h += ctRow(x, i) + (CT.open === i ? `<div class="rca" id="ct-rca"></div>` : "");
    });
    return h;
  };
  const sel = CR.sel, selLabel = sel ? (sel.component ? `${sel.host} / ${sel.component}` : sel.host || MAP_LABEL[sel.layer]) : "";
  const imp = lines.filter(([x]) => x.important), rest = lines.filter(([x]) => !x.important);
  const html = part(imp, "★ Important services", (S.sel?.add?.length || S.sel?.drop?.length ? "the services picked under Hide noise" : "data path fiber → alert, Int broker and recorder") + ", cold starts and AMQP availability") +
    part(rest, "Other edge services", "supervisor, BIT, Telegraf, OTDR, mongod, …");
  el.innerHTML = `<div class="row" style="margin-bottom:6px;align-items:baseline">
      <h2 style="margin:0">Edge timeline</h2>
      ${selLabel ? `<span class="cr-filter">${esc(selLabel)} <button class="link" id="cr-clear" title="Show all">✕</button></span>` : ""}
      <span class="sub">Ana / Int machines · ${fmtN(lines.length)} line${lines.length === 1 ? "" : "s"}${r.total > r.lines.length ? ` (the ${fmtN(r.lines.length)} most important of ${fmtN(r.total)}: zoom in for all)` : ""} ·
        times UTC, then ${esc(r.tz || "local")} local · repeats less than ${r.gap_minutes} min apart are one line · ↻ process stop / restart · ⏻ cold start · ⇅ AMQP availability · categories and hard breaks (<b>bold</b>) as in the pz-log-investigator method ·
        <b>click a line</b> for what happened upstream of it (15 min before – 5 after) and its likely root cause</span></div>` +
    (sel?.silent ? `<div class="sub" style="margin-bottom:8px">◌ <b>${esc(sel.component)}</b> wrote nothing in this window although it logged regularly before it. Open it on the Timeline to see when it stopped.</div>` : "") +
    (lines.length ? `<div class="ct-list">${html}</div>`
      : CR.sel && (CR.sel.layer || CR.res?.hosts.find((h) => h.host === CR.sel.host)?.layer) !== "edge"
        ? `<div class="sub">The timeline covers the edge machines only: select an Ana / Int machine or component.</div>`
        : `<div class="ok" style="color:var(--good-ink)">✓ Nothing in this range${CR.sel ? " for the selection on the map" : ""}.</div>`);
  $("#cr-clear")?.addEventListener("click", () => { CR.sel = null; drawCritical(); });
  if (CT.open != null && $("#ct-rca")) loadRca(r.lines[CT.open]);
}

function onCriticalTimelineClick(e) {
  if (e.target.closest(".rca")) return onRcaClick(e);
  const row = e.target.closest(".ct-row[data-i]");
  if (!row || !CT.res) return;
  const i = +row.dataset.i;
  CT.open = CT.open === i ? null : i;
  drawCriticalTimeline();
}

async function loadRca(x) {
  const el = $("#ct-rca");
  busy(el, "Looking upstream…");
  const seq = ++CT.dseq;
  let d;
  try {
    d = await get("/api/rca", { layer: x.layer, host: x.host, component: x.component, t: x.t0, kind: x.kind,
      tpl: x.kind === "problem" ? x.tpl : "", ignore_bit: S.ignoreBit ? "1" : "0", hide_noise: S.important ? "1" : "0" });
  } catch (e) { if (seq === CT.dseq) showErr(el, e); return; }
  if (seq !== CT.dseq || !$("#ct-rca")) return;
  CT.drill = d;
  const hop = (y) => `<span class="hop ${y.hops == null ? "rel" : y.hops === 0 ? "self" : ""}">${hopText(y.hops ?? null)}</span>`;
  const mark = (y) => (y.is_root ? `<span class="ct-mark root">← likely root cause</span>` : "") + (y.is_anchor_event ? `<span class="ct-mark ev">◀ this event</span>` : "");
  const row = (y, j) => ctRow(y, j, `${hop(y)}${mark(y)}`, `${y.is_root ? "is-root" : ""} ${y.is_anchor_event ? "is-ev" : ""}`);
  const fresh = d.lines.map((y, j) => [y, j]).filter(([y]) => !y.ongoing);
  const bg = d.lines.map((y, j) => [y, j]).filter(([y]) => y.ongoing);
  const chain = d.chain.filter((c) => c.hops > 0);
  el.innerHTML = `<div class="rca-head"><b>Upstream of ${esc(d.anchor_label)}</b>
      <span class="sub">${esc(hhmmss(d.from))} – ${esc(hhmmss(d.to))} UTC (15 min before the line, 5 after) · click a line for its raw logs</span></div>` +
    rcaBox(d) +
    (d.note ? `<div class="rca-note">${esc(d.note)}</div>` : "") +
    (fresh.length ? `<div class="ct-list in">${fresh.map(([y, j]) => row(y, j)).join("")}</div>` : `<div class="sub">No new events on the chain in this window.</div>`) +
    (bg.length ? `<details class="rca-bg"><summary>${bg.length} background message${bg.length > 1 ? "s" : ""}: already logged at a similar rate in the hour before, so not counted as a cause</summary>
        <div class="ct-list in">${bg.map(([y, j]) => row(y, j)).join("")}</div></details>` : "") +
    (chain.length ? `<div class="rca-chain sub"><b>Depends on:</b> ${chain.map((c) => `${esc(c.label)} <span class="hop">${c.hops}</span>`).join(" · ")}
        <span title="backend/dependencies.toml">(from the pz configuration; services this system doesn't run are left out)</span></div>` : "");
}

// the investigator's Phase 4 for the clicked event: Trigger -> Root cause -> Symptoms -> Consequence -> Recovery
function rcaBox(d) {
  const a = d.rca;
  if (!a || !(a.root_brief || a.trigger || a.recovery?.length)) return "";
  const t = (b) => `<span class="rca-t">${esc(hhmmss(b.t))}<span class="rca-lt"> ${esc(localHms(b.t, d.tz))}</span></span>`;
  const hops = (b) => b.hops === undefined || b.hops === 0 ? "" : ` · ${hopText(b.hops)}`;
  const item = (b) => `<div class="rca-item">${t(b)} ${catBadge(b)}<b>${esc(b.label)}</b>${hops(b)}: ${esc(b.text)}</div>`;
  const row = (k, html, cls = "") => html ? `<div class="rca-step ${cls}"><div class="rca-k">${k}</div><div>${html}</div></div>` : "";
  return `<div class="rca-box ${a.weak ? "weak" : ""}">` +
    row("Trigger", a.trigger ? item(a.trigger) + (a.same_as_trigger ? `<span class="sub">also the most likely root cause</span>` : "") : `<span class="sub">nothing new upstream before the event</span>`) +
    row("Root cause", a.root_brief ? item(a.root_brief) + `<span class="sub">strongest evidence upstream (hardware / network share › crash / cold start › error › AMQP stress)${a.weak ? "; only warnings: weak evidence" : ""}. A starting point, not a verdict.</span>` : "", "root") +
    row("Symptoms", a.symptoms.length ? a.symptoms.map(item).join("") + (a.more_symptoms ? `<span class="sub">+${a.more_symptoms} more in the list below</span>` : "") : "") +
    row("Consequence", a.consequence.map(item).join("")) +
    row("Recovery", a.recovery.length ? a.recovery.map(item).join("") : `<span class="sub">no recovery sign within an hour after the event</span>`) +
    row("Other candidates", a.candidates.map(item).join("")) +
    row("Not explained", a.unexplained.length ? `<span class="sub">further upstream than the root cause, so it can't explain them: there may be a second cause</span>` + a.unexplained.map(item).join("") : "", "warn") +
    `</div>`;
}

function onRcaClick(e) {
  const row = e.target.closest(".ct-row[data-i]");
  if (!row || !CT.drill) return;
  e.stopPropagation();
  const y = CT.drill.lines[+row.dataset.i];
  const pad = T.MIN, life = y.kind === "lifecycle";
  openEvents({ layer: y.layer, host: y.host, component: life ? "supervisor" : y.kind === "reboot" ? "" : y.component,
    text: life ? y.component : "", min_sev: y.kind === "problem" ? (y.sev === "WARNING" ? "WARNING" : "ERROR") : "" },
    T.parse(y.t0) - pad, Math.max(T.parse(y.t1 || y.t0), T.parse(y.t0)) + pad);
}

function drawCritical() {
  const r = CR.res, sel = CR.sel, withWarn = r.min_sev === "WARNING";
  $("#cr-sub").textContent = `${T.fmt(T.parse(r.from), false)} → ${T.fmt(T.parse(r.to), false)} UTC: the From – To range at the top of the page (zoom the timeline to change it).`;
  const arrow = `<div class="flow-arrow"><svg viewBox="0 0 40 24" aria-hidden="true"><path d="M3 12h32m-8-7 8 7-8 7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg></div>`;
  const total = (n) => n.critical + n.errors + (withWarn ? n.warnings : 0);
  const cols = MAP_ORDER.filter((l) => S.meta.layers.includes(l)).map((layer) => {
    const hosts = r.hosts.filter((h) => h.layer === layer);
    const nodes = r.nodes.filter((n) => n.layer === layer);
    const silent = r.silent.filter((s) => s.layer === layer);
    const sumOf = (k) => nodes.reduce((s, n) => s + n[k], 0);
    const crit = sumOf("critical"), errs = sumOf("errors"), warns = sumOf("warnings");
    const nComp = nodes.length;
    const logged = hosts.some((h) => h.lines_in_window > 0);
    const summary = !logged ? `<span class="sub">◌ No logs in this window</span>`
      : !nodes.length && !silent.length ? `<span style="color:var(--good-ink)">✓ No critical events</span>`
      : `${crit ? `<b style="color:var(--sev-critical)">${fmtN(crit)} critical</b> · ` : ""}<b>${fmtN(errs)}</b> errors${withWarn ? ` · ${fmtN(warns)} warnings` : ""} in ${nComp} component${nComp === 1 ? "" : "s"}${silent.length ? ` · ${silent.length} silent` : ""}`;

    const hostHtml = hosts.map((h) => {
      const hn = nodes.filter((n) => n.host === h.host), hs = silent.filter((s) => s.host === h.host);
      let inner;
      if (!h.lines_in_window) inner = `<div class="nologs">◌ No logs in this window · last log ${esc(String(h.last_log ?? "never").slice(0, 16))}</div>`;
      else if (!hn.length && !hs.length) inner = `<div class="ok">✓ No critical events</div>`;
      else inner = `<div class="chips">` + hn.map((n) => {
        const on = sel && sel.host === n.host && sel.component === n.component;
        const cls = n.critical ? "crit" : n.errors ? "err" : "warn";
        const icon = n.critical ? "‼" : n.errors ? "✖" : "▲";
        return `<span class="chip ${cls} ${on ? "sel" : ""}" data-host="${esc(n.host)}" data-comp="${esc(n.component)}" title="${esc(n.component)}: ${fmtN(n.critical)} critical, ${fmtN(n.errors)} errors${n.card_errors ? ` (${fmtN(n.card_errors)} of them card LR communication errors)` : ""}${withWarn ? `, ${fmtN(n.warnings)} warnings` : ""} · last at ${esc(String(n.last_seen).slice(0, 16))}">${icon} <span class="cn">${esc(n.component)}</span><span class="cc">${fmtShort(total(n))}</span></span>`;
      }).join("") + hs.map((s) => {
        const on = sel && sel.host === s.host && sel.component === s.component;
        return `<span class="chip silent ${on ? "sel" : ""}" data-host="${esc(s.host)}" data-comp="${esc(s.component)}" data-silent="1" title="${esc(s.component)} logged regularly before this window but wrote nothing during it (last line ${esc(String(s.last_seen).slice(0, 16))})">◌ <span class="cn">${esc(s.component)}</span><span class="cc">silent</span></span>`;
      }).join("") + `</div>`;
      const on = sel && sel.host === h.host && !sel.component;
      return `<div class="host-box ${on ? "sel" : ""}"><div class="hh" data-host="${esc(h.host)}" title="Show only ${esc(h.host)}"><b>${esc(h.host)}</b><span class="hmeta">${h.lines_in_window ? fmtShort(h.lines_in_window) + " lines" : ""}</span></div>${layer === "network" ? bootLine(h.host, T.parse(r.from), T.parse(r.to)) : ""}${inner}</div>`;
    }).join("");

    const on = sel && sel.layer === layer && !sel.host;
    return `<div class="layer-col ${crit ? "state-crit" : ""} ${on ? "sel" : ""}" style="--lc:${LAYER_COLOR[layer]}">
      <div class="lh" data-layer="${layer}" title="Show only the ${MAP_LABEL[layer]} layer"><h3>${MAP_LABEL[layer]}</h3><span class="sub">${MAP_SUB[layer]}</span></div>
      <div class="lsum">${hosts.length ? summary : ""}</div>${hostHtml || `<div class="sub">No ${MAP_LABEL[layer].toLowerCase()} logs were loaded for this system.</div>`}</div>`;
  });
  $("#cr-map").innerHTML = cols.join(arrow);
  drawCriticalTimeline();
}

// a switch's last boot, for the Critical events map
function bootLine(host, from, to) {
  const sw = (S.boots?.switches || []).find((s) => s.host === host);
  if (!sw) return "";
  const all = rebootsOf([host]);
  const inWin = all.filter((x) => x.at >= from && x.at <= to);
  const last = all[all.length - 1];
  if (inWin.length) {
    return `<div class="boot in" title="${esc(inWin.map(rebootText).join("\n"))}">↻ Rebooted ${inWin.length > 1 ? `${inWin.length}× in this window, last ` : ""}${esc(T.fmt(inWin[inWin.length - 1].at, false).slice(5))}${inWin[inWin.length - 1].b.reason ? ` · ${esc(inWin[inWin.length - 1].b.reason)}` : ""}</div>`;
  }
  if (last) return `<div class="boot" title="${esc(rebootText(last))}">↻ Last boot ${esc(T.fmt(last.at, false))}</div>`;
  return `<div class="boot" title="No boot or reboot request in this switch's logs. Its logs only go back to ${esc(String(sw.logs_from).slice(0, 16))} (the log file rotates); 'show system uptime' in the capture gives the exact boot time.">No reboot in its logs since ${esc(String(sw.logs_from).slice(0, 10))}</div>`;
}

function onCriticalMapClick(e) {
  if (!CR.res) return;
  const same = (s) => JSON.stringify(s) === JSON.stringify(CR.sel);
  const chip = e.target.closest(".chip"), hh = e.target.closest(".hh"), lh = e.target.closest(".lh");
  let s = null;
  if (chip) s = { host: chip.dataset.host, component: chip.dataset.comp, ...(chip.dataset.silent ? { silent: true } : {}) };
  else if (hh) s = { host: hh.dataset.host };
  else if (lh) s = { layer: lh.dataset.layer };
  else return;
  CR.sel = same(s) ? null : s;   // clicking the selected item again clears the filter
  drawCritical();
  if (CR.sel) $("#cr-tl").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ============================================================ REPORT
// The problems in the From – To range, each with what it means and what to check (rules: backend/report_rules.toml).
const RP = { res: null, seq: 0 };
const LEVEL = {
  critical: { icon: "‼", label: "Critical", head: "Critical: look at these first" },
  warning: { icon: "▲", label: "Warning", head: "Warnings: something is wrong or degraded" },
  info: { icon: "ℹ", label: "Info", head: "Worth knowing: usually not a problem on its own" },
};
const VERDICT = {
  problems: { icon: "‼", cls: "crit", text: "Problems found" },
  attention: { icon: "▲", cls: "warn", text: "Needs attention" },
  healthy: { icon: "✓", cls: "ok", text: "Looks healthy" },
};
const short = (s) => (s ? String(s).slice(5, 16) : "");          // "11-19 06:00"

async function renderReport() {
  const body = $("#rp-body");
  busy(body, "Building the report… (a few seconds for a week of logs)");
  const seq = ++RP.seq;
  let r;
  try { r = await get("/api/report", { ...rangeParams(), ignore_bit: S.ignoreBit ? "1" : "0" }); } catch (e) { if (seq === RP.seq) showErr(body, e); return; }
  if (seq !== RP.seq) return;
  RP.res = r;
  drawReport();
}

function drawReport() {
  const r = RP.res, t = r.totals, v = VERDICT[r.verdict];
  $("#rp-sub").textContent = `${r.from.slice(0, 16)} → ${r.to.slice(0, 16)} UTC (${r.duration}): the From – To range at the top of the page. Zoom the timeline to change it. Edge: ★ the services picked under Hide noise only.${r.important ? " Switches: failed SSH logins left out." : ""}`;
  const byLevel = (lv) => r.findings.filter((f) => f.level === lv);
  const nCrit = byLevel("critical").length, nWarn = byLevel("warning").length;

  // trend against the same length of time just before the range
  // (only when that earlier period has a comparable amount of logs; otherwise the comparison says nothing)
  let trend = "";
  if (r.prev.covered && t.prev_lines >= 0.5 * t.lines && t.prev_lines <= 2 * t.lines) {
    const a = t.errors, b = t.prev_errors;
    const ratio = b ? a / b : null;
    trend = !b ? (a ? `no errors in the ${esc(r.duration)} before` : "")
      : ratio > 1.5 ? `<b class="up">${ratio >= 10 ? Math.round(ratio) : ratio.toFixed(1)}× more</b> than the ${esc(r.duration)} before`
      : ratio < 0.67 ? `<b class="down">${(1 / ratio).toFixed(1)}× fewer</b> than the ${esc(r.duration)} before`
      : `about the same as the ${esc(r.duration)} before`;
  }

  const layers = r.layers.map((l) => {
    const st = !l.present ? { cls: "none", icon: "◌", text: "No logs loaded" }
      : !l.lines ? { cls: "none", icon: "◌", text: "No logs in this range" }
      : l.worst === "critical" ? { cls: "crit", icon: "‼", text: "Critical findings" }
      : l.worst === "warning" ? { cls: "warn", icon: "▲", text: "Warnings" }
      : { cls: "ok", icon: "✓", text: "No problems found" };
    return `<div class="rp-layer ${st.cls}" style="--lc:${LAYER_COLOR[l.layer]}">
      <div class="rl-name">${MAP_LABEL[l.layer]}</div>
      <div class="rl-state">${st.icon} ${st.text}</div>
      <div class="sub">${l.present && l.lines ? `${fmtShort(l.lines)} lines · ${fmtShort(l.errors)} errors · ${fmtShort(l.warnings)} warnings` : "&nbsp;"}</div></div>`;
  }).join("");

  const head = `<div class="card rp-head">
      <div class="rp-verdict ${v.cls}"><span class="vi">${v.icon}</span><div><div class="vt">${v.text}</div>
        <div class="sub">${nCrit ? `${nCrit} critical finding${nCrit > 1 ? "s" : ""}` : "No critical findings"} · ${nWarn} warning${nWarn === 1 ? "" : "s"}</div></div></div>
      <div class="rp-nums">
        <div><b>${fmtN(t.errors)}</b><span class="sub">error lines${trend ? ` · ${trend}` : ""}</span></div>
        <div><b>${fmtN(t.warnings)}</b><span class="sub">warning lines</span></div>
        ${t.noise ? `<div><b>${fmtN(t.noise)}</b><span class="sub">known-noise lines left out</span></div>` : ""}
        ${r.ignore_bit && t.bit ? `<div><b>${fmtN(t.bit)}</b><span class="sub">BIT warning / error lines left out</span></div>` : ""}
      </div>
      <div class="rp-layers">${layers}</div>
    </div>`;

  // critical findings go into the section of their (first) layer; warnings stay together below
  const critOf = (lay) => byLevel("critical").filter((f) => (f.layers?.[0] || "edge") === lay);
  const layerSecs = r.layers.filter((l) => l.present).map((l) => layerSection(l.layer, r.sections?.[l.layer], critOf(l.layer))).join("");

  const warns = byLevel("warning");
  const unexpW = r.unexplained_warnings.length ? `<details class="fold card"><summary><b>Warnings without a known explanation</b> <span class="sub">(${fmtN(r.unexplained_warnings_total)} lines)</span></summary>
    ${unexplainedTable(r.unexplained_warnings, "uw")}</details>` : "";
  const warnSec = warns.length || unexpW ? `<h3 class="rp-h warning">${LEVEL.warning.icon} ${LEVEL.warning.head} <span class="sub">(${warns.length})</span></h3>` +
    warns.map((f) => findingHtml(f, false)).join("") + unexpW : "";

  const info = byLevel("info");
  const infoSec = info.length ? `<details class="rp-sec rp-noexport"><summary class="rp-h info">${LEVEL.info.icon} ${LEVEL.info.head} <span class="sub">(${info.length})</span></summary>${info.map((f) => findingHtml(f, false)).join("")}</details>` : "";

  const harmless = r.harmless.length ? `<details class="fold card rp-noexport"><summary><b>Known harmless messages, not counted as findings</b> <span class="sub">(${fmtN(r.harmless.reduce((s, h) => s + h.n, 0))} lines)</span></summary>
    <table class="rp-mini">${r.harmless.map((h) => `<tr><td class="n">${fmtN(h.n)}</td><td><b>${esc(h.title)}</b><div class="sub">${esc(h.meaning)}</div></td></tr>`).join("")}</table></details>` : "";

  $("#rp-body").innerHTML = head + bitSection(r) + layerSecs + warnSec + infoSec + harmless +
    `<div class="sub rp-noexport" style="margin:12px 0 4px">${r.rules} rules from <code>backend/${esc(r.rules_file)}</code> · ${r.cached ? "from cache" : `built in ${(r.elapsed_ms / 1000).toFixed(1)} s`}</div>`;
  $("#rp-expand").textContent = "Expand all";
}

// BIT over the report's range, per machine (Int / Ana) and for the whole edge
function bitSection(r) {
  const b = r.bit;
  if (!b) return "";
  const rows = [...b.machines, ...(b.edge ? [b.edge] : [])];
  const tr = (m) => `<tr${m.who === "Edge" ? ' class="tot"' : ""}><td><b>${esc(m.who === "Edge" ? "Edge (Int or Ana red)" : m.who)}</b><div class="sub">${esc(m.hosts.join(", "))}</div></td>
    <td class="n">${fmtN(m.bad)}<div class="sub">of ${fmtN(m.checks)}</div></td>
    <td class="n">${m.red_minutes ? `<b style="color:var(--sev-critical)">${esc(m.red)}</b>` : "0"}<div class="sub">${m.red_pct}% of ${esc(fmtDurMin(m.minutes))} with BIT results</div></td>
    <td class="n">${fmtN(m.stretches)}</td>
    <td>${m.longest ? `<b>${esc(m.longest.duration)}</b><div class="sub">${esc(short(m.longest.from))} → ${esc(short(m.longest.to))}</div>` : "—"}</td>
    <td>${m.codes.slice(0, 5).map((c) => `<span class="tag" title="reported in ${fmtN(c.minutes)} minutes">${esc(bitCode(c.code))}</span>`).join(" ") || "—"}</td></tr>`;
  const red = rows.some((m) => m.red_minutes);
  return `<h3 class="rp-h ${red ? "critical" : ""}">BIT <span class="sub">built-in test of the edge machines (bit_status, a verdict about every 10 s) · red = a verdict with errors, as on the timeline's BIT strip</span></h3>
    <div class="card"><table class="rp-mini rp-bit"><thead><tr><th>Machine</th><th class="n">Verdicts with errors</th><th class="n">Time red</th><th class="n">Red stretches</th><th>Longest red stretch</th><th>Error codes (most minutes first)</th></tr></thead>
    <tbody>${rows.map(tr).join("")}</tbody></table>
    <div class="sub" style="margin-top:6px">A red stretch goes on over gaps of up to ${b.gap_minutes} min without a BIT result; an OK verdict ends it.</div></div>`;
}
const fmtDurMin = (m) => T.dur(m * T.MIN);

const SEC_TITLE = { edge: "Edge", network: "Switches", backend: "BE" };
const SEC_SUB = { edge: "★ the services picked under Hide noise (default: the data path fiber → alert, the Int broker and recorder; important_services.toml)",
  network: "Juniper switches", backend: "BE Kubernetes cluster" };
// one layer of the report: how many critical / error lines, per service, the critical findings, the messages
function layerSection(lay, s, crit) {
  if (!s) return "";
  const tot = s.critical + s.errors;
  const count = `${s.critical ? `<b style="color:var(--sev-critical)">${fmtN(s.critical)} critical</b> · ` : `0 critical · `}<b>${fmtN(s.errors)}</b> error${s.errors === 1 ? "" : "s"}`;
  const svc = s.services.length ? `<table class="rp-mini click" data-svc="${lay}"><thead><tr><th>${lay === "edge" ? "Service" : lay === "network" ? "Switch" : "Component"}</th><th class="n">Critical</th><th class="n">Errors</th><th class="n">Share</th><th>First → last</th></tr></thead><tbody>` +
    s.services.map((x, i) => `<tr data-i="${i}" title="Show these lines"><td>${esc(lay === "network" ? x.host : x.component)}<div class="sub">${esc(lay === "network" ? x.component : x.host)}</div></td>
      <td class="n">${x.critical ? `<b style="color:var(--sev-critical)">${fmtN(x.critical)}</b>` : "0"}</td>
      <td class="n">${fmtN(x.errors)}${x.card_errors ? `<div class="sub">${fmtN(x.card_errors)} card LR comm.</div>` : ""}</td>
      <td class="n">${tot ? Math.round((100 * (x.critical + x.errors)) / tot) : 0}%</td>
      <td class="nowrap">${esc(short(x.first))}${short(x.first) !== short(x.last) ? ` → ${esc(short(x.last))}` : ""}</td></tr>`).join("") + `</tbody></table>` : "";
  const msgs = s.messages.length ? `<details class="fold" ${lay === "edge" ? "open" : ""}><summary><b>Critical and error messages</b> <span class="sub">(${fmtN(s.message_kinds)} kinds${s.message_kinds > s.messages.length ? `, the ${s.messages.length} largest shown` : ""}; grouped by shape, numbers and IDs masked; click one for its lines)</span></summary>
    <table class="rp-mini click" data-msg="${lay}"><thead><tr><th class="n">Lines</th><th>Where</th><th>When</th><th>Message</th></tr></thead><tbody>` +
    s.messages.map((x, i) => `<tr data-i="${i}" title="Show these lines"><td class="n">${fmtN(x.n)}<div class="sub" style="color:${x.sev === "CRITICAL" ? "var(--sev-critical)" : "inherit"}">${esc(x.sev)}</div></td><td>${esc(x.host)}<div class="sub">${esc(x.component)}</div></td>
      <td class="nowrap">${esc(short(x.first))}${short(x.first) !== short(x.last) ? `<div class="sub">→ ${esc(short(x.last))}</div>` : ""}</td><td class="ex">${esc(x.example)}${x.parts > 1 ? `<div class="sub">one ${x.parts}-line report</div>` : ""}</td></tr>`).join("") + `</tbody></table></details>` : "";
  return `<h3 class="rp-h ${s.critical || crit.length ? "critical" : ""}">${SEC_TITLE[lay]} <span class="rp-count">${count}</span> <span class="sub">${SEC_SUB[lay]}</span></h3>
    <div class="card rp-layer-sec" style="--lc:${LAYER_COLOR[lay]}">${tot ? `<div class="sub" style="margin-bottom:2px">${count} in ${s.services.length} ${lay === "network" ? "switch" : "service"}${s.services.length === 1 ? "" : lay === "network" ? "es" : "s"} · a multi-line report (RabbitMQ crash report, exception dump) counts once</div>${svc}${msgs}`
      : `<div class="ok" style="color:var(--good-ink)">✓ No critical or error lines in this range.</div>`}
    ${crit.length ? `<div class="rp-h critical" style="margin:14px 0 6px;font-size:13px">${LEVEL.critical.icon} Critical findings <span class="sub">(${crit.length})</span></div>${crit.map((f) => findingHtml(f, true)).join("")}` : ""}</div>`;
}

function findingHtml(f, open) {
  const lv = LEVEL[f.level];
  const where = [...f.hosts.slice(0, 6), ...(f.hosts.length > 6 ? [`+${f.hosts.length - 6} more`] : [])];
  const comps = f.components.slice(0, 8);
  const when = f.first ? (short(f.first) === short(f.last) ? short(f.first) : `${short(f.first)} → ${short(f.last)}`) : "";
  const count = f.kind === "rule" ? `${fmtN(f.n)} line${f.n === 1 ? "" : "s"}` : "";
  const actions = [];
  if (f.events) actions.push(`<button class="btn" data-act="events" data-key="${f.key}">Show events</button>`);
  if (f.first) actions.push(`<button class="btn" data-act="timeline" data-key="${f.key}">Show on timeline</button>`);
  return `<details class="finding ${f.level}" ${open ? "open" : ""} data-key="${f.key}">
    <summary>
      <span class="lv ${f.level}">${lv.icon} ${lv.label}</span>
      <span class="ft">${esc(f.title)}</span>
      <span class="fm sub">${[count, when].filter(Boolean).map(esc).join(" · ")}</span>
      <span class="fw">${where.map((h) => `<span class="tag">${esc(h)}</span>`).join("")}${comps.map((c) => `<span class="tag comp">${esc(c)}</span>`).join("")}${f.components.length > 8 ? `<span class="tag comp">+${f.components.length - 8}</span>` : ""}</span>
    </summary>
    <div class="fb">
      <div class="fx"><div class="fl">What it means</div><div>${esc(f.meaning)}</div></div>
      <div class="fx sugg"><div class="fl">Suggestion</div><div>${esc(f.suggestion)}</div></div>
      ${findingDetail(f)}
      ${actions.length ? `<div class="row" style="gap:6px;margin-top:10px">${actions.join("")}</div>` : ""}
    </div></details>`;
}

function findingDetail(f) {
  if (f.variants?.length) {
    return `<table class="rp-mini"><thead><tr><th class="n">Lines</th><th>Where</th><th>When</th><th>Example</th></tr></thead><tbody>` +
      f.variants.map((x) => `<tr><td class="n">${fmtN(x.n)}</td><td>${esc(x.host)}<div class="sub">${esc(x.component)} · ${esc(x.sev)}</div></td>
        <td class="nowrap">${esc(short(x.first))}${short(x.first) !== short(x.last) ? `<div class="sub">→ ${esc(short(x.last))}</div>` : ""}</td><td class="ex">${esc(x.example)}</td></tr>`).join("") +
      `</tbody></table>${f.more_variants ? `<div class="sub">…and ${f.more_variants} more kinds of message.</div>` : ""}`;
  }
  if (f.gaps?.length) {
    return `<table class="rp-mini"><thead><tr><th>No logs from</th><th>to</th><th>Duration</th>${f.gaps[0].hosts ? "<th>Machines</th>" : ""}</tr></thead><tbody>` +
      f.gaps.map((g) => `<tr><td class="nowrap">${esc(g.from.slice(0, 16))}</td><td class="nowrap">${esc(g.to.slice(0, 16))}</td><td>${esc(g.duration)}</td>${g.hosts ? `<td>${esc(g.hosts.join(", "))}</td>` : ""}</tr>`).join("") + `</tbody></table>`;
  }
  if (f.silent?.length) {
    return `<table class="rp-mini"><thead><tr><th>Machine</th><th>Component</th><th>Last line before the range</th></tr></thead><tbody>` +
      f.silent.map((s) => `<tr><td>${esc(s.host)}</td><td>${esc(s.component)}</td><td class="nowrap">${esc(String(s.last).slice(0, 16))}</td></tr>`).join("") + `</tbody></table>`;
  }
  if (f.parts?.length) {
    return `<table class="rp-mini"><thead><tr><th>Layer</th><th>From</th><th>to</th><th class="n">Errors</th><th>Wrote the most</th></tr></thead><tbody>` +
      f.parts.map((p) => `<tr><td>${esc(MAP_LABEL[p.layer])}</td><td class="nowrap">${esc(short(p.from))}</td><td class="nowrap">${esc(short(p.to))}</td><td class="n">${fmtN(p.n)}</td>
        <td>${p.top.map((x) => `${esc(x.host)} / <b>${esc(x.component)}</b> ${fmtShort(x.n)}`).join("<br>")}</td></tr>`).join("") + `</tbody></table>`;
  }
  if (f.reboots?.length) {
    return `<table class="rp-mini"><thead><tr><th>Switch</th><th>Booted</th><th>Reason</th><th>Requested</th><th>Seen in</th></tr></thead><tbody>` +
      f.reboots.map((x) => `<tr><td>${esc(x.host)}</td><td class="nowrap">${esc(String(x.t).slice(0, 19))}</td><td>${esc(x.reason || "—")}</td>` +
        `<td>${x.requested_at ? `${esc(String(x.requested_at).slice(0, 19))}<div class="sub">${esc(x.requested || "")}</div>` : "—"}</td><td class="sub">${esc(x.how)}</td></tr>`).join("") +
      `</tbody></table>`;
  }
  if (f.coverage?.length) {
    return `<table class="rp-mini"><thead><tr><th>Machine</th><th>Its logs cover</th></tr></thead><tbody>` +
      f.coverage.map((c) => `<tr><td>${esc(c.host)} <span class="sub">${esc(c.layer)}</span></td><td>${esc(c.from.slice(0, 16))} → ${esc(c.to.slice(0, 16))}</td></tr>`).join("") + `</tbody></table>`;
  }
  return "";
}

function unexplainedTable(rows, id) {
  return `<table class="rp-mini click" data-ux="${id}"><thead><tr><th class="n">Lines</th><th>Where</th><th>When</th><th>Message</th></tr></thead><tbody>` +
    rows.map((x, i) => `<tr data-i="${i}" title="Show these lines"><td class="n">${fmtN(x.n)}</td><td>${esc(x.host)}<div class="sub">${esc(x.component)}</div></td>
      <td class="nowrap">${esc(short(x.first))}${short(x.first) !== short(x.last) ? `<div class="sub">→ ${esc(short(x.last))}</div>` : ""}</td><td class="ex">${esc(x.example)}</td></tr>`).join("") + `</tbody></table>`;
}

// text for the Events "Message contains" filter: the start of the message, up to the first number or id
function textFilterOf(msg) {
  const s = String(msg || "").split("\n")[0].trim();
  const cut = s.search(/[0-9<'"(\[{]/);
  const t = (cut < 0 ? s : s.slice(0, cut)).trim();
  return t.length >= 12 ? t.slice(0, 80) : "";
}

function onReportClick(e) {
  const r = RP.res;
  if (!r) return;
  const btn = e.target.closest("button[data-act]");
  if (btn) {
    const f = r.findings.find((x) => x.key === btn.dataset.key);
    if (btn.dataset.act === "events") {
      // no search text in the rule: use the start the message variants have in common
      let text = f.events.text;
      if (!text && f.variants?.length) {
        const ts = f.variants.map((x) => textFilterOf(x.example));
        let p = ts[0] || "";
        for (const s of ts) while (p && !s.startsWith(p)) p = p.slice(0, -1);
        text = p.trim().length >= 12 ? p.trim() : "";
      }
      return openEvents({ ...f.events, text }, S.from, S.to);
    }
    const z = f.zoom || { from: f.first, to: f.last };
    let a = T.parse(z.from), b = T.parse(z.to);
    const pad = Math.max(5 * T.MIN, (b - a) * 0.1);
    setRange(a - pad, b + pad, { render: false });
    return showTab("timeline");
  }
  const mt = e.target.closest("table[data-msg] tr[data-i], table[data-svc] tr[data-i]");
  if (mt) {
    const t = mt.closest("table"), lay = t.dataset.msg || t.dataset.svc, sec = r.sections[lay];
    if (t.dataset.msg) {
      const x = sec.messages[+mt.dataset.i];
      return openEvents({ layer: lay, host: x.host, component: x.component, min_sev: x.sev, text: textFilterOf(x.example) }, S.from, S.to);
    }
    const x = sec.services[+mt.dataset.i];
    return openEvents({ layer: lay, host: x.host, component: x.component, min_sev: x.card_errors ? "" : "ERROR", text: x.card_errors && !(x.errors - x.card_errors) ? "LR COMMUNICATION ERROR" : "" }, S.from, S.to);
  }
  const tr = e.target.closest("table[data-ux] tr[data-i]");
  if (tr) {
    const list = tr.closest("table").dataset.ux === "ux" ? r.unexplained : r.unexplained_warnings;
    const x = list[+tr.dataset.i];
    openEvents({ layer: x.layer, host: x.host, component: x.component, min_sev: x.sev, text: textFilterOf(x.example) }, S.from, S.to);
  }
}

function reportText() {
  const r = RP.res;
  const L = [];
  L.push(`Catalogger report: system ${r.system}`);
  L.push(`Range: ${r.from.slice(0, 16)} -> ${r.to.slice(0, 16)} UTC (${r.duration})`);
  if (r.ignore_bit) L.push("BIT checks left out.");
  if (r.important) L.push("Important edge services only.");
  L.push(`Verdict: ${VERDICT[r.verdict].text}. ${fmtN(r.totals.errors)} error lines, ${fmtN(r.totals.warnings)} warning lines.`);
  L.push("Layers: " + r.layers.filter((l) => l.present).map((l) => `${MAP_LABEL[l.layer]} ${l.lines ? (l.worst || "ok") : "no logs"}`).join(", "));
  if (r.bit) {
    L.push("", "== BIT");
    for (const m of [...r.bit.machines, ...(r.bit.edge ? [r.bit.edge] : [])]) {
      L.push(`${m.who === "Edge" ? "Edge (Int or Ana red)" : m.who}: ${fmtN(m.bad)} of ${fmtN(m.checks)} verdicts with errors, red ${m.red} (${m.red_pct}%) in ${m.stretches} stretch${m.stretches === 1 ? "" : "es"}` +
        (m.longest ? `, longest ${m.longest.duration} (${short(m.longest.from)} -> ${short(m.longest.to)})` : "") +
        (m.codes.length ? `, codes ${m.codes.slice(0, 5).map((c) => c.code).join(", ")}` : ""));
    }
  }
  for (const l of r.layers.filter((x) => x.present)) {
    const s = r.sections?.[l.layer];
    if (!s) continue;
    L.push("", `== ${SEC_TITLE[l.layer].toUpperCase()}${l.layer === "edge" ? " (important services)" : ""}: ${fmtN(s.critical)} critical, ${fmtN(s.errors)} errors`);
    s.services.slice(0, 10).forEach((x) => L.push(`- ${x.host} / ${x.component}: ${fmtN(x.critical)} critical, ${fmtN(x.errors)} errors`));
  }
  for (const lv of ["critical", "warning", "info"]) {
    const fs = r.findings.filter((f) => f.level === lv);
    if (!fs.length) continue;
    L.push("", `== ${LEVEL[lv].label.toUpperCase()} (${fs.length})`);
    fs.forEach((f, i) => {
      const when = f.first ? ` [${short(f.first)}${short(f.last) !== short(f.first) ? " -> " + short(f.last) : ""}]` : "";
      L.push(`${i + 1}. ${f.title}${f.kind === "rule" ? ` (${fmtN(f.n)} lines)` : ""}${when}`);
      if (f.hosts.length) L.push(`   Where: ${f.hosts.join(", ")}${f.components.length ? " / " + f.components.slice(0, 8).join(", ") : ""}`);
      L.push(`   Means: ${f.meaning}`);
      L.push(`   Check: ${f.suggestion}`);
    });
  }
  return L.join("\n");
}

async function copyReport() {
  if (!RP.res) return;
  const txt = reportText(), b = $("#rp-copy");
  try { await navigator.clipboard.writeText(txt); }
  catch {                                    // clipboard API needs https or localhost: fall back to a hidden textarea
    const ta = document.createElement("textarea");
    ta.value = txt; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove();
  }
  b.textContent = "Copied ✓";
  setTimeout(() => { b.textContent = "Copy as text"; }, 1500);
}

// The main Timeline tab's chart (its current grouping and filters) for the report's range, as static HTML /
// SVG for the exported file. Drawn off screen when the Timeline tab isn't the one showing.
async function timelineSnapshot() {
  const view = $("#v-timeline"), style = view.getAttribute("style");
  view.setAttribute("style", `display:block;position:absolute;left:-20000px;top:0;width:${Math.max(900, Math.min(1200, $("#rp-body").clientWidth || 1150))}px`);
  try {
    await renderTimeline();
    view.dataset.loaded = "1";
    S.dirty.delete("timeline");
    const b = $("#tl-body").cloneNode(true);
    if (!$(".lanes", b)) return "";
    $$(".brush, .hoverline", b).forEach((x) => x.remove());
    $$("[title]", b).forEach((x) => x.removeAttribute("title"));
    return `<div class="legend">${$("#tl-legend").innerHTML}</div><div style="margin-top:10px">${b.innerHTML}</div>`;
  } catch { return ""; }
  finally { style == null ? view.removeAttribute("style") : view.setAttribute("style", style); }
}

// Save the report as one self-contained .html file: the page's stylesheet inlined, every finding open,
// and the buttons that only work inside the app taken out.
async function exportReport() {
  const r = RP.res, b = $("#rp-export");
  if (!r) return;
  b.disabled = true;
  try {
    let css = "";
    try { css = await (await fetch("style.css")).text(); } catch { /* the file still opens, just unstyled */ }
    const body = $("#rp-body").cloneNode(true);
    body.removeAttribute("id");
    // short version: drop "Worth knowing", the known harmless messages and the rules footer
    $$(".rp-noexport", body).forEach((x) => x.parentNode.removeChild(x));
    if (!r.findings.some((f) => f.level === "critical" || f.level === "warning") && r.findings.length) {
      const ok = document.createElement("div");
      ok.className = "card";
      ok.innerHTML = `<div class="ok">✓ No critical findings or warnings in this range.</div>`;
      body.appendChild(ok);
    }
    // critical findings open; warnings show only their one-line summary until clicked
    $$("details.finding", body).forEach((d) => (d.classList.contains("critical") ? d.setAttribute("open", "") : d.removeAttribute("open")));
    $$("button", body).forEach((x) => x.parentNode.removeChild(x));
    $$(".row", body).forEach((x) => { if (!x.children.length) x.parentNode.removeChild(x); });
    $$("table.click", body).forEach((t) => t.classList.remove("click"));
    $$("[title]", body).forEach((x) => x.removeAttribute("title"));

    const snap = await timelineSnapshot();
    const name = S.systems.find((x) => String(x.system) === String(S.system))?.settings?.name || "";
    const opts = [r.ignore_bit && "BIT checks left out", r.important && "Hide noise on (picked edge services only)"].filter(Boolean).join(" · ");
    const title = `Catalogger report: system ${r.system}${name ? ` (${name})` : ""}`;
    const html = `<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${esc(title)}</title>
<style>
${css.replace(/<\/style/gi, "<\\/style")}
/* exported file: plain background, no app chrome */
:root[data-theme="dark"] body, body { background: var(--page); height: auto; }
.rp-export { max-width: 1200px; margin: 0 auto; padding: 20px 16px 40px; }
.rp-export > header { margin-bottom: 14px; }
.rp-export h1 { margin: 0 0 4px; font-size: 20px; }
</style>
</head>
<body>
<div class="rp-export">
<header>
  <h1>${esc(title)}</h1>
  <div class="sub">${esc(r.from.slice(0, 16))} → ${esc(r.to.slice(0, 16))} UTC (${esc(r.duration)})${opts ? ` · ${esc(opts)}` : ""}</div>
  <div class="sub">Exported ${esc(new Date().toISOString().slice(0, 16).replace("T", " "))} UTC</div>
</header>
${body.firstElementChild?.outerHTML || ""}
${snap ? `<h3 class="rp-h">Timeline</h3><div class="card rp-snap">${snap}</div>` : ""}
${[...body.children].slice(1).map((x) => x.outerHTML).join("\n")}
</div>
</body>
</html>
`;
    const stamp = (s) => s.slice(0, 16).replace(/[-: T]/g, "");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([html], { type: "text/html;charset=utf-8" }));
    a.download = `catalogger-report-${r.system}-${stamp(r.from)}-${stamp(r.to)}.html`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    b.textContent = "Exported ✓";
    setTimeout(() => { b.textContent = "Export HTML"; }, 1500);
  } finally { b.disabled = false; }
}

// ============================================================ EVENTS
const EV = { offset: 0, res: null };

function openEvents(f, from, to) {
  $("#ev-layer").value = f.layer || "";
  fillHosts($("#ev-host"), f.layer);
  $("#ev-host").value = f.host || "";
  fillSelect($("#ev-component"), compsOf(f.host, f.layer));
  $("#ev-component").value = f.component || "";
  $("#ev-sev").value = f.min_sev || "";
  $("#ev-text").value = f.text || "";
  setRange(from, to, { render: false });
  showTab("events");
}

async function loadEvents(more) {
  const body = $("#ev-body");
  if (!more) { EV.offset = 0; busy(body); }
  const params = {
    ...rangeParams(), layer: $("#ev-layer").value, host: $("#ev-host").value, component: $("#ev-component").value,
    min_sev: $("#ev-sev").value, text: $("#ev-text").value, order: $("#ev-order").value, limit: 300, offset: EV.offset,
    hide_noise: S.important ? "1" : "0",
  };
  const seq = (EV.seq = (EV.seq || 0) + 1);   // filters can change faster than queries return: keep the latest
  let r;
  try { r = await get("/api/events", params); } catch (e) { if (seq === EV.seq) showErr(body, e); return; }
  if (seq !== EV.seq) return;
  if (more && EV.res) { EV.res.rows.push(...r.rows); EV.res.more = r.more; } else EV.res = r;
  EV.offset = EV.res.rows.length;
  const show = ["t", "layer", "host", "component", "sev", "message"];
  const idx = show.map((c) => EV.res.columns.indexOf(c));
  const view = { columns: show, types: idx.map((i) => EV.res.types[i]), rows: EV.res.rows.map((row) => idx.map((i) => row[i])) };
  body.innerHTML = `<div class="row" style="margin-bottom:6px"><span class="sub">${fmtN(EV.res.rows.length)} lines${EV.res.more ? " (more available)" : ""} · ${r.elapsed_ms} ms</span></div><div class="tbl"></div>` +
    (EV.res.more ? `<div style="margin-top:8px"><button class="btn" id="ev-more">Load more</button></div>` : "");
  const full = EV.res;
  renderTable($(".tbl", body), view, {
    onRow: (row) => {
      const i = view.rows.findIndex((x) => x[0] === row.t && x[5] === row.message);
      const rec = Object.fromEntries(full.columns.map((c, j) => [c, full.rows[i][j]]));
      openContext(rec);
    },
  });
  $("#ev-more")?.addEventListener("click", () => loadEvents(true));
}

async function openContext(rec) {
  const d = $("#drawer"), b = $("#dr-body");
  d.classList.add("open");
  $("#dr-title").textContent = `${rec.host} · ${rec.file}`;
  busy(b);
  try {
    const r = await get("/api/context", { host: rec.host, file: rec.file, line_no: rec.line_no, t: rec.t, n: 40 });
    b.innerHTML = `<div class="sub" style="margin-bottom:8px">Lines around line ${fmtN(rec.line_no)} of <code>${esc(rec.file)}</code>. Logged at ${esc(rec.ts_logged || "")} ${esc(rec.ts_logged_tz || "")}; shown in UTC with clock correction.</div><div class="tbl"></div>`;
    const li = r.columns.indexOf("line_no");
    renderTable($(".tbl", b), r, { highlight: (row) => row[li] === rec.line_no });
    $("tr.hl", b)?.scrollIntoView({ block: "center" });
  } catch (e) { showErr(b, e); }
}

// ============================================================ QUERIES
async function renderQueries() {
  const list = $("#q-list");
  if (!S.catalog) {
    busy(list);
    try { S.catalog = (await get("/api/catalog")).queries; } catch (e) { return showErr(list, e); }
  }
  const cats = [...new Set(S.catalog.map((q) => q.category))];
  list.innerHTML = cats.map((c) => `<div class="cat">${esc(c)}</div>` + S.catalog.filter((q) => q.category === c)
    .map((q) => `<button data-q="${q.id}" class="${q.id === S.qid ? "active" : ""}">${esc(q.title)}</button>`).join("")).join("");
  list.onclick = (e) => { const b = e.target.closest("button[data-q]"); if (b) selectQuery(b.dataset.q); };
  if (S.qid) selectQuery(S.qid);
}

function paramInput(p, value) {
  const id = `qp-${p.name}`;
  const v = value ?? (p.name === "from" ? T.input(S.from) : p.name === "to" ? T.input(S.to) : p.type === "datetime" && p.default ? p.default : p.default ?? "");
  let input;
  switch (p.type) {
    case "datetime": input = `<input id="${id}" type="datetime-local" step="1" value="${esc(String(v).replace(" ", "T"))}">`; break;
    case "int": input = `<input id="${id}" type="number" value="${esc(v)}">`; break;
    case "bool": return `<label class="f check" style="flex-direction:row;align-items:center;padding-top:16px"><input id="${id}" type="checkbox" ${v === true || v === "true" ? "checked" : ""}> ${esc(p.label)}${p.help ? ` <small class="sub" title="${esc(p.help)}">ⓘ</small>` : ""}</label>`;
    case "layer": input = `<select id="${id}"><option value="">All</option>${S.meta.layers.map((l) => `<option value="${l}" ${l === v ? "selected" : ""}>${esc(LAYER_LABEL[l])}</option>`).join("")}</select>`; break;
    case "host": input = `<select id="${id}"><option value="">${p.required ? "Pick a host…" : "All"}</option>${hostsOf().map((c) => `<option value="${esc(c.host)}" ${c.host === v ? "selected" : ""}>${esc(c.host)} (${c.layer})</option>`).join("")}</select>`; break;
    case "component": input = `<select id="${id}"><option value="">${p.required ? "Pick a component…" : "All"}</option>${compsOf().map((c) => `<option ${c === v ? "selected" : ""}>${esc(c)}</option>`).join("")}</select>`; break;
    case "severity": input = `<select id="${id}"><option value="">Any</option>${SEVS.map((s) => `<option value="${s}" ${s === v ? "selected" : ""}>${s} and worse</option>`).join("")}</select>`; break;
    case "choice": input = `<select id="${id}">${p.choices.map((c) => `<option value="${esc(c)}" ${c === v ? "selected" : ""}>${esc(c || "All")}</option>`).join("")}</select>`; break;
    default: input = `<input id="${id}" value="${esc(v)}">`;
  }
  return `<label class="f"><span class="${p.required ? "req" : ""}">${esc(p.label)}</span>${input}${p.help ? `<small>${esc(p.help)}</small>` : ""}</label>`;
}

function selectQuery(id) {
  const q = S.catalog.find((x) => x.id === id);
  if (!q) return;
  S.qid = id; writeHash();
  $$("#q-list button").forEach((b) => b.classList.toggle("active", b.dataset.q === id));
  const saved = S.qparams[id] || {};
  $("#q-panel").innerHTML = `<h2>${esc(q.title)}</h2><div class="sub">${esc(q.description)}</div>
    <div class="q-form">${q.params.map((p) => paramInput(p, saved[p.name])).join("") || `<div class="sub">No options.</div>`}</div>
    <div class="row"><button class="btn primary" id="q-run">Run</button><span class="sub">Time range defaults to the range at the top of the page.</span></div>`;
  $("#q-result").innerHTML = "";
  // host -> component dependency
  const hs = $("#qp-host"), cs = $("#qp-component");
  if (hs && cs) hs.onchange = () => { const cur = cs.value; cs.innerHTML = `<option value="">${q.params.find((p) => p.name === "component").required ? "Pick a component…" : "All"}</option>` + compsOf(hs.value).map((c) => `<option ${c === cur ? "selected" : ""}>${esc(c)}</option>`).join(""); };
  $("#q-run").onclick = () => runQuery(q);
  $("#q-panel").onkeydown = (e) => { if (e.key === "Enter" && e.target.tagName === "INPUT") runQuery(q); };
}

async function runQuery(q) {
  const params = {};
  for (const p of q.params) {
    const el = $(`#qp-${p.name}`);
    params[p.name] = p.type === "bool" ? el.checked : p.type === "datetime" ? (el.value || "").replace("T", " ") : el.value;
  }
  S.qparams[q.id] = params;
  const out = $("#q-result");
  out.innerHTML = `<div class="card"><div class="busy">Running…</div></div>`;
  const btn = $("#q-run"); btn.disabled = true;
  let r;
  try { r = await post(`/api/run/${q.id}`, { params }); } catch (e) { btn.disabled = false; return showErr($(".card", out), e); }
  btn.disabled = false;
  out.innerHTML = `${r.chart ? `<div class="card"><div class="legend" id="qc-legend"></div><div id="qc-chart" style="margin-top:8px"></div><div id="qc-axis"></div></div>` : ""}
    <div class="card"><div class="row" style="margin-bottom:8px"><b>${fmtN(r.rows.length)} rows</b><span class="sub">${r.truncated ? "(first 20,000 shown) · " : ""}${r.elapsed_ms} ms</span>
      <div class="spacer"></div><button class="btn" id="q-csv">Download CSV</button><button class="btn" id="q-tosql">Open in SQL tab</button></div>
      <div id="q-table"></div>
      <details class="sql" style="margin-top:10px"><summary>Show the SQL that was run</summary><pre class="code">${esc(r.sql)}</pre><div class="sub">Values: ${esc(JSON.stringify(r.args))}</div></details></div>`;
  const tbl = renderTable($("#q-table"), r, { csvName: q.id });
  $("#q-csv").onclick = () => tbl?.csv();
  $("#q-tosql").onclick = () => { $("#sql-text").value = inlineArgs(r.sql, r.args); showTab("sql"); };
  if (r.chart && r.rows.length) drawResultChart(r);
}

function inlineArgs(sql, args) {
  let i = 0;
  return sql.replace(/\?/g, () => { const a = args[i++]; return a == null ? "NULL" : typeof a === "number" ? String(a) : /^\d{4}-\d\d-\d\d[ T]\d\d:\d\d/.test(a) ? `TIMESTAMP '${a}'` : `'${String(a).replace(/'/g, "''")}'`; });
}

function drawResultChart(r) {
  const { x, y, series } = r.chart;
  const xi = r.columns.indexOf(x), yi = r.columns.indexOf(y), si = series ? r.columns.indexOf(series) : -1;
  const buckets = new Map(), keys = [];
  for (const row of r.rows) {
    const t = T.parse(row[xi]), k = si >= 0 ? row[si] ?? "—" : y;
    if (!keys.includes(k)) keys.push(k);
    (buckets.get(t) || buckets.set(t, {}).get(t))[k] = (buckets.get(t)[k] || 0) + (row[yi] || 0);
  }
  const ts = [...buckets.keys()].sort((a, b) => a - b);
  let step = T.HOUR;
  for (let i = 1; i < ts.length; i++) step = Math.min(step, ts[i] - ts[i - 1] || step);
  const x0 = ts[0], x1 = ts[ts.length - 1] + step;
  keys.sort((a, b) => (LAYER_ORDER[a] ?? 9) - (LAYER_ORDER[b] ?? 9) || String(a).localeCompare(String(b)));
  const colors = {};
  keys.forEach((k, i) => (colors[k] = LAYER_COLOR[k] || ALERT_COLOR[k] || CAT_COLORS[i % CAT_COLORS.length]));
  $("#qc-legend").innerHTML = keys.map((k) => `<span><i style="background:${colors[k]}"></i>${esc(k)}</span>`).join("") + `<span class="sub" style="margin-left:auto">${esc(y)} per ${esc(T.dur(step))}</span>`;
  const el = $("#qc-chart");
  Charts.stack(el, { buckets, keys, colors, x0, x1, bucketMs: step, height: 180 });
  Charts.axis($("#qc-axis"), x0, x1);
  el.onmousemove = (e) => {
    const rc = el.getBoundingClientRect(), ms = x0 + ((e.clientX - rc.left) / rc.width) * (x1 - x0);
    const b = ts.find((t) => ms >= t && ms < t + step);
    if (b == null) return Tip.hide();
    const v = buckets.get(b);
    Tip.show(`<div class="t">${esc(T.fmt(b, false))} UTC</div><table>${keys.filter((k) => v[k]).map((k) => `<tr><td><i style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${colors[k]}"></i> ${esc(k)}</td><td class="n">${fmtN(v[k])}</td></tr>`).join("")}</table>`, e);
  };
  el.onmouseleave = () => Tip.hide();
}

// ============================================================ SQL
function renderSqlSchema() {
  $("#sql-schema").innerHTML = S.meta.tables.map((t) => `<div data-t="${esc(t.name)}" title="Click to preview">${t.type === "VIEW" ? "👁 " : "▦ "}${esc(t.name)} <span class="sub">${t.rows != null ? fmtN(t.rows) : "view"}</span></div>`).join("");
}
async function runSql() {
  const out = $("#sql-result");
  out.innerHTML = `<div class="card"><div class="busy">Running…</div></div>`;
  $("#sql-info").textContent = "";
  let r;
  try { r = await post("/api/sql", { sql: $("#sql-text").value, limit: +$("#sql-limit").value || 1000 }); } catch (e) { return showErr($(".card", out), e); }
  $("#sql-info").textContent = `${fmtN(r.rows.length)} rows${r.truncated ? " (truncated)" : ""} · ${r.elapsed_ms} ms`;
  out.innerHTML = `<div class="card"><div class="row" style="margin-bottom:8px"><div class="spacer"></div><button class="btn" id="sql-csv">Download CSV</button></div><div id="sql-table"></div></div>`;
  const tbl = renderTable($("#sql-table"), r, { csvName: "query" });
  $("#sql-csv").onclick = () => tbl?.csv();
}

// ============================================================ DATA
// Data tab info sections are closed by default; each one loads when it is opened.
function loadDataSection(det) {
  const body = $(".fold-body", det);
  if (det.dataset.section === "network") {
    const n = S.meta.network;
    if (!n) { body.innerHTML = `<div class="sub">Not available.</div>`; return; }
    body.innerHTML = `<table class="data" style="width:auto"><tbody>
      <tr><td>Open the app at</td><td>${n.urls.map((u) => `<a href="${esc(u)}">${esc(u)}</a>`).join("<br>")}</td></tr>
      <tr><td>Listening mode</td><td>${esc(n.mode)}${n.dhcp ? ` · DHCP address ${esc(n.dhcp)}` : ""}</td></tr>
      <tr><td>Allowed clients</td><td>${esc(Array.isArray(n.allowed) ? n.allowed.join(", ") : n.allowed)}</td></tr>
      ${n.notes.length ? `<tr><td>Notes</td><td>${n.notes.map(esc).join("<br>")}</td></tr>` : ""}
      </tbody></table><div class="sub" style="margin-top:8px">Change these in <code>config.toml</code> ([network]) and restart the server.</div>`;
    return;
  }
  if (det.dataset.section === "tables") {
    return renderTable(body, { columns: ["name", "type", "rows"], types: ["VARCHAR", "VARCHAR", "BIGINT"], rows: S.meta.tables.map((t) => [t.name, t.type, t.rows]) });
  }
  busy(body);
  post(`/api/run/${det.dataset.section}`, { params: {} }).then((r) => renderTable(body, r)).catch((e) => showErr(body, e));
}

// system name + which kinds of logs it has (system.toml)
function fillSettingsForm() {
  const st = S.meta.settings || {};
  const auto = st.auto || [];
  $("#ss-name").value = st.name || "";
  for (const [id, key] of [["#ss-switch", "switch_logs"], ["#ss-be", "be_logs"]]) {
    const cb = $(id);
    cb.checked = !!st[key];
    cb.dataset.touched = "";                 // a flag is saved only once it is set by hand
    $(`${id}-auto`).hidden = !auto.includes(key);
  }
  $("#ss-auto").hidden = auto.length === 2;
  $("#ss-file").textContent = st.file || "system.toml";
  const loaded = S.meta.loaded_layers || [];
  const notes = [];
  if (st.error) notes.push(st.error);
  if (!st.switch_logs && loaded.includes("network")) notes.push("switch logs are loaded but hidden");
  if (!st.be_logs && loaded.includes("backend")) notes.push("BE logs are loaded but hidden");
  $("#ss-msg").textContent = notes.join(" · ");
  $("#ss-msg").classList.toggle("err-text", notes.length > 0);
}

async function saveSettings(e, { auto = false } = {}) {
  e?.preventDefault();
  const msg = $("#ss-msg");
  // a flag that is still automatic and wasn't changed stays automatic (sent as null)
  const auto0 = S.meta.settings?.auto || [];
  const val = (cb) => (auto0.includes(cb.dataset.flag) && !cb.dataset.touched ? null : cb.checked);
  try {
    const r = await post("/api/system_settings", { name: $("#ss-name").value, auto,
      switch_logs: val($("#ss-switch")), be_logs: val($("#ss-be")) });
    S.systems = (await api("/api/systems")).systems;
    await reloadMeta();
    showSystemName();
    fillSettingsForm();
    msg.classList.remove("err-text");
    msg.textContent = `Saved ✓${r.settings.name ? ` · ${r.settings.name}` : ""}`;
  } catch (err) {
    msg.classList.add("err-text");
    msg.textContent = err.message;
  }
}

async function renderData() {
  fillSettingsForm();
  $$("#v-data details.fold[open]").forEach(loadDataSection);   // refresh whatever is already open
  pollIngest();
}

let pollTimer = null;
const fmtGB = (b) => (b / 1e9).toFixed(b >= 1e10 ? 0 : 1) + " GB";
const fmtDur = (sec) => sec == null ? "" : sec < 60 ? `${Math.max(1, Math.round(sec))} s` : sec < 3600 ? `${Math.floor(sec / 60)} min ${Math.round(sec % 60)} s` : `${Math.floor(sec / 3600)} h ${Math.round((sec % 3600) / 60)} min`;

// progress of a data load: step 1 = reading the log files (app keeps working), step 2 = rebuilding the database (offline)
function progressHtml(s) {
  const pr = s.progress;
  const stepName = (stage) => stage === "parse" ? "Reading log files" : stage === "be" ? "Reading the BE snapshot" : s.args?.full ? "Rebuilding the whole database" : "Adding them to the database";
  if (!s.running) {
    if (s.ok) return `<div class="pdone ok">✓ Load finished${s.finished ? ` at ${esc(s.finished.slice(11, 16))}` : ""}</div>`;
    return `<div class="pdone bad">✖ Load stopped: ${esc(s.error || "see the log below")}</div>`;
  }
  if (!pr) return `<div class="pstep"><div class="ptitle"><span class="busy">Looking for log files in the folder…</span></div><div class="pbar indet"><i></i></div></div>`;
  const pct = Math.max(0, Math.min(100, pr.pct || 0));
  let detail = "";
  if (pr.stage === "parse") {
    // progress only moves when a whole file is done, so a big last file can outlast the estimate
    const since = s.now && pr.at ? s.now - pr.at : 0;
    const left = pr.eta_s != null ? pr.eta_s - since : null;
    detail = `${fmtN(pr.done)} / ${fmtN(pr.total)} files · ${fmtGB(pr.bytes_done || 0)} of ${fmtGB(pr.bytes_total || 0)}` +
      (left == null ? "" : left > 1 ? ` · about ${fmtDur(left)} left` : ` · finishing the last ${pr.total - pr.done > 1 ? `${pr.total - pr.done} files` : "file"}…`);
  } else {
    const since = s.now && pr.at ? s.now - pr.at : 0;
    detail = `${esc(pr.label || "")} · ${fmtDur((pr.elapsed_s || 0) + since)} so far`;
  }
  const next = s.steps > s.step ? `<div class="pnext sub">Step ${s.step + 1} of ${s.steps}: ${s.args?.full ? "rebuild the whole database (this system is offline for several minutes)" : "add them to the database (this system is offline briefly)"}</div>` : "";
  return `<div class="pstep">
      <div class="ptitle"><b>Step ${s.step} of ${s.steps}: ${stepName(pr.stage)}</b>${pr.stage === "build" ? ` <span class="sub">(this system is offline until it finishes)</span>` : ` <span class="sub">(the app keeps working)</span>`}<span class="spacer"></span><b>${Math.floor(pct)}%</b></div>
      <div class="pbar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.floor(pct)}"><i style="width:${pct}%"></i></div>
      <div class="sub">${detail}</div>
    </div>${next}`;
}

async function pollIngest() {
  clearTimeout(pollTimer);
  const el = $("#in-status");
  let s;
  try { s = await api("/api/ingest"); } catch (e) { return showErr(el, e); }
  if (!s.started) { el.innerHTML = ""; return; }
  const wasOpen = $("details.loadlog", el)?.open;
  el.innerHTML = `<div class="pwrap">${progressHtml(s)}
      <div class="sub" style="margin-top:6px">Folder: ${esc(s.args?.root || "")} · started ${esc(s.started)}${s.finished ? ` · finished ${esc(s.finished)}` : ""}</div>
    </div>
    <details class="loadlog" ${wasOpen || (!s.running && !s.ok) ? "open" : ""}><summary class="sub">Show the load log (${fmtN(s.log.length)} lines)</summary>
      <pre class="log" style="max-height:320px;overflow:auto">${esc(s.log.join("\n"))}</pre></details>`;
  const pre = $("pre.log", el); pre.scrollTop = pre.scrollHeight;
  // the folder's logs don't say which system they are: ask, then run the same load again with that number
  if (!s.running && !s.ok && s.need_system && s.args?.root) {
    const ns = s.need_system, box = document.createElement("div");
    box.className = "needsys";
    box.innerHTML = `<b>Which system is this?</b>
      <div class="sub">The logs in this folder don't say which system they belong to: no exported machine settings and no
      <code>prisma-210-&lt;n&gt;</code> / <code>analyzer-210-&lt;n&gt;</code> folder in the path.
      ${ns.suggested ? `The logs themselves mention ${esc(ns.why || "")}, so the number below is a suggestion: check it.` : "Type the system number of these machines."}</div>
      <div class="row"><label>System number <input id="ns-num" inputmode="numeric" pattern="[0-9]*" size="8" value="${esc(ns.suggested || "")}"></label>
      <button id="ns-go" class="btn primary">Load as this system</button><span id="ns-err" class="err"></span></div>`;
    el.prepend(box);
    const go = async () => {
      const n = $("#ns-num").value.trim();
      if (!/^\d{1,9}$/.test(n)) { $("#ns-err").textContent = "Digits only, e.g. 1058"; return; }
      try {
        await post("/api/ingest", { mode: s.args.mode, root: s.args.root, only: s.args.only, full: s.args.full, load_system: n });
        S.ingestWasRunning = true;
        pollIngest();
      } catch (e) { $("#ns-err").textContent = e.message || e; }
    };
    $("#ns-go").onclick = go;
    $("#ns-num").onkeydown = (e) => { if (e.key === "Enter") go(); };
  }
  $("#in-go").disabled = $("#in-sql").disabled = s.running;
  if (s.running) pollTimer = setTimeout(pollIngest, 1000);
  else if (S.ingestWasRunning) { S.ingestWasRunning = false; if (s.ok) await reloadMeta(); }
  if (s.running) S.ingestWasRunning = true;
}
async function startIngest(mode) {
  const el = $("#in-status");
  const only = $$(".in-src:checked").map((c) => c.value).join(",");
  try {
    await post("/api/ingest", { mode, root: $("#in-root").value.trim(), only, force: $("#in-force").checked, full: $("#in-full").checked });
    S.ingestWasRunning = true;
    pollIngest();
  } catch (e) { showErr(el, e); }
}

async function reloadMeta() {
  S.systems = (await api("/api/systems")).systems;   // a load may have added a system
  S.meta = await get("/api/meta");
  S.lo = T.parse(S.meta.range.from); S.hi = T.parse(S.meta.range.to);
  initSelects();
  await loadBoots();
  ["timeline", "critical", "report", "events", "data", "sql"].forEach((t) => S.dirty.add(t));
  renderTab();
}

// ============================================================ boot
// ============================================================ START SCREEN: choose the system
function showPicker(msg = "") {
  document.body.classList.add("picking");
  Tip.hide();
  const list = S.systems;
  $("#pk-list").innerHTML = list.map((x) => `<option value="${esc(x.system)}">${esc(x.settings?.name || "")}</option>`).join("");
  // which kinds of logs the system has (system.toml) and whether any are loaded
  const kind = (on, n, label) => !on ? `<span class="lk off" title="This system has no ${label} logs (System settings in the Data tab)">${label}: not part of it</span>`
    : n ? `<span class="lk ok">✓ ${label}</span>` : `<span class="lk miss" title="Set up as having ${label} logs, but none are loaded">▲ ${label}: none loaded</span>`;
  $("#pk-cards").innerHTML = list.length ? list.map((x) => x.busy || x.error ? `
    <div class="pk-card off"><span class="num">System ${esc(x.system)}${x.settings?.name ? ` <span class="pk-name">${esc(x.settings.name)}</span>` : ""}</span>
      <span class="row2">${x.busy ? `<span class="busy">Being loaded right now, available in a few minutes</span>` : `Can't be opened: ${esc(x.error)}`}</span></div>` : `
    <button class="pk-card" data-sys="${esc(x.system)}">
      <span class="num">System ${esc(x.system)}${x.settings?.name ? ` <span class="pk-name">${esc(x.settings.name)}</span>` : ""}</span>
      ${x.customer || x.vertical ? `<span class="row2">Customer <b>${esc(x.customer || "?")}</b>${x.vertical ? ` · ${esc(x.vertical)}` : ""}</span>` : ""}
      <span class="row2">Edge: <b>${esc((x.edge_hosts || []).join(", ") || "—")}</b></span>
      <span class="row2 lks">${kind(x.settings?.switch_logs, (x.switches || []).length, "Switch")}${kind(x.settings?.be_logs, (x.backend_hosts || []).length, "BE")}<span class="sub">${esc(fmtShort(x.events))} log lines</span></span>
      <span class="row2">${esc(String(x.first_seen).slice(0, 10))} → ${esc(String(x.last_seen).slice(0, 16))} UTC</span>
    </button>`).join("") : `<div class="sub">The database has no data yet. Load a site-day folder with <code>python db/ingest/ingest.py --root ...</code>.</div>`;
  const inp = $("#pk-input");
  inp.value = S.system || "";   // empty on first visit: the user types the number
  pickerMsg(msg, !!msg);
  inp.focus(); inp.select();
}
function pickerMsg(text, isErr = false) {
  const m = $("#pk-msg");
  m.textContent = text;
  m.classList.toggle("err", isErr);
}
function choose(raw) {
  let v = String(raw || "").trim();
  if (!v) return pickerMsg("Type a system number.", true);
  // a system's name works too
  const byName = S.systems.find((x) => x.settings?.name && x.settings.name.toLowerCase() === v.toLowerCase());
  if (byName) v = byName.system;
  if (!/^[\w-]+$/.test(v)) return pickerMsg(`No system is called "${v}". Type its number (e.g. 1064) or its name.`, true);
  const hit = S.systems.find((x) => x.system === v);
  if (hit && (hit.busy || hit.error)) return pickerMsg(`System ${v} is being loaded right now; try again in a few minutes.`, true);
  if (!hit) {
    return pickerMsg(`There is no data for system ${v}. In the database: ${S.systems.map((x) => x.system).join(", ") || "none"}.`, true);
  }
  launch(v, { keepRange: v === S.system && S.meta?.system === v });
}

// open the logger for one system (also used when switching systems)
async function launch(system, { keepRange = false } = {}) {
  const prev = S.system;
  S.system = system;
  pickerMsg(`Opening system ${system}…`);
  try {
    S.meta = await get("/api/meta");
  } catch (e) {
    S.system = prev;
    return showPicker(e.message);
  }
  S.lo = T.parse(S.meta.range.from); S.hi = T.parse(S.meta.range.to);
  if (!keepRange || !S.from || !S.to || S.from >= S.hi || S.to <= S.lo) { S.to = S.hi; S.from = Math.max(S.lo, S.hi - 7 * T.DAY); }
  for (const el of [$("#g-from"), $("#g-to")]) { el.min = T.input(S.lo); el.max = T.input(S.hi); }
  // forget everything that belonged to the previous system
  $$("section.view").forEach((v) => v.removeAttribute("data-loaded"));
  S.dirty.clear(); S.qparams = {};
  CR.sel = null; CR.res = null; TL.res = null; EV.res = null;
  $("#q-result").innerHTML = ""; $("#sql-result").innerHTML = ""; 
  $$("#v-data details.fold").forEach((d) => { d.open = false; });
  if (!$("#sql-text").dataset.edited) $("#sql-text").value = defaultSql();
  initSelects();
  if (S.meta.ingest_default_root && !$("#in-root").value) $("#in-root").value = S.meta.ingest_default_root;
  showSystemName();
  closeServiceList();
  loadSel(); S.services = null;
  S.vlo = S.vhi = null;
  await loadServices();
  loadShownRange();
  await loadBoots();
  document.body.classList.remove("picking");
  setRange(S.from, S.to, { render: false });
  showTab(S.tab);
}

// "Hide noise": one setting for every tab (ticking any box ticks them all), remembered in this browser.
// On: known noise left out, failed switch SSH logins left out, and on the edge only the services picked in
// its ▾ list. The list starts as important_services.toml; the user's changes to it (S.sel: "host|component"
// pairs added / dropped) are remembered per system.
function setImportant(on, { render = true } = {}) {
  S.important = !!on;
  $$(".hn-toggle").forEach((cb) => { cb.checked = S.important; });
  try { localStorage.setItem("hideNoise", S.important ? "1" : "0"); } catch { /* not remembered */ }
  if (render) refilter();
}
function refilter() {
  ["timeline", "critical", "report", "events"].forEach((t) => S.dirty.add(t));
  loadShownRange();
  renderTab();
}

// the span of the data actually shown (with Hide noise on: noise and left-out services don't count):
// what Reset and the "… of data" quick ranges cover. Until it arrives, all the data.
async function loadShownRange() {
  const ask = ++S.rangeAsk;
  try {
    const r = await get("/api/shown_range");
    if (ask !== S.rangeAsk) return;               // an older answer: the filter changed again since
    S.vlo = Math.max(S.lo, T.parse(r.from)); S.vhi = Math.min(S.hi, T.parse(r.to));
  } catch { S.vlo = S.lo; S.vhi = S.hi; }
  $("#tl-reset").title = S.important ? "Reset to the range of the data shown (Hide noise on)" : "Reset to the whole data range";
}
const shownLo = () => S.vlo ?? S.lo, shownHi = () => S.vhi ?? S.hi;

const selKey = () => `svcSel:${S.system}`;
function loadSel() {
  try { S.sel = JSON.parse(localStorage.getItem(selKey())) || null; } catch { S.sel = null; }
  if (!S.sel || !Array.isArray(S.sel.add) || !Array.isArray(S.sel.drop)) S.sel = { add: [], drop: [] };
}
function saveSel() {
  try {
    if (S.sel.add.length || S.sel.drop.length) localStorage.setItem(selKey(), JSON.stringify(S.sel));
    else localStorage.removeItem(selKey());
  } catch { /* private window: not remembered */ }
}

// the service list of the open system: every edge service per machine, ★ for the defaults
async function loadServices() {
  try { S.services = await get("/api/important"); } catch (e) { S.services = { error: e.message }; }
  describeImportant();
}
function describeImportant() {
  const r = S.services;
  const n = r?.hosts ? r.hosts.reduce((a, h) => a + h.shown.length, 0) : 0;
  const changed = S.sel && (S.sel.add.length || S.sel.drop.length);
  const title = r?.error ? `Hide noise: ${r.error}` :
    `Hide known noise, failed switch SSH logins, and every edge service but the ${n} picked in the ▾ list` +
    `${changed ? " (changed from the default)" : " (the default list)"}. BE logs are not affected.`;
  $$(".hn").forEach((el) => { el.title = title; el.classList.toggle("custom", !!changed); });
}

function drawServiceList() {
  const r = S.services, box = $("#hn-list");
  if (!r) return busy(box);
  if (r.error) return showErr(box, r.error);
  if (!r.hosts.length) { box.innerHTML = `<div class="sub">No edge services on this system.</div>`; return; }
  box.innerHTML = r.hosts.map((h) => `
    <div class="hn-host">
      <div class="hn-hname"><b>${esc(h.machine || "Unknown machine")}</b> <span class="sub">${esc(h.host)}</span>
        <span class="hn-quick"><a href="#" data-host="${esc(h.host)}" data-all="1">all</a> · <a href="#" data-host="${esc(h.host)}" data-all="0">none</a></span></div>
      ${h.all.map((c) => `<label class="check hn-svc"><input type="checkbox" data-host="${esc(h.host)}" data-comp="${esc(c)}"${h.shown.includes(c) ? " checked" : ""}>
        ${esc(c)}${h.default.includes(c) ? ' <span class="hn-star" title="In the default list">★</span>' : ""}</label>`).join("")}
      ${h.missing.length ? `<div class="sub hn-missing">Not on this system: ${esc(h.missing.join(", "))}</div>` : ""}
    </div>`).join("");
}

// a box in the list was changed: record it as a change from the default list
function pickService(host, comp, on) {
  const h = S.services.hosts.find((x) => x.host === host), key = `${host}|${comp}`;
  const isDefault = h.default.includes(comp);
  S.sel.add = S.sel.add.filter((k) => k !== key);
  S.sel.drop = S.sel.drop.filter((k) => k !== key);
  if (on && !isDefault) S.sel.add.push(key);
  if (!on && isDefault) S.sel.drop.push(key);
  if (on) { if (!h.shown.includes(comp)) h.shown.push(comp); } else h.shown = h.shown.filter((c) => c !== comp);
}

let hnTimer;
function selChanged() {
  saveSel(); describeImportant();
  // picking services means "show me these": turn the filter on
  clearTimeout(hnTimer);
  hnTimer = setTimeout(() => (S.important ? refilter() : setImportant(true)), 400);
}

function openServiceList(btn) {
  const pop = $("#hn-pop");
  if (!pop.hidden && pop.dataset.for === btn.dataset.id) return closeServiceList();
  pop.dataset.for = btn.dataset.id;
  drawServiceList();
  pop.hidden = false;
  const b = btn.getBoundingClientRect(), w = pop.offsetWidth;
  pop.style.top = `${b.bottom + 6}px`;
  pop.style.left = `${Math.max(8, Math.min(b.right - w, innerWidth - w - 8))}px`;
}
function closeServiceList() { $("#hn-pop").hidden = true; }

function bindServiceList() {
  $$(".hn-open").forEach((b, i) => { b.dataset.id = String(i); b.onclick = (e) => { e.stopPropagation(); openServiceList(b); }; });
  $$(".hn-toggle").forEach((cb) => { cb.onchange = () => setImportant(cb.checked); });
  const pop = $("#hn-pop");
  pop.onclick = (e) => e.stopPropagation();
  $("#hn-list").onchange = (e) => {
    const cb = e.target.closest("input[data-comp]");
    if (cb) { pickService(cb.dataset.host, cb.dataset.comp, cb.checked); selChanged(); }
  };
  $("#hn-list").onclick = (e) => {
    const a = e.target.closest("a[data-all]");
    if (!a) return;
    e.preventDefault();
    const h = S.services.hosts.find((x) => x.host === a.dataset.host);
    h.all.forEach((c) => pickService(h.host, c, a.dataset.all === "1"));
    drawServiceList(); selChanged();
  };
  $("#hn-default").onclick = () => { S.sel = { add: [], drop: [] }; saveSel(); loadServices().then(drawServiceList); selChanged(); };
  $("#hn-done").onclick = closeServiceList;
  document.addEventListener("click", () => { if (!pop.hidden) closeServiceList(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeServiceList(); });
  window.addEventListener("resize", closeServiceList);
}

function showSystemName() {
  const name = S.meta?.settings?.name || "";
  $("#sys-num").textContent = S.system;
  $("#sys-name").textContent = name ? `· ${name}` : "";
  document.title = `Catalogger · ${S.system}${name ? ` ${name}` : ""}`;
}

function defaultSql() {
  return `SELECT layer, host, component, sev, count(*) AS n
FROM ev
WHERE system = '${S.system}'
  AND sev IN ('ERROR', 'CRITICAL')
GROUP BY ALL
ORDER BY n DESC`;
}

async function boot() {
  readHash();
  bindControls();
  try {
    S.systems = (await api("/api/systems")).systems;
  } catch (e) {
    $("#pk-cards").innerHTML = `<div class="err">Can't reach the database: ${esc(e.message)}</div>`;
    return showPicker();
  }
  // a link / refresh that already names a valid system opens it directly; otherwise ask
  if (S.system && S.systems.some((x) => x.system === S.system)) return launch(S.system, { keepRange: true });
  showPicker();
}

function bindControls() {
  $("#pk-form").onsubmit = (e) => { e.preventDefault(); choose($("#pk-input").value); };
  $("#pk-cards").onclick = (e) => { const c = e.target.closest(".pk-card"); if (c) choose(c.dataset.sys); };
  $("#sys-btn").onclick = () => showPicker();
  $("#ss-form").onsubmit = saveSettings;
  // "Hide noise": on unless this browser turned it off
  let hnSaved = true;
  try { hnSaved = localStorage.getItem("hideNoise") !== "0"; } catch { /* private window */ }
  setImportant(hnSaved, { render: false });
  bindServiceList();
  $("#ss-auto").onclick = () => saveSettings(null, { auto: true });
  for (const id of ["#ss-switch", "#ss-be"]) $(id).addEventListener("change", (e) => { e.target.dataset.touched = "1"; $(`${id}-auto`).hidden = true; });
  $("#sql-text").addEventListener("input", (e) => { e.target.dataset.edited = "1"; });
  $("#tabs").onclick = (e) => { const b = e.target.closest("button[data-tab]"); if (b) showTab(b.dataset.tab); };
  const onRangeInput = () => { const f = T.parse($("#g-from").value), t = T.parse($("#g-to").value); if (f && t && t > f) setRange(f, t); };
  $("#g-from").onchange = onRangeInput; $("#g-to").onchange = onRangeInput;
  $("#g-preset").onchange = (e) => {
    const v = e.target.value; e.target.value = "";
    const lo = shownLo(), hi = shownHi();
    const span = { all: hi - lo, "7d": 7 * T.DAY, "1d": T.DAY, "6h": 6 * T.HOUR, "1h": T.HOUR }[v];
    if (span) setRange(Math.max(lo, hi - span), hi);
  };

  // timeline controls
  for (const id of ["#tl-group", "#tl-metric", "#tl-layer"]) $(id).onchange = renderTimeline;
  $("#tl-out").onclick = () => { const c = (S.from + S.to) / 2, h = S.to - S.from; setRange(c - h, c + h); };
  $("#tl-reset").onclick = () => setRange(shownLo(), shownHi());
  let rt; window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => { if (S.tab === "timeline" && TL.res) drawTimeline(); }, 150); });

  // critical events
  $("#cr-warn").onchange = renderCritical;
  $("#cr-map").onclick = onCriticalMapClick;
  $("#cr-tl").onclick = onCriticalTimelineClick;

  // "Ignore BIT checks": one setting for Critical events and Report, remembered in this browser
  try { S.ignoreBit = localStorage.getItem("ignoreBit") === "1"; } catch { S.ignoreBit = false; }
  $$(".bit-toggle").forEach((cb) => {
    cb.checked = S.ignoreBit;
    cb.onchange = () => {
      S.ignoreBit = cb.checked;
      $$(".bit-toggle").forEach((x) => { x.checked = S.ignoreBit; });
      try { localStorage.setItem("ignoreBit", S.ignoreBit ? "1" : "0"); } catch { /* private window: not remembered */ }
      ["critical", "report"].forEach((t) => S.dirty.add(t));
      renderTab();
    };
  });

  // report
  $("#rp-body").onclick = onReportClick;
  $("#rp-copy").onclick = copyReport;
  $("#rp-export").onclick = exportReport;
  $("#rp-expand").onclick = () => {
    const all = $$("#rp-body details.finding, #rp-body details.rp-sec"), open = !all.every((d) => d.open);
    all.forEach((d) => { d.open = open; });
    $("#rp-expand").textContent = open ? "Collapse all" : "Expand all";
  };

  // events
  // every filter applies immediately; the text box waits until typing pauses
  // the host list follows the layer; the component list follows the host, or the layer when no host is chosen
  const evComps = () => fillSelect($("#ev-component"), compsOf($("#ev-host").value, $("#ev-layer").value));
  $("#ev-layer").onchange = () => { fillHosts($("#ev-host"), $("#ev-layer").value); evComps(); loadEvents(false); };
  $("#ev-host").onchange = () => { evComps(); loadEvents(false); };
  for (const id of ["#ev-component", "#ev-sev", "#ev-order"]) $(id).onchange = () => loadEvents(false);
  $("#ev-go").onclick = () => loadEvents(false);
  let typing;
  $("#ev-text").oninput = () => { clearTimeout(typing); typing = setTimeout(() => loadEvents(false), 500); };
  $("#ev-text").onkeydown = (e) => { if (e.key === "Enter") { clearTimeout(typing); loadEvents(false); } };
  $("#dr-close").onclick = () => $("#drawer").classList.remove("open");
  // the log window starts below the header, whose height changes when it wraps on a narrow window
  const head = $("header.top");
  const setHeaderH = () => document.documentElement.style.setProperty("--header-h", `${head.offsetHeight}px`);
  new ResizeObserver(setHeaderH).observe(head);
  setHeaderH();
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#drawer").classList.remove("open"); });

  // sql
  $("#sql-go").onclick = runSql;
  $("#sql-text").onkeydown = (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); runSql(); } };
  $("#sql-schema").onclick = (e) => { const d = e.target.closest("[data-t]"); if (d) { $("#sql-text").value = `SELECT * FROM ${d.dataset.t} LIMIT 100`; runSql(); } };

  // data
  $$("#v-data details.fold").forEach((d) => d.addEventListener("toggle", () => { if (d.open) loadDataSection(d); }));
  $("#in-go").onclick = () => startIngest("full");
  $("#in-sql").onclick = () => startIngest("sql");
}
boot();
