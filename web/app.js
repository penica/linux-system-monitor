"use strict";
// Linux system web monitor. All server-provided strings are inserted with textContent.

const SVG = "http://www.w3.org/2000/svg";
const SLOTS = ["--s1", "--s2", "--s3", "--s4", "--s5"];
const STATUS_INTERVAL = 2000;
const TAB_IDS = ["general", "cpu", "cooling", "memory", "gpu", "storage", "network", "services", "settings"];

let range = Number(localStorage.getItem("linux-system-monitor.range")) || 3600;
let lastStatus = null;
let charts = [];
let chartKey = "";
let historyTimer = null;

// ------------------------------------------------------------ formatting
const fmt = {
  pct: v => v == null ? "–" : `${v.toFixed(v < 10 ? 1 : 0)}%`,
  temp: v => v == null ? "–" : `${v.toFixed(0)} °C`,
  watts: v => v == null ? "–" : `${v.toFixed(0)} W`,
  ghz: v => v == null ? "–" : `${v.toFixed(2)} GHz`,
  bytes: v => {
    if (v == null) return "–";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    while (Math.abs(v) >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(v < 10 && i ? 1 : 0)} ${units[i]}`;
  },
  rate: v => v == null ? "–" : `${fmt.bytes(v)}/s`,
  count: v => v == null ? "–" : v.toFixed(0),
  rpm: v => v == null ? "–" : `${v.toFixed(0)} RPM`,
  duration: s => {
    if (s == null) return "";
    const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    return d ? `${d} d ${h} h` : h ? `${h} h ${m} min` : `${m} min`;
  },
};

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v; else if (k === "text") node.textContent = v; else node.setAttribute(k, v);
  }
  for (const child of children) if (child != null) node.append(child);
  return node;
}
function svg(tag, attrs = {}) {
  const node = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  return node;
}

// Status levels for thresholds; chips always carry a text label.
function level(value, warn, crit) {
  if (value == null) return "neutral";
  return value >= crit ? "critical" : value >= warn ? "warning" : "good";
}
const LEVEL_TEXT = { good: "OK", warning: "Warning", serious: "Serious", critical: "Critical", neutral: "No data" };
const chip = (lvl, text) => el("span", { class: `chip ${lvl}`, text: text || LEVEL_TEXT[lvl] });

function meter(pct, warn = 85, crit = 95) {
  const lvl = level(pct, warn, crit);
  const box = el("span", { class: `meter ${lvl === "good" ? "" : lvl}`, role: "presentation" });
  const fill = el("span");
  fill.style.width = `${Math.max(0, Math.min(100, pct || 0))}%`;
  box.append(fill);
  return box;
}

// ------------------------------------------------------------ theme
function applyTheme(theme) {
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  document.getElementById("theme").textContent = `Theme: ${theme}`;
  localStorage.setItem("linux-system-monitor.theme", theme);
  charts.forEach(c => c.draw());
}
document.getElementById("theme").addEventListener("click", () => {
  const order = ["auto", "light", "dark"];
  applyTheme(order[(order.indexOf(localStorage.getItem("linux-system-monitor.theme") || "auto") + 1) % 3]);
});

// ------------------------------------------------------------ chart
class LineChart {
  constructor(def) {
    this.def = def;
    this.data = null;
    this.events = [];
    this.index = null;
    this.root = el("article", { class: "chart" });
    this.root.append(el("h3", { text: def.title }), el("div", { class: "subtitle", text: def.subtitle || "" }));
    if (def.series.length >= 2) {
      const legend = el("div", { class: "legend" });
      def.series.forEach((s, i) => {
        const key = el("span", { class: "key" });
        key.style.background = `var(${SLOTS[i]})`;
        legend.append(el("span", {}, key, s.label));
      });
      this.root.append(legend);
    }
    this.svg = svg("svg", { role: "img", tabindex: "0", "aria-label": `${def.title} chart. Use arrow keys to read values.` });
    this.tooltip = el("div", { class: "tooltip", hidden: "" });
    this.table = el("details", { class: "table-view" }, el("summary", { text: "Data table" }));
    this.root.append(this.svg, this.tooltip, this.table);
    this.table.addEventListener("toggle", () => this.fillTable());
    this.svg.addEventListener("pointermove", e => this.hover(e));
    this.svg.addEventListener("pointerleave", () => this.setIndex(null));
    this.svg.addEventListener("blur", () => this.setIndex(null));
    this.svg.addEventListener("keydown", e => this.key(e));
  }

  update(data, events) {
    this.data = data;
    this.events = events.filter(ev => !this.def.events || this.def.events(ev));
    this.draw();
    if (this.table.open) this.fillTable();
  }

  // Union of timestamps across series; values per series aligned by timestamp.
  rows() {
    const times = new Set();
    const maps = this.def.series.map(s => {
      const m = new Map();
      for (const [t, avg, max] of (this.data?.series[s.key] || [])) { m.set(t, [avg, max]); times.add(t); }
      return m;
    });
    return [...times].sort((a, b) => a - b).map(t => ({ t, values: maps.map(m => m.get(t) || null) }));
  }

  draw() {
    const node = this.svg;
    node.replaceChildren();
    const width = node.clientWidth || 420, height = node.clientHeight || 190;
    node.setAttribute("viewBox", `0 0 ${width} ${height}`);
    const m = { l: 52, r: 64, t: 8, b: 22 };
    const w = width - m.l - m.r, h = height - m.t - m.b;
    this.geom = null;
    if (!this.data) return;
    const rows = this.rows();
    const { start, end, step } = this.data;
    let top = this.def.max ?? 0;
    for (const r of rows) for (const v of r.values) if (v) top = Math.max(top, v[0]);
    if (!this.def.max) top = (this.def.format === fmt.bytes || this.def.format === fmt.rate) ? niceBinary(top || 1) : niceCeil(top || 1);
    const x = t => m.l + (t - start) / (end - start) * w;
    const y = v => m.t + h - v / top * h;

    for (let i = 0; i <= 4; i++) {
      const v = top * i / 4, yy = y(v);
      node.append(svg("line", { class: i ? "grid" : "baseline", x1: m.l, x2: m.l + w, y1: yy, y2: yy }));
      const label = svg("text", { x: m.l - 6, y: yy + 4, "text-anchor": "end" });
      label.textContent = this.def.format(v);
      node.append(label);
    }
    for (const t of timeTicks(start, end)) {
      const label = svg("text", { x: x(t), y: height - 6, "text-anchor": "middle" });
      label.textContent = timeLabel(t, end - start);
      node.append(label);
    }
    for (const ev of this.events) {
      if (ev.ts < start) continue;
      const line = svg("line", { class: `event ${ev.kind}`, x1: x(ev.ts), x2: x(ev.ts), y1: m.t, y2: m.t + h });
      const title = svg("title");
      title.textContent = `${new Date(ev.ts * 1000).toLocaleString()} ${ev.message}`;
      line.append(title);
      node.append(line);
    }
    if (!rows.length) {
      const msg = svg("text", { class: "empty", x: m.l + w / 2, y: m.t + h / 2, "text-anchor": "middle" });
      msg.textContent = "No data in this range yet";
      node.append(msg);
      return;
    }
    // Lines break where samples are missing for more than 2.5 steps.
    this.def.series.forEach((s, i) => {
      let d = "", prev = null;
      for (const r of rows) {
        const v = r.values[i];
        if (!v) continue;
        d += `${prev == null || r.t - prev > step * 2.5 ? "M" : "L"}${x(r.t).toFixed(1)},${y(v[0]).toFixed(1)}`;
        prev = r.t;
      }
      node.append(svg("path", { d, fill: "none", stroke: `var(${SLOTS[i]})`, "stroke-width": 2,
        "stroke-linejoin": "round", "stroke-linecap": "round" }));
    });
    // Direct end labels (latest value), nudged apart when they collide.
    const ends = this.def.series.map((s, i) => {
      for (let k = rows.length - 1; k >= 0; k--) if (rows[k].values[i]) return { i, v: rows[k].values[i][0], yy: y(rows[k].values[i][0]) };
      return null;
    }).filter(Boolean).sort((a, b) => a.yy - b.yy);
    for (let k = 1; k < ends.length; k++) if (ends[k].yy - ends[k - 1].yy < 13) ends[k].yy = ends[k - 1].yy + 13;
    for (const e of ends) {
      const label = svg("text", { class: "end-label", x: m.l + w + 6, y: e.yy + 4 });
      label.textContent = this.def.format(e.v);
      node.append(label);
    }
    this.geom = { rows, x, y, m, w, h };
    if (this.index != null) this.setIndex(Math.min(this.index, rows.length - 1));
  }

  hover(event) {
    if (!this.geom) return;
    const rect = this.svg.getBoundingClientRect();
    const px = (event.clientX - rect.left) * (this.svg.viewBox.baseVal.width / rect.width);
    const { rows, x } = this.geom;
    let best = 0;
    for (let k = 1; k < rows.length; k++) if (Math.abs(x(rows[k].t) - px) < Math.abs(x(rows[best].t) - px)) best = k;
    this.setIndex(best);
  }

  key(event) {
    if (!this.geom || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const last = this.geom.rows.length - 1;
    const cur = this.index ?? last;
    this.setIndex(event.key === "Home" ? 0 : event.key === "End" ? last
      : Math.max(0, Math.min(last, cur + (event.key === "ArrowLeft" ? -1 : 1))));
  }

  setIndex(index) {
    this.index = index;
    this.svg.querySelectorAll(".crosshair, .marker").forEach(n => n.remove());
    if (index == null || !this.geom) { this.tooltip.hidden = true; return; }
    const { rows, x, y, m, h } = this.geom;
    const row = rows[index];
    const xx = x(row.t);
    this.svg.append(svg("line", { class: "crosshair", x1: xx, x2: xx, y1: m.t, y2: m.t + h }));
    this.tooltip.replaceChildren(el("div", { class: "time", text: new Date(row.t * 1000).toLocaleString() }));
    this.def.series.forEach((s, i) => {
      const v = row.values[i];
      if (v) this.svg.append(svg("circle", { class: "marker", cx: xx, cy: y(v[0]), r: 4, fill: `var(${SLOTS[i]})` }));
      const key = el("span", { class: "key" });
      key.style.background = `var(${SLOTS[i]})`;
      const peak = v && this.data.step > 10 ? ` (peak ${this.def.format(v[1])})` : "";
      this.tooltip.append(el("div", { class: "row" }, key, el("strong", { text: v ? this.def.format(v[0]) : "–" }),
        el("span", { text: s.label + peak })));
    });
    this.tooltip.hidden = false;
    const rect = this.svg.getBoundingClientRect(), scale = rect.width / this.svg.viewBox.baseVal.width;
    const left = this.svg.offsetLeft + xx * scale;
    const tipWidth = this.tooltip.offsetWidth;
    this.tooltip.style.left = `${left + 12 + tipWidth > this.root.clientWidth ? left - tipWidth - 12 : left + 12}px`;
    this.tooltip.style.top = `${this.svg.offsetTop + 8}px`;
  }

  fillTable() {
    if (!this.table.open) return;
    const rows = this.data ? this.rows().slice(-60).reverse() : [];
    const head = el("tr", {}, el("th", { text: "Time" }), ...this.def.series.flatMap(s =>
      this.data?.step > 10 ? [el("th", { class: "num", text: `${s.label} avg` }), el("th", { class: "num", text: `${s.label} peak` })]
        : [el("th", { class: "num", text: s.label })]));
    const body = rows.map(r => el("tr", {}, el("td", { text: new Date(r.t * 1000).toLocaleString() }),
      ...r.values.flatMap(v => this.data.step > 10
        ? [el("td", { class: "num", text: v ? this.def.format(v[0]) : "–" }), el("td", { class: "num", text: v ? this.def.format(v[1]) : "–" })]
        : [el("td", { class: "num", text: v ? this.def.format(v[0]) : "–" })])));
    const table = el("table", {}, el("thead", {}, head), el("tbody", {}, ...body));
    this.table.replaceChildren(this.table.firstChild, el("div", { class: "scroll" }, table),
      el("p", { class: "note", text: "Latest 60 points, newest first." }));
  }
}

function niceCeil(v) {
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const k of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (v <= k * p) return k * p;
  return 10 * p;
}
// Byte axes round in binary units so ticks read 2 GiB, 4 GiB, not 2.3 GiB.
function niceBinary(v) {
  const unit = Math.pow(1024, Math.max(0, Math.floor(Math.log(v) / Math.log(1024))));
  return niceCeil(v / unit) * unit;
}
function timeTicks(start, end) {
  const span = end - start;
  const steps = [600, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400, 14 * 86400, 30 * 86400, 61 * 86400];
  const step = steps.find(s => span / s <= 6) || 91 * 86400;
  const offset = new Date().getTimezoneOffset() * 60;
  const ticks = [];
  for (let t = Math.ceil((start - offset) / step) * step + offset; t <= end; t += step) ticks.push(t);
  return ticks;
}
function timeLabel(t, span) {
  const d = new Date(t * 1000);
  if (span <= 86400) return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (span <= 7 * 86400) return d.toLocaleDateString([], { weekday: "short", day: "numeric" });
  return d.toLocaleDateString([], { day: "numeric", month: "short" });
}

function cpuThermalLevel(cpu, thresholds) {
  if (cpu.pkg_temp != null) {
    return level(cpu.pkg_temp, thresholds.cpu_temp_warn ?? 80, thresholds.cpu_temp_alert ?? 95);
  }
  if (cpu.control_temp != null && thresholds.cpu_control_temp_alert > 0) {
    return cpu.control_temp >= thresholds.cpu_control_temp_alert ? "critical" : "good";
  }
  return "neutral";
}

// ------------------------------------------------------------ chart definitions
function chartDefs(status) {
  const tempSeries = [{ key: "cpu.temp", label: "Package / die" }];
  const hasControl = status.cpu.control_temp != null || status.cpu.packages?.some(p => p.source === "k10temp");
  if (hasControl) tempSeries.push({ key: "cpu.tctl", label: "Fan control (Tctl)" });

  const defs = [
    { group: "cpu", title: "Usage", subtitle: `All ${status.cpu.count} logical CPUs, percent`, format: fmt.pct, max: 100,
      series: [{ key: "cpu.total", label: "CPU" }] },
    { group: "cpu", title: "CPU temperature", subtitle: hasControl ? "Measured and fan-control scales · °C" : "Package / die · °C",
      format: fmt.temp, series: tempSeries },
    { group: "cpu", title: "Average clock", subtitle: "GHz across all cores", format: fmt.ghz, series: [{ key: "cpu.freq", label: "Clock" }] },
    { group: "memory", title: "RAM and swap used", subtitle: "Percent of capacity", format: fmt.pct, max: 100,
      series: [{ key: "mem.used_pct", label: "RAM" }, { key: "swap.used_pct", label: "Swap" }] },
    { group: "memory", title: "Pressure stalls", subtitle: "Share of time some tasks waited (PSI some, 10 s average)", format: fmt.pct,
      series: [{ key: "psi.mem.some", label: "Memory" }, { key: "psi.io.some", label: "IO" }, { key: "psi.cpu.some", label: "CPU" }] },
    { group: "gpu", title: "Engine busy", subtitle: "Sum over processes, percent", format: fmt.pct, max: 100,
      series: [{ key: "gpu.busy.ccs", label: "Compute" }, { key: "gpu.busy.rcs", label: "Render" }, { key: "gpu.busy.bcs", label: "Copy" }] },
    { group: "gpu", title: "PCIe transfer", subtitle: "Bytes per second between host and GPU", format: fmt.rate,
      series: [{ key: "gpu.pcie.in", label: "To GPU" }, { key: "gpu.pcie.out", label: "From GPU" }] },
    { group: "gpu", title: "VRAM held by processes", subtitle: "Resident GPU memory", format: fmt.bytes, series: [{ key: "gpu.vram_used", label: "VRAM" }] },
    { group: "gpu", title: "Temperature", subtitle: "°C", format: fmt.temp,
      series: [{ key: "gpu.temp", label: "GPU" }, { key: "gpu.vram_temp", label: "VRAM" }] },
    { group: "gpu", title: "Board power", subtitle: "Watts", format: fmt.watts, series: [{ key: "gpu.power", label: "Board" }] },
  ];
  const fans = (status.cooling?.fans || []).slice(0, 5);
  if (fans.length) {
    defs.push({ group: "cooling", title: "Fan speeds", subtitle: "RPM", format: fmt.rpm,
      series: fans.map(f => ({ key: `fan.${f.label}`, label: f.label })) });
  }
  if (status.cooling?.ambient != null) {
    defs.push({ group: "cooling", title: "Ambient temperature", subtitle: "System ambient sensor, °C", format: fmt.temp,
      series: [{ key: "sys.ambient", label: "Ambient" }] });
  }
  for (const fs of status.filesystems.filter(f => !f.network && f.total)) {
    defs.push({ group: "filesystems", title: `Free space on ${fs.mount}`, subtitle: `of ${fmt.bytes(fs.total)}`, format: fmt.bytes,
      series: [{ key: `fs.${fs.mount}.free`, label: "Free" }] });
  }
  for (const d of status.disks) {
    defs.push({ group: "disks", title: `I/O · ${d.name}`, subtitle: d.model || d.id, format: fmt.rate,
      series: [{ key: `disk.${d.id}.read`, label: "Read" }, { key: `disk.${d.id}.write`, label: "Write" }] });
  }
  const temps = status.disks.filter(d => d.temperature != null).slice(0, 5);
  if (temps.length) {
    defs.push({ group: "disks", title: "Drive temperatures", subtitle: "SMART, °C", format: fmt.temp,
      series: temps.map(d => ({ key: `disk.${d.id}.temp`, label: d.name })) });
  }
  for (const n of status.network.filter(n => !n.virtual)) {
    defs.push({ group: "network", title: `Traffic · ${n.name}`, subtitle: "Bytes per second", format: fmt.rate,
      series: [{ key: `net.${n.name}.rx`, label: "Received" }, { key: `net.${n.name}.tx`, label: "Sent" }] });
  }
  const visible = status.gpus?.some(g => g.vendor === "intel") ? defs : defs.filter(d => d.group !== "gpu");
  for (const card of (status.gpus || []).filter(g => g.vendor === "nvidia")) {
    for (const [key, title, format] of [["busy", "Utilization", fmt.pct], ["vram", "Device VRAM used", fmt.bytes],
           ["temp", "Temperature", fmt.temp], ["power", "Board power", fmt.watts], ["fan", "Fan speed", fmt.pct]]) {
      visible.push({group: "gpu", title, subtitle: card.name + " · " + card.pdev, format,
                    series: [{key: "nvidia." + card.id + "." + key, label: title}]});
    }
  }
  return visible;
}

function ensureCharts(status) {
  const defs = chartDefs(status);
  const key = defs.map(d => d.group + ":" + d.series.map(s => s.key).join("+")).join("|");
  if (key === chartKey) return false;
  chartKey = key;
  charts = defs.map(def => new LineChart(def));
  document.querySelectorAll(".charts[data-group]").forEach(box =>
    box.replaceChildren(...charts.filter(c => c.def.group === box.dataset.group).map(c => c.root)));
  return true;
}

async function loadHistory() {
  if (!charts.length) return;
  const boxes = document.querySelectorAll(".charts[data-group]");
  boxes.forEach(b => b.classList.add("loading"));
  try {
    const keys = [...new Set(charts.flatMap(c => c.def.series.map(s => s.key)))];
    const [events, ...parts] = await Promise.all([
      fetch(`api/events?range=${range}`).then(r => r.json()),
      ...chunk(keys, 20).map(k => fetch(`api/history?range=${range}&series=${encodeURIComponent(k.join(","))}`).then(r => r.json())),
    ]);
    const merged = { ...parts[0], series: Object.assign({}, ...parts.map(p => p.series)) };
    const res = merged.step >= 60 ? `${merged.step / 60} min` : `${merged.step} s`;
    const resEl = document.getElementById("resolution");
    if (resEl) {
      resEl.textContent = `Charts show ${rangeName()}, one point per ${res} (average, peak in tooltip)`;
    }
    for (const c of charts) c.update(merged, events);
    renderEvents(events);
  } catch (error) {
    const resEl = document.getElementById("resolution");
    if (resEl) resEl.textContent = `History unavailable (${error.message})`;
  } finally {
    boxes.forEach(b => b.classList.remove("loading"));
  }
}
const chunk = (list, n) => list.length ? Array.from({ length: Math.ceil(list.length / n) }, (_, i) => list.slice(i * n, i * n + n)) : [[]];
const rangeName = () => document.querySelector(`[data-range="${range}"]`)?.textContent.replace(/\s/g, " ") || `${range} s`;

function scheduleHistory() {
  clearInterval(historyTimer);
  historyTimer = setInterval(loadHistory, range <= 21600 ? 20000 : range <= 604800 ? 120000 : 600000);
}
document.querySelectorAll("[data-range]").forEach(button => {
  button.addEventListener("click", () => {
    range = Number(button.dataset.range);
    localStorage.setItem("linux-system-monitor.range", range);
    markRange();
    loadHistory();
    scheduleHistory();
  });
});
function markRange() {
  document.querySelectorAll("[data-range]").forEach(b => b.setAttribute("aria-pressed", String(Number(b.dataset.range) === range)));
}

// ------------------------------------------------------------ tabs & navigation
function normalizeTab(id) {
  if (!id) return "general";
  const clean = String(id).replace(/^#/, "").toLowerCase();
  if (clean === "overview" || clean === "general") return "general";
  if (clean === "gpus" || clean === "gpu") return "gpu";
  return TAB_IDS.includes(clean) ? clean : "general";
}

function activeTab() {
  return normalizeTab(window.location.hash);
}

function updateTabBadge(tabId, lvl) {
  const norm = normalizeTab(tabId);
  const badge = document.getElementById(`tab-badge-${norm}`);
  if (badge) {
    badge.className = `tab-badge ${lvl}`;
    badge.setAttribute("title", `${norm.toUpperCase()}: ${LEVEL_TEXT[lvl] || lvl}`);
  }
}

function switchTab(targetId, updateHash = true) {
  const tabId = normalizeTab(targetId);
  const tabs = document.querySelectorAll("#nav a[role='tab']");
  const panels = document.querySelectorAll("main > .tab-panel");

  tabs.forEach(tab => {
    const isSelected = normalizeTab(tab.getAttribute("href")) === tabId;
    tab.setAttribute("aria-selected", String(isSelected));
    tab.tabIndex = isSelected ? 0 : -1;
    tab.classList.toggle("active", isSelected);
  });

  panels.forEach(panel => {
    const isMatch = normalizeTab(panel.id) === tabId;
    panel.hidden = !isMatch;
    panel.classList.toggle("active", isMatch);
  });

  if (updateHash) {
    const newHash = `#${tabId === "general" ? "general" : tabId}`;
    if (window.location.hash !== newHash) {
      if (history.pushState) {
        history.pushState(null, "", newHash);
      } else {
        window.location.hash = newHash;
      }
    }
  }

  // Redraw charts belonging to this tab panel once it becomes visible and has real dimensions
  const rAF = window.requestAnimationFrame || (cb => setTimeout(cb, 16));
  rAF(() => {
    const groups = tabId === "storage" ? ["filesystems", "disks"] : [tabId];
    charts.filter(c => groups.includes(c.def.group)).forEach(c => c.draw());
  });
}

function initTabs() {
  const nav = document.getElementById("nav");
  if (nav) {
    nav.addEventListener("click", event => {
      const link = event.target.closest("a[role='tab']");
      if (link) {
        event.preventDefault();
        const target = normalizeTab(link.getAttribute("href"));
        switchTab(target, true);
        link.focus();
      }
    });

    nav.addEventListener("keydown", event => {
      const tabs = [...nav.querySelectorAll("a[role='tab']")];
      const index = tabs.indexOf(document.activeElement);
      if (index === -1) return;

      let nextIndex = null;
      if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        nextIndex = (index + 1) % tabs.length;
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
        nextIndex = (index - 1 + tabs.length) % tabs.length;
      } else if (event.key === "Home") {
        nextIndex = 0;
      } else if (event.key === "End") {
        nextIndex = tabs.length - 1;
      }

      if (nextIndex !== null) {
        event.preventDefault();
        const nextTab = tabs[nextIndex];
        nextTab.focus();
        const target = normalizeTab(nextTab.getAttribute("href"));
        switchTab(target, true);
      }
    });
  }

  // Deep linking: intra-dashboard link clicks (e.g. from General summary tiles or subsystem chips)
  document.addEventListener("click", event => {
    const link = event.target.closest("a.tile.link, a.subsystem-chip, a[href^='#']");
    if (link && !link.closest("#nav")) {
      const href = link.getAttribute("href") || "";
      if (href.startsWith("#")) {
        const target = normalizeTab(href);
        if (TAB_IDS.includes(target)) {
          event.preventDefault();
          switchTab(target, true);
          if (typeof window.scrollTo === "function") {
            try { window.scrollTo({ top: 0, behavior: "smooth" }); } catch (_) {}
          }
        }
      }
    }
  });

  window.addEventListener("hashchange", () => {
    switchTab(activeTab(), false);
  });
}

// ------------------------------------------------------------ live panels
const WORST = ["neutral", "good", "warning", "serious", "critical"];
const worst = levels => levels.filter(Boolean).reduce((a, b) => WORST.indexOf(b) > WORST.indexOf(a) ? b : a, "good");

function tile(label, value, sub, lvl, target) {
  const normTarget = target ? normalizeTab(target) : null;
  const node = el(normTarget ? "a" : "div", normTarget ? { class: "tile link", href: `#${normTarget}` } : { class: "tile" });
  if (normTarget) node.append(el("div", { class: "section-name", text: normTarget === "gpu" ? "GPUs" : normTarget }));
  node.append(el("div", { class: "label", text: label }), el("div", { class: "value", text: value }),
    el("div", { class: "sub" }, lvl && lvl !== "good" ? chip(lvl) : null, sub ? el("span", { text: sub }) : null));
  return node;
}

function sectionStatus(id, lvl, text) {
  const norm = normalizeTab(id);
  const nodes = [
    document.getElementById(`${norm}-status`),
    document.getElementById(`${id}-status`),
    norm === "general" ? document.getElementById("overview-status") : null
  ].filter(Boolean);
  nodes.forEach(node => node.replaceChildren(chip(lvl, text || LEVEL_TEXT[lvl])));
  updateTabBadge(norm, lvl);
}

function table(id, headers, rows) {
  const target = document.getElementById(id);
  if (!target) return;
  const head = el("tr", {}, ...headers.map(h => el("th", { class: h.num ? "num" : "", text: h.label })));
  const body = rows.length ? rows : [el("tr", {}, el("td", { class: "dim", colspan: String(headers.length), text: "Nothing to show" }))];
  target.replaceChildren(el("thead", {}, head), el("tbody", {}, ...body));
}
const td = (text, cls = "") => el("td", { class: cls, text: text ?? "–" });

function renderWebhookStatus(webhook) {
  if (!webhook?.enabled) return null;
  let level = "good";
  let label = "Delivering";
  const details = [];
  if (!webhook.sender_active) {
    level = "critical";
    label = "Sender unavailable";
  } else if (webhook.failing_since != null || webhook.last_error) {
    level = "critical";
    label = "Delivery failing";
    if (webhook.last_error) details.push(webhook.last_error);
    if (webhook.failing_since) details.push(`since ${new Date(webhook.failing_since * 1000).toLocaleString()}`);
  } else if (webhook.last_success == null) {
    level = "neutral";
    label = "Waiting for first delivery";
  }
  if (webhook.last_success) details.push(`last success ${new Date(webhook.last_success * 1000).toLocaleString()}`);
  if (webhook.pending) details.push(`${webhook.pending} queued`);
  if (webhook.dropped) details.push(`${webhook.dropped} dropped`);
  return el("div", { class: `alert webhook ${level}`, id: "webhook-status" },
    el("strong", { text: "Webhook" }), chip(level, label),
    el("span", { class: "when", text: details.join(" · ") }));
}

function renderEvents(events) {
  const recent = events.slice(-25).reverse();
  table("events", [{ label: "Time" }, { label: "Type" }, { label: "Event" }], recent.map(ev => el("tr", {},
    td(new Date(ev.ts * 1000).toLocaleString()),
    el("td", {}, chip(ev.kind === "alert" ? "critical" : ev.kind === "cleared" ? "good" : "neutral",
      ev.kind === "alert" ? "Alert" : ev.kind === "cleared" ? "Cleared" : "Service")),
    td(ev.message))));
  const noteEl = document.getElementById("events-note");
  if (noteEl) {
    noteEl.textContent =
      `Within ${rangeName()}: ${events.length} event${events.length === 1 ? "" : "s"}, newest first (at most 25). Also marked as vertical lines on the charts.`;
  }
}

function renderStatus(s) {
  document.getElementById("host").textContent = s.host;
  document.title = `${s.host} monitor`;
  document.getElementById("uptime").textContent =
    `up ${fmt.duration(s.uptime)} · load ${s.load.map(v => v.toFixed(2)).join(" ")}`;

  // ---- levels used by tiles and section chips
  const th = s.thresholds || {};
  const cpuLvl = level(s.cpu.total, 70, 90), cpuTempLvl = cpuThermalLevel(s.cpu, th);
  const memLvl = level(s.memory.used_pct, 85, 95);
  const swapRaw = level(s.memory.swap_pct, 80, 95);
  const swapLvl = swapRaw === "critical" && (s.pressure.memory_some || 0) < 10 ? "warning" : swapRaw;
  const psiLvl = level(s.pressure.memory_some, 10, 25);
  const picker = document.getElementById("gpu-select");
  const cards = s.gpus || [];
  const card = cards.find(c => c.id === picker.value) || cards[0];
  const options = cards.map(c => [c.id, c.name + " · " + c.pdev]);
  if (picker.dataset.options !== JSON.stringify(options)) {
    picker.replaceChildren(...options.map(([id, label]) => new Option(label, id)));
    picker.dataset.options = JSON.stringify(options);
  }
  if (card) picker.value = card.id;
  picker.hidden = cards.length < 2;
  picker.onchange = () => renderStatus(s);
  const gpu = card || s.gpu;
  const nv = gpu.vendor === "nvidia";
  const gpuBusy = gpu.metrics?.["utilization.gpu"] ?? (gpu.engines ? Math.max(0, ...Object.values(gpu.engines)) : null);
  const vramTotal = gpu.metrics?.["memory.total"] ? gpu.metrics["memory.total"] * 1048576 : null;
  const vramUsed = gpu.metrics?.["memory.used"] != null ? gpu.metrics["memory.used"] * 1048576 : gpu.vram_processes;
  const vramLvl = vramTotal ? level(100 * vramUsed / vramTotal, 85, 95) : "neutral";
  const gpuTempLvl = level(gpu.temp, th.gpu_temp_warn ?? 85, th.gpu_temp_alert ?? 95);
  const fsWarn = th.fs_warn_percent ?? 85, fsCrit = th.fs_alert_percent ?? 95;
  const root = s.filesystems.find(f => f.mount === "/");
  const fsSoon = f => f.hours_to_full != null && th.fs_hours_to_full && f.hours_to_full <= th.fs_hours_to_full;
  const fsLvl = worst(s.filesystems.map(f => f.problem || fsSoon(f) ? "critical" : level(f.used_pct, fsWarn, fsCrit)));
  const smartLvl = worst(s.disks.map(d => ({ PASS: "good", WARN: "warning", FAIL: "critical", ERR: "critical" }[d.health])));
  const svcLvl = worst(s.services.map(sv => sv.active === "active" ? "good" : sv.active === "failed" ? "critical" : "warning"));
  const down = s.services.filter(sv => sv.active !== "active").length;
  const cool = s.cooling || { fans: [], temperatures: {} };
  const fanFaults = cool.fans.filter(f => f.fault || f.rpm === 0);
  const ambLvl = level(cool.ambient, th.ambient_warn ?? 30, th.ambient_alert ?? 35);
  const coolLvl = !cool.available ? "neutral" : fanFaults.length ? "critical" : ambLvl;
  const ecc = s.ecc;
  const eccLvl = !ecc ? "neutral" : ecc.ue ? "critical" : ecc.ce ? "warning" : "good";
  const confirmed = s.alerts.problems.filter(p => p.confirmed).length;

  // Subsystem combined levels
  const cpuOverall = worst([cpuLvl, cpuTempLvl]);
  const memOverall = worst([memLvl, swapLvl, psiLvl, eccLvl]);
  const gpuOverall = gpu.available ? worst([vramLvl, gpuTempLvl]) : "neutral";
  const storageOverall = worst([fsLvl, smartLvl]);
  const physicalNets = s.network.filter(n => !n.virtual);
  const netOverall = physicalNets.length ? "good" : "warning";
  const generalOverall = confirmed ? "critical" : s.alerts.problems.length || s.alerts.problem ? "warning" : "good";

  // ---- general (live overall health & summary)
  const healthPulse = document.getElementById("health-pulse");
  const healthTitle = document.getElementById("health-title");
  const healthSub = document.getElementById("health-subtitle");
  const healthMeta = document.getElementById("health-meta");

  if (healthPulse) healthPulse.className = `health-pulse ${generalOverall}`;
  if (healthTitle) {
    healthTitle.textContent = confirmed
      ? `System Alert · ${confirmed} issue${confirmed > 1 ? "s" : ""} active`
      : s.alerts.problems.length || s.alerts.problem
      ? "System Warning · Attention required"
      : "All Systems Operational";
  }
  if (healthSub) {
    healthSub.textContent = confirmed
      ? `${confirmed} confirmed alert condition${confirmed > 1 ? "s" : ""} require attention`
      : s.alerts.problems.length
      ? `${s.alerts.problems.length} warning condition${s.alerts.problems.length > 1 ? "s" : ""} pending confirmation`
      : `Host ${s.host} operating nominally · ${s.cpu.count} logical cores · ${fmt.bytes(s.memory.total)} RAM`;
  }
  if (healthMeta) {
    healthMeta.replaceChildren(
      el("span", { text: `up ${fmt.duration(s.uptime)}` }),
      el("span", { text: `load ${s.load.map(v => v.toFixed(2)).join(" ")}` }),
      el("span", { text: `sampled ${new Date(s.time * 1000).toLocaleTimeString()}` })
    );
  }

  // Interactive subsystem status strip on General
  const strip = document.getElementById("subsystem-strip");
  if (strip) {
    const subsystems = [
      { id: "cpu", name: "CPU", lvl: cpuOverall, val: fmt.pct(s.cpu.total) },
      { id: "cooling", name: "Cooling", lvl: coolLvl, val: cool.available ? `${cool.fans.length - fanFaults.length}/${cool.fans.length} fans` : "–" },
      { id: "memory", name: "Memory", lvl: memOverall, val: fmt.pct(s.memory.used_pct) },
      { id: "gpu", name: "GPUs", lvl: gpuOverall, val: fmt.pct(gpuBusy) },
      { id: "storage", name: "Storage", lvl: storageOverall, val: root ? fmt.pct(root.used_pct) : "–" },
      { id: "network", name: "Network", lvl: netOverall, val: fmt.rate(physicalNets.reduce((a, n) => a + (n.rx_bps || 0), 0)) },
      { id: "services", name: "Services", lvl: svcLvl, val: `${s.services.length - down}/${s.services.length}` }
    ];
    strip.replaceChildren(...subsystems.map(sub => {
      const a = el("a", { class: "subsystem-chip", href: `#${sub.id}` },
        chip(sub.lvl, sub.name),
        el("span", { class: "subsystem-val", text: sub.val })
      );
      a.addEventListener("click", e => {
        e.preventDefault();
        switchTab(sub.id, true);
      });
      return a;
    }));
  }

  // Alerts container
  const alerts = document.getElementById("alerts");
  const items = s.alerts.problems.map(p => el("div", { class: `alert ${p.confirmed ? "" : "pending"}` },
    chip(p.confirmed ? "critical" : "warning", p.confirmed ? "Alert" : "Pending"),
    el("span", { text: p.message }),
    el("span", { class: "when", text: (p.since ? `since ${new Date(p.since * 1000).toLocaleString()}` : "")
      + (p.last_sent ? ` · emailed ${new Date(p.last_sent * 1000).toLocaleString()}` : "") })));
  if (s.alerts.problem) items.push(el("div", { class: "alert pending" }, chip("warning", "Unknown"), el("span", { text: s.alerts.problem })));
  const mail = s.alerts.mail;
  if (mail?.last_error) items.unshift(el("div", { class: "alert" }, chip("critical", "Email failing"),
    el("span", { text: `Alert emails cannot be sent: ${mail.last_error}` }),
    el("span", { class: "when", text: `since ${new Date(mail.error_since * 1000).toLocaleString()}`
      + (mail.last_ok ? ` · last success ${new Date(mail.last_ok * 1000).toLocaleString()}` : "") })));
  const webhookItem = renderWebhookStatus(s.alerts.webhook);
  const alertNodes = items.length
    ? [...items]
    : [el("p", { class: "ok-line" }, chip("good", "OK"), " All system telemetry within safe thresholds.")];
  if (webhookItem) alertNodes.push(webhookItem);
  alerts.replaceChildren(...alertNodes);

  sectionStatus("general", generalOverall, confirmed ? `${confirmed} alert${confirmed > 1 ? "s" : ""}` : "Nominal");

  let cpuTempSub = "";
  if (s.cpu.pkg_temp != null) {
    const kind = s.cpu.temp_kind === "die" ? s.cpu.temp_label || "die" : "package";
    cpuTempSub = `${kind} ${fmt.temp(s.cpu.pkg_temp)}`;
  } else if (s.cpu.control_temp != null) {
    cpuTempSub = `Tctl ${fmt.temp(s.cpu.control_temp)}`;
  } else {
    cpuTempSub = "temperature unavailable";
  }
  const cpuTileSub = `${cpuTempSub} · ${s.cpu.count} logical CPUs`;

  // General KPI summary tiles
  document.getElementById("tiles").replaceChildren(
    tile("CPU Load", fmt.pct(s.cpu.total), cpuTileSub, cpuOverall, "cpu"),
    tile("Fans & Ambient", cool.available ? `${cool.fans.length - fanFaults.length} / ${cool.fans.length} OK` : "–",
      `ambient ${fmt.temp(cool.ambient)}`, coolLvl, "cooling"),
    tile("RAM Used", fmt.pct(s.memory.used_pct), `swap ${fmt.pct(s.memory.swap_pct)} · ECC ${ecc ? ecc.ce + ecc.ue : "–"}`, memOverall, "memory"),
    tile("GPU Busy", fmt.pct(gpuBusy), `VRAM ${fmt.bytes(vramUsed)} · ${fmt.temp(gpu.temp)} · PCIe in ${fmt.rate(gpu.pcie?.rate.in)}`, gpuOverall, "gpu"),
    tile("Free on /", root ? fmt.bytes(root.free) : "–", `SMART ${smartLvl === "good" ? "all pass" : LEVEL_TEXT[smartLvl].toLowerCase()}`, storageOverall, "storage"),
    tile("Network Rx", fmt.rate(physicalNets.reduce((a, n) => a + (n.rx_bps || 0), 0)),
      `sent ${fmt.rate(physicalNets.reduce((a, n) => a + (n.tx_bps || 0), 0))}`, null, "network"),
    tile("Services", `${s.services.length - down} / ${s.services.length}`, down ? `${down} not active` : "all active", svcLvl, "services"),
  );

  // General snapshot tables
  const hwTable = document.getElementById("general-hw-table");
  if (hwTable) {
    let cpuHwTemp = "";
    if (s.cpu.pkg_temp != null) {
      const label = s.cpu.temp_kind === "die" ? (s.cpu.temp_label || "die") : "package";
      cpuHwTemp = ` · ${label} ${fmt.temp(s.cpu.pkg_temp)}`;
      if (s.cpu.control_temp != null) {
        cpuHwTemp += ` (Tctl ${fmt.temp(s.cpu.control_temp)})`;
      }
    } else if (s.cpu.control_temp != null) {
      cpuHwTemp = ` · Tctl ${fmt.temp(s.cpu.control_temp)} (control scale)`;
    } else {
      cpuHwTemp = " · temperature unavailable";
    }
    const pkgCountStr = (s.cpu.packages && s.cpu.packages.length > 1) ? ` (${s.cpu.packages.length} sensor devices)` : "";
    const procDesc = `${s.cpu.count} logical CPUs${pkgCountStr}${cpuHwTemp} · ${fmt.ghz(s.cpu.freq_avg)} avg`;

    const hwRows = [
      el("tr", {}, td("Host"), td(s.host)),
      el("tr", {}, td("Uptime"), td(`up ${fmt.duration(s.uptime)}`)),
      el("tr", {}, td("Load average"), td(s.load.map(v => v.toFixed(2)).join(" · "))),
      el("tr", {}, td("Processor"), td(procDesc)),
      el("tr", {}, td("Memory"), td(`${fmt.pct(s.memory.used_pct)} used (${fmt.bytes(s.memory.available)} avail / ${fmt.bytes(s.memory.total)})`)),
      el("tr", {}, td("GPU accelerator"), td(`${gpu.name}${gpu.available ? ` · ${fmt.temp(gpu.temp)} · VRAM ${fmt.bytes(vramUsed)}` : " (unavailable)"}`)),
      el("tr", {}, td("Primary storage (/)"), td(root ? `${fmt.pct(root.used_pct)} used (${fmt.bytes(root.free)} free of ${fmt.bytes(root.total)})` : "–")),
    ];
    hwTable.replaceChildren(el("tbody", {}, ...hwRows));
  }
  const topTable = document.getElementById("general-top-table");
  if (topTable) {
    const topProcs = (s.top_cpu || []).slice(0, 5);
    table("general-top-table", [
      { label: "Process" },
      { label: "CPU", num: true },
      { label: "PID", num: true },
      { label: "User / Unit" }
    ], topProcs.map(p => el("tr", {},
      td(p.comm),
      td(fmt.pct(p.cpu), "num"),
      td(String(p.pid), "num"),
      td(p.unit || p.user, "dim")
    )));
  }

  // ---- CPU
  sectionStatus("cpu", cpuOverall);
  const cpuDescParts = [
    `${s.cpu.count} logical CPUs`,
    `load ${s.load.map(v => v.toFixed(2)).join(" ")}`,
  ];
  if (s.cpu.packages && s.cpu.packages.length > 1) {
    cpuDescParts.push(`${s.cpu.packages.length} sensor devices`);
  }
  if (s.cpu.temp_source) {
    cpuDescParts.push(s.cpu.temp_source);
  }
  if (s.cpu.pkg_temp == null && s.cpu.control_temp == null) {
    cpuDescParts.push("package or die reading unavailable");
  }
  document.getElementById("cpu-desc").textContent = cpuDescParts.join(" · ");

  const cpuTiles = [
    tile("Usage", fmt.pct(s.cpu.total), `${s.cpu.count} logical CPUs`, cpuLvl),
  ];

  if (s.cpu.pkg_temp != null) {
    const measuredTitle = s.cpu.temp_kind === "die" ? "Die temperature" : (s.cpu.temp_kind === "package" ? "Package temperature" : "CPU temperature");
    const mSubParts = [];
    if (s.cpu.core_temp_max != null) mSubParts.push(`hottest core ${fmt.temp(s.cpu.core_temp_max)}`);
    if (s.cpu.temp_label) mSubParts.push(s.cpu.temp_label);
    if (s.cpu.temp_source) mSubParts.push(s.cpu.temp_source);
    cpuTiles.push(tile(measuredTitle, fmt.temp(s.cpu.pkg_temp), mSubParts.join(" · "), cpuTempLvl));
  } else if (s.cpu.control_temp == null) {
    cpuTiles.push(tile("CPU temperature", "Unavailable", "no readable package or die sensor", null));
  }

  if (s.cpu.pkg_temp == null && s.cpu.core_temp_max != null) {
    cpuTiles.push(tile("Hottest core", fmt.temp(s.cpu.core_temp_max), "Intel core sensor"));
  }
  if (s.cpu.control_temp != null) {
    const alertEnabled = s.cpu.pkg_temp == null && th.cpu_control_temp_alert > 0;
    let note = "fan-control scale";
    if (s.cpu.pkg_temp == null) {
      note += alertEnabled ? ` · alert at ${th.cpu_control_temp_alert} °C` : " · CPU alert off (enable in Settings)";
    }
    cpuTiles.push(tile("Fan control (Tctl)", fmt.temp(s.cpu.control_temp), note, alertEnabled ? cpuTempLvl : null));
  }

  cpuTiles.push(
    tile("Clock", fmt.ghz(s.cpu.freq_avg), `max ${fmt.ghz(s.cpu.freq_max)}`),
    tile("Load average", s.load[0].toFixed(2), `5 min ${s.load[1].toFixed(2)} · 15 min ${s.load[2].toFixed(2)}`)
  );

  document.getElementById("cpu-tiles").replaceChildren(...cpuTiles);

  const pkgsPanel = document.getElementById("cpu-packages-panel");
  if (pkgsPanel) {
    const pkgs = s.cpu.packages || [];
    if (pkgs.length > 1 || pkgs.some(p => p.ccd_max != null)) {
      pkgsPanel.hidden = false;
      table("cpu-packages-table", [
        { label: "Sensor device" },
        { label: "Kind" },
        { label: "Sensor" },
        { label: "Measured", num: true },
        { label: "Control (Tctl)", num: true },
        { label: "CCD Max", num: true },
      ], pkgs.map(p => el("tr", {},
        td(`${p.source} ${p.id}`),
        td(p.kind ? (p.kind === "die" ? "Die" : p.kind === "package" ? "Package" : "Control") : "–"),
        td(p.label || "–"),
        td(fmt.temp(p.temp), "num"),
        td(fmt.temp(p.control_temp), "num"),
        td(fmt.temp(p.ccd_max), "num")
      )));
    } else {
      pkgsPanel.hidden = true;
    }
  }
  table("cpu-table", [{ label: "Process" }, { label: "CPU", num: true }, { label: "PID", num: true }, { label: "User" }, { label: "Unit" }],
    (s.top_cpu || []).map(p => el("tr", {}, td(p.comm), td(fmt.pct(p.cpu), "num"), td(String(p.pid), "num"),
      td(p.user, "dim"), td(p.unit, "dim"))));
  document.getElementById("cores").replaceChildren(...s.cpu.cores.map((v, i) =>
    el("div", {}, el("span", { text: `cpu${i} ` }), meter(v, 70, 90), el("span", { text: fmt.pct(v) }))));

  // ---- Cooling
  sectionStatus("cooling", coolLvl, !cool.available ? "Unavailable" : fanFaults.length ? `${fanFaults.length} fan fault` : null);
  document.getElementById("cooling-tiles").replaceChildren(
    tile("Ambient", fmt.temp(cool.ambient), "system ambient sensor", ambLvl),
    ...cool.fans.map(f => tile(f.label, f.fault ? "Fault" : fmt.rpm(f.rpm), "", f.fault || f.rpm === 0 ? "critical" : null)),
    tile("GPU fan", nv ? fmt.pct(gpu.fan_percent) : fmt.rpm(gpu.fan), nv ? "Reported fan speed" : "0 RPM is normal when the card is idle"),
  );
  table("cooling-table", [{ label: "Sensor" }, { label: "Reading", num: true }, { label: "State" }],
    [...cool.fans.map(f => el("tr", {}, td(f.label), td(fmt.rpm(f.rpm), "num"),
       el("td", {}, chip(f.fault || f.rpm === 0 ? "critical" : "good", f.fault ? "Fault" : f.rpm === 0 ? "Stopped" : "OK")))),
     ...Object.entries(cool.temperatures).map(([label, v]) => el("tr", {}, td(label), td(fmt.temp(v), "num"),
       el("td", {}, chip(label.includes("Ambient") ? level(v, th.ambient_warn ?? 30, th.ambient_alert ?? 35)
         : level(v, th.cpu_temp_warn ?? 80, th.cpu_temp_alert ?? 95)))))]);
  document.getElementById("cooling-note").textContent = cool.available
    ? "Read from HP firmware (hp-wmi-sensors). A fan fault or a stopped chassis/CPU fan sends an alert email."
    : "HP firmware sensors unavailable: is the hp-wmi-sensors module loaded?";

  // ---- Memory
  sectionStatus("memory", memOverall);
  const pr = s.pressure;
  document.getElementById("memory-tiles").replaceChildren(
    tile("RAM used", fmt.pct(s.memory.used_pct), `${fmt.bytes(s.memory.available)} available of ${fmt.bytes(s.memory.total)}`, memLvl),
    tile("Swap used", fmt.pct(s.memory.swap_pct), `${fmt.bytes(s.memory.swap_used)} of ${fmt.bytes(s.memory.swap_total)}`, swapLvl),
    tile("Memory stalls", fmt.pct(pr.memory_some), `full ${fmt.pct(pr.memory_full)} (10 s)`, psiLvl),
    tile("IO stalls", fmt.pct(pr.io_some), `full ${fmt.pct(pr.io_full)} (10 s)`, level(pr.io_some, 10, 25)),
    tile("ECC errors", ecc ? String(ecc.ce + ecc.ue) : "–", ecc ? `corrected ${ecc.ce} · uncorrected ${ecc.ue}` : "EDAC unavailable", eccLvl),
  );
  table("ecc-table", [{ label: "DIMM slot" }, { label: "Size", num: true }, { label: "Corrected", num: true },
    { label: "Uncorrected", num: true }],
    (ecc?.dimms || []).map(d => el("tr", {}, td(d.label), td(d.size_mb ? fmt.bytes(d.size_mb * 1048576) : "–", "num"),
      td(String(d.ce ?? "–"), "num"), td(String(d.ue ?? "–"), "num"))));
  table("memory-table", [{ label: "Process" }, { label: "RSS", num: true }, { label: "Swap", num: true }, { label: "PID", num: true }, { label: "Unit" }],
    s.top_memory.map(p => el("tr", {}, td(p.comm), td(fmt.bytes(p.rss), "num"), td(fmt.bytes(p.swap), "num"),
      td(String(p.pid), "num"), td(p.unit, "dim"))));

  // ---- GPU
  sectionStatus("gpu", gpuOverall, gpu.available ? null : "Unavailable");
  const clocks = Object.entries(gpu.clocks || {}).map(([k, v]) => `${k} ${v ?? "–"} MHz`).join(", ");
  document.getElementById("gpu-desc").textContent = `${gpu.name}${clocks ? ` · ${clocks}` : ""}`;
  document.getElementById("gpu-tiles").replaceChildren(
    tile("Busy", fmt.pct(gpu.metrics?.["utilization.gpu"] ?? gpuBusy), nv ? "device utilization" : "busiest engine", level(gpuBusy, 70, 90)),
    tile("VRAM", fmt.bytes(vramUsed), vramTotal ? `of ${fmt.bytes(vramTotal)}` : "held by processes", vramLvl),
    ...(nv ? [] : [tile("PCIe to GPU", fmt.rate(gpu.pcie?.rate.in), `60 s peak ${fmt.rate(gpu.pcie?.peak.in)}`),
    tile("PCIe from GPU", fmt.rate(gpu.pcie?.rate.out), `60 s peak ${fmt.rate(gpu.pcie?.peak.out)}`)]),
    tile("Temperature", fmt.temp(gpu.temp), `VRAM ${fmt.temp(gpu.vram_temp)}`, gpuTempLvl),
    tile("Board power", fmt.watts(gpu.power), nv ? `fan ${fmt.pct(gpu.fan_percent)}` : `fan ${gpu.fan ?? "–"} RPM`),
  );
  const met = gpu.metrics || {};
  table("gpu-engines", [{ label: "Engine" }, { label: "Device busy" }, { label: "Process sum", num: true }],
    [["Overall", "utilization.gpu", null], ["Compute", "utilization.compute", "ccs"], ["Render", "utilization.render", "rcs"],
     ["Media", "utilization.media", "vcs"], ["Copy", "utilization.copy", "bcs"]].filter((_, i) => !nv || i === 0).map(([label, field, engine]) =>
      el("tr", {}, td(label), el("td", {}, meter(met[field], 70, 90), el("span", { text: fmt.pct(met[field]) })),
        td(engine ? fmt.pct(gpu.engines?.[engine]) : "", "num"))));
  table("gpu-procs", [{ label: "Process" }, { label: "VRAM", num: true }, { label: "Busy", num: true }, { label: "PID", num: true }, { label: "Unit" }],
    (gpu.processes || []).map(p => el("tr", {}, td(p.comm), td(fmt.bytes(p.vram), "num"),
      td(fmt.pct(p.busy ? Math.max(0, ...Object.values(p.busy)) : null), "num"), td(String(p.pid), "num"), td(p.unit || p.user, "dim"))));
  document.getElementById("gpu-note").textContent = [
    nv ? "Process list covers NVIDIA compute applications." : "",
    s.nvidia_problem || "",
    gpu.metrics_problem ? `Device metrics: ${gpu.metrics_problem}.` : "",
    gpu.processes_problem ? `Processes: ${gpu.processes_problem}.` : "",
    gpu.pcie_problem ? `PCIe: ${gpu.pcie_problem}.` : ""].join(" ");

  // ---- Storage
  sectionStatus("storage", storageOverall,
    fsLvl === "good" && smartLvl === "good" ? "OK" : [fsLvl !== "good" ? "Space" : "", smartLvl !== "good" ? "SMART" : ""].filter(Boolean).join(" + "));
  table("filesystems", [{ label: "Mount" }, { label: "Used" }, { label: "Free", num: true }, { label: "Size", num: true },
    { label: "Full in" }],
    s.filesystems.map(f => el("tr", {}, td(f.mount + (f.network ? " (nfs)" : "")),
      f.problem ? el("td", {}, chip("critical", f.problem))
        : el("td", {}, meter(f.used_pct, fsWarn, fsCrit), el("span", { text: fmt.pct(f.used_pct) })),
      td(fmt.bytes(f.free), "num"), td(fmt.bytes(f.total), "num"),
      f.hours_to_full == null ? td("not filling", "dim")
        : el("td", {}, chip(fsSoon(f) ? "critical" : "warning", `≈ ${fmt.duration(f.hours_to_full * 3600)}`)))));
  table("disks", [{ label: "Disk" }, { label: "Read", num: true }, { label: "Write", num: true }, { label: "Busy", num: true },
    { label: "SMART" }, { label: "Temp", num: true }],
    s.disks.flatMap(d => {
      const lvl = { PASS: "good", WARN: "warning", FAIL: "critical", ERR: "critical" }[d.health] || "neutral";
      const row = el("tr", {}, el("td", {}, el("div", { text: `${d.name} · ${fmt.bytes(d.capacity)}` }),
        el("div", { class: "note", text: d.model || "" })),
        td(fmt.rate(d.read_bps), "num"), td(fmt.rate(d.write_bps), "num"), td(fmt.pct(d.busy), "num"),
        el("td", {}, chip(lvl, d.health)), td(d.temperature != null ? `${d.temperature} °C` : "–", "num"));
      return d.details ? [row, el("tr", {}, el("td", { colspan: "6", class: "dim", text: d.details }))] : [row];
    }));
  document.getElementById("smart-note").textContent = s.smart_problem ? `SMART: ${s.smart_problem}`
    : "SMART checked every 2 minutes; error counters are compared with the stored baseline.";

  // ---- Network
  sectionStatus("network", netOverall, physicalNets.length ? `${physicalNets.length} active` : "No link");
  table("network-table", [{ label: "Interface" }, { label: "Received", num: true }, { label: "Sent", num: true },
    { label: "Total in", num: true }, { label: "Total out", num: true }],
    physicalNets.concat(s.network.filter(n => n.virtual)).map(n => el("tr", {},
      el("td", {}, el("div", { text: n.name + (n.virtual ? " (container)" : "") }), el("div", { class: "note", text: n.addresses.join(", ") })),
      td(fmt.rate(n.rx_bps), "num"), td(fmt.rate(n.tx_bps), "num"), td(fmt.bytes(n.rx_total), "num"), td(fmt.bytes(n.tx_total), "num"))));

  // ---- Services
  sectionStatus("services", svcLvl, down ? `${down} not active` : "All active");
  document.getElementById("services-list").replaceChildren(...s.services.map(sv =>
    chip(sv.active === "active" ? "good" : sv.active === "failed" ? "critical" : sv.active === "activating" ? "warning" : "neutral",
      `${sv.label}: ${sv.active === "active" ? sv.sub : sv.active}`)));
}

// ------------------------------------------------------------ settings
let settingsConfig = null;

async function loadSettings() {
  try {
    settingsConfig = await (await fetch("api/config", { cache: "no-store" })).json();
    renderSettings(settingsConfig.values);
  } catch (error) {
    document.getElementById("settings-note").textContent = `Settings unavailable (${error.message}).`;
  }
}

function renderSettings(values) {
  const cfg = settingsConfig;
  const editable = cfg.editable;
  for (const group of ["alert", "display"]) {
    document.getElementById(`settings-${group}`).replaceChildren(...cfg.definitions.filter(d => d.group === group).map(d => {
      const input = el("input", { type: "number", id: `set-${d.key}`, name: d.key, min: String(d.min), max: String(d.max),
        step: Number.isInteger(d.default) ? "1" : "0.1", value: String(values[d.key]), "data-saved": String(cfg.values[d.key]) });
      input.disabled = !editable;
      const row = el("div", { class: "setting" }, el("label", { for: input.id, text: d.label }), input,
        el("div", { class: "hint", text: `${d.unit} · default ${d.default} · allowed ${d.min}–${d.max}` }));
      input.addEventListener("input", () => row.classList.toggle("changed", input.value !== input.dataset.saved));
      row.classList.toggle("changed", input.value !== input.dataset.saved);
      return row;
    }));
  }
  ["settings-save", "settings-defaults", "settings-revert"].forEach(id => document.getElementById(id).disabled = !editable);
  sectionStatus("settings", editable ? "good" : "neutral", editable ? "Editable" : "Read-only");
  document.getElementById("settings-note").textContent = editable
    ? `Saving asks for the settings login. Values are stored in ${cfg.file}; the alert service picks them up within a minute.`
    : `Editing is disabled: the web service has no write secret configured. Values are stored in ${cfg.file}.`;
}

function formValues() {
  const out = {};
  for (const input of document.querySelectorAll("#settings-form input[name]")) out[input.name] = Number(input.value);
  return out;
}

document.getElementById("settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  const result = document.getElementById("settings-result");
  const changes = {};
  for (const [key, value] of Object.entries(formValues())) if (value !== settingsConfig.values[key]) changes[key] = value;
  if (!Object.keys(changes).length) { result.className = ""; result.textContent = "Nothing changed."; return; }
  result.className = ""; result.textContent = "Saving…";
  try {
    const response = await fetch("api/config", { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Monitor-Client": "web" }, body: JSON.stringify(changes) });
    const body = await response.json().catch(() => ({}));
    if (response.status === 401) throw new Error("login required or wrong password");
    if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
    settingsConfig.values = body.values;
    renderSettings(body.values);
    result.textContent = body.changed ? `Saved: ${body.changed}` : "Saved.";
  } catch (error) {
    result.className = "error";
    result.textContent = `Not saved: ${error.message}`;
  }
});
document.getElementById("settings-defaults").addEventListener("click", () => {
  const defaults = Object.fromEntries(settingsConfig.definitions.map(d => [d.key, d.default]));
  renderSettings(defaults);
  document.getElementById("settings-result").textContent = "Defaults filled in; press Save to apply.";
});
document.getElementById("settings-revert").addEventListener("click", () => {
  renderSettings(settingsConfig.values);
  document.getElementById("settings-result").textContent = "";
});

async function poll() {
  try {
    const response = await fetch("api/status", { cache: "no-store" });
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const status = await response.json();
    if (status.starting) return;
    lastStatus = status;
    renderStatus(status);
    if (ensureCharts(status)) loadHistory();
    const updated = document.getElementById("updated");
    updated.replaceChildren(el("span", { class: "state-dot" }), `Updated ${new Date(status.time * 1000).toLocaleTimeString()}`);
  } catch (error) {
    const updated = document.getElementById("updated");
    updated.replaceChildren(el("span", { class: "state-dot stale" }), `Connection lost (${error.message})`);
  } finally {
    setTimeout(poll, STATUS_INTERVAL);
  }
}

let resizeTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    const cur = activeTab();
    const groups = cur === "storage" ? ["filesystems", "disks"] : [cur];
    charts.filter(c => groups.includes(c.def.group)).forEach(c => c.draw());
  }, 150);
});
if (window.matchMedia) window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => charts.forEach(c => c.draw()));

initTabs();
switchTab(activeTab(), false);
applyTheme(localStorage.getItem("linux-system-monitor.theme") || "auto");
markRange();
scheduleHistory();
loadSettings();
poll();

fetch("auth/state", {cache:"no-store"}).then(r=>r.ok?r.json():{}).then(s=>{ document.getElementById("account-link").hidden=!s.signedIn; }).catch(()=>{});
