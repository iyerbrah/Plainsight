// Plainsight's chart kit: line, bar (sorted), scatter, histogram, stacked bar and KPI, drawn as SVG with no
// libraries. Each chart takes a spec with its data inline:
//   {type, x, y: [cols], series, title, x_title, y_title, data: {columns, rows}, unit}
// It sizes itself to its container (redrawn on resize, so it reads at 375px), shows exact values in a tooltip
// on hover or keyboard focus, draws in over 450ms (skipped under prefers-reduced-motion), takes its colours from
// --series-1..6, and downloads as a PNG.
(function () {
  "use strict";
  const NS = "http://www.w3.org/2000/svg";
  const MAX_SERIES = 6;
  // Columns whose numbers are labels, not amounts: 2017 should not read "2,017".
  const LABEL_COLUMN = /(^|_)(year|yr|id|zip|code|prefix|month|week|day|hour)($|_)/i;
  const MODIFIERS = new Set(["cool", "small", "home", "air", "fixed", "la", "portable", "christmas", "party", "baby",
    "fashion", "kitchen", "food", "construction", "signaling", "costruction", "industry", "musical", "office", "security",
    "computers", "furniture", "audio", "tablets", "dvds", "cds", "books", "cine", "arts", "market", "agro", "home_appliances"]);

  function svg(tag, attrs, text) {
    const node = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== undefined && v !== null) node.setAttribute(k, v);
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // ------------------------------------------------------------------ words and numbers
  // A category code becomes words: health_beauty -> "health & beauty", bed_bath_table -> "bed, bath & table".
  function humanize(value) {
    if (typeof value !== "string" || !/^[a-z0-9]+(_[a-z0-9]+)+$/.test(value) || /^\d+(_\d+)*$/.test(value)) return value;
    const words = value.split("_");
    if (words.length === 2 && !MODIFIERS.has(words[0])) return `${words[0]} & ${words[1]}`;
    if (words.length === 3 && !MODIFIERS.has(words[0]) && !MODIFIERS.has(words[1])) return `${words[0]}, ${words[1]} & ${words[2]}`;
    return words.join(" ");
  }
  function pretty(column) {
    const words = String(column || "").replace(/_/g, " ").trim();
    return words.charAt(0).toUpperCase() + words.slice(1);
  }
  function cellText(value, column) {
    if (value === null || value === undefined) return "—";
    if (typeof value === "number") return formatNumber(value, column);
    if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}T00:00:00(\.0+)?Z?$/.test(value)) return value.slice(0, 10);
    if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}T/.test(value)) return value.replace("T", " ").replace(/\.0+Z?$/, "");
    return humanize(String(value));
  }
  function formatNumber(value, column) {
    if (typeof value !== "number" || !isFinite(value)) return String(value);
    if (column && LABEL_COLUMN.test(column)) return String(value);
    return value.toLocaleString("en-US", { maximumFractionDigits: Math.abs(value) < 1 ? 4 : 2 });
  }
  function compact(value) {
    const abs = Math.abs(value);
    const trim = (n) => String(+n.toFixed(abs >= 1e3 ? 1 : 2));
    if (abs >= 1e9) return `${trim(value / 1e9)}B`;
    if (abs >= 1e6) return `${trim(value / 1e6)}M`;
    if (abs >= 1e4) return `${trim(value / 1e3)}k`;
    return value.toLocaleString("en-US", { maximumFractionDigits: 2 });
  }
  // One format for every tick on an axis: all in k (or M) once the biggest passes 10,000.
  function tickFormatter(ticks) {
    const top = Math.max(...ticks.map(Math.abs));
    if (top >= 1e7) return (v) => (v ? `${+(v / 1e6).toFixed(2)}M` : "0");
    if (top >= 1e4) return (v) => (v ? `${+(v / 1e3).toFixed(1)}k` : "0");
    return (v) => v.toLocaleString("en-US", { maximumFractionDigits: 2 });
  }
  function niceStep(range, count) {
    const rough = range / count || 1;
    const power = 10 ** Math.floor(Math.log10(rough));
    for (const step of [1, 2, 2.5, 5, 10]) if (step * power >= rough) return step * power;
    return 10 * power;
  }
  function niceScale(lo, hi, count) {
    if (lo === hi) { hi = lo + (lo === 0 ? 1 : Math.abs(lo) * 0.1); lo = lo > 0 ? 0 : lo; }
    const step = niceStep(hi - lo, count || 4);
    const min = Math.floor(lo / step) * step;
    const max = Math.ceil(hi / step) * step;
    const ticks = [];
    for (let v = min; v <= max + step / 2; v += step) ticks.push(+v.toPrecision(12));
    return { min, max, ticks };
  }
  const isTemporalText = (v) => typeof v === "string" && /^\d{4}(-\d{2}){0,2}([ T].*)?$/.test(v);

  // ------------------------------------------------------------------ data -> model
  function model(spec) {
    const data = spec.data || { columns: [], rows: [] };
    const cols = data.columns || [];
    const rows = (data.rows || []).slice(0, 500);
    const idx = (c) => cols.indexOf(c);
    const type = spec.type || "bar";
    if (type === "kpi") {
      const row = rows[0] || [];
      return { type, label: row.length > 1 ? row[0] : (spec.title || pretty(cols[0])), value: row.length > 1 ? row[1] : row[0],
               column: cols[1] || cols[0], unit: spec.unit || "" };
    }
    if (type === "histogram") {
      const xi = spec.x ? Math.max(0, idx(spec.x)) : 0;
      const yi = spec.y && spec.y.length && idx(spec.y[0]) >= 0 ? idx(spec.y[0]) : 1;
      return { type, categories: rows.map((r) => cellText(r[xi], cols[xi])),
               series: [{ name: pretty(cols[yi] || "count"), values: rows.map((r) => (typeof r[yi] === "number" ? r[yi] : null)) }],
               xCol: cols[xi], yCol: cols[yi], temporal: true };
    }
    const xi = Math.max(0, idx(spec.x));
    const ys = (spec.y && spec.y.length ? spec.y : cols.slice(1, 2)).filter((c) => idx(c) >= 0);
    if (type === "scatter") {
      const yi = idx(ys[0]);
      const si = spec.series ? idx(spec.series) : -1;
      const groups = new Map();
      for (const r of rows) {
        if (typeof r[xi] !== "number" || typeof r[yi] !== "number") continue;
        const key = si >= 0 ? cellText(r[si], spec.series) : pretty(ys[0]);
        if (!groups.has(key)) { if (groups.size >= MAX_SERIES) continue; groups.set(key, []); }
        groups.get(key).push({ x: r[xi], y: r[yi], label: r.find((v, i) => typeof v === "string" && i !== si) });
      }
      return { type, groups: [...groups.entries()].map(([name, points]) => ({ name, points })), xCol: cols[xi], yCol: ys[0] };
    }
    const categories = [];
    const seen = new Set();
    for (const r of rows) {
      const key = cellText(r[xi], cols[xi]);
      if (!seen.has(key)) { seen.add(key); categories.push(key); }
    }
    let series = [];
    if (spec.series && idx(spec.series) >= 0) {
      const si = idx(spec.series), yi = idx(ys[0]);
      const names = [...new Set(rows.map((r) => cellText(r[si], spec.series)))].slice(0, MAX_SERIES);
      for (const name of names) {
        const values = new Map(rows.filter((r) => cellText(r[si], spec.series) === name).map((r) => [cellText(r[xi], cols[xi]), r[yi]]));
        series.push({ name, values: categories.map((c) => (typeof values.get(c) === "number" ? values.get(c) : null)) });
      }
    } else {
      for (const y of ys.slice(0, MAX_SERIES)) {
        const yi = idx(y);
        const values = new Map(rows.map((r) => [cellText(r[xi], cols[xi]), r[yi]]));
        series.push({ name: pretty(y), values: categories.map((c) => (typeof values.get(c) === "number" ? values.get(c) : null)) });
      }
    }
    const rawX = rows.map((r) => r[xi]);
    const temporal = rawX.every((v) => isTemporalText(v)) || (rawX.every((v) => typeof v === "number") && LABEL_COLUMN.test(cols[xi] || ""));
    let cats = categories;
    if (type === "bar" && !temporal) {
      // Sorted, biggest first, so the ranking reads top to bottom.
      const order = cats.map((c, i) => i).sort((a, b) => (series[0].values[b] ?? -Infinity) - (series[0].values[a] ?? -Infinity));
      cats = order.map((i) => categories[i]);
      series = series.map((s) => ({ ...s, values: order.map((i) => s.values[i]) }));
    }
    const limit = type === "bar" && !temporal ? 30 : 500;
    return { type, categories: cats.slice(0, limit), series: series.map((s) => ({ ...s, values: s.values.slice(0, limit) })),
             xCol: cols[xi], yCol: ys[0], temporal, horizontal: type === "bar" && !temporal };
  }

  // ------------------------------------------------------------------ drawing
  const charW = (px) => px * 0.6; // monospace-ish average width per character

  function truncate(text, maxChars) {
    text = String(text);
    return text.length > maxChars ? `${text.slice(0, Math.max(1, maxChars - 1))}…` : text;
  }

  function draw(chart, width, animate) {
    const m = chart.model, spec = chart.spec;
    const marks = [];
    const W = Math.max(260, Math.round(width));
    const narrow = W < 480;
    const xTitle = spec.x_title || pretty(m.xCol);
    const yTitle = spec.y_title || (m.series && m.series.length === 1 && !spec.series ? m.series[0].name : pretty(m.yCol));
    let H, root, plot;

    if (m.type === "bar" && m.horizontal) {
      // Horizontal bars: categories down the left, values across, biggest first.
      const n = m.categories.length;
      const groups = m.series.length;
      const rowH = groups > 1 ? 14 * groups + 10 : 26;
      const labelChars = Math.max(6, Math.floor((narrow ? W * 0.4 : Math.min(W * 0.34, 220)) / charW(12)));
      const longest = Math.min(labelChars, Math.max(...m.categories.map((c) => String(c).length), 4));
      const pad = { l: Math.ceil(longest * charW(12)) + 14, r: 56, t: 8, b: 40 };
      H = pad.t + pad.b + n * rowH;
      const all = m.series.flatMap((s) => s.values).filter((v) => v !== null);
      const sc = niceScale(Math.min(0, ...all), Math.max(0, ...all), narrow ? 3 : 5);
      const x = (v) => pad.l + (W - pad.l - pad.r) * ((v - sc.min) / (sc.max - sc.min || 1));
      const fmt = tickFormatter(sc.ticks);
      root = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "chart-svg horizontal" });
      for (const t of sc.ticks) {
        root.append(svg("line", { x1: x(t), x2: x(t), y1: pad.t, y2: H - pad.b, class: "grid" }));
        root.append(svg("text", { x: x(t), y: H - pad.b + 16, "text-anchor": "middle", class: "tick" }, fmt(t)));
      }
      root.append(svg("text", { x: pad.l + (W - pad.l - pad.r) / 2, y: H - 6, "text-anchor": "middle", class: "axis-title" }, yTitle));
      m.categories.forEach((c, i) => {
        const y0 = pad.t + i * rowH;
        const label = svg("text", { x: pad.l - 8, y: y0 + rowH / 2 + 4, "text-anchor": "end", class: "cat" }, truncate(c, labelChars));
        label.append(svg("title", {}, c));
        root.append(label);
        const inner = (rowH - 8) / groups;
        m.series.forEach((s, si) => {
          const v = s.values[i];
          if (v === null) return;
          const rect = svg("rect", { x: Math.min(x(v), x(0)), y: y0 + 4 + inner * si, width: Math.max(1, Math.abs(x(v) - x(0))),
            height: Math.max(2, inner - 2), rx: 2, class: `mark s${si + 1}` });
          root.append(rect);
          if (groups === 1) root.append(svg("text", { x: x(Math.max(v, 0)) + 5, y: y0 + rowH / 2 + 4, class: "val" }, fmt(v)));
          marks.push({ node: rect, label: c, rows: [[s.name, formatNumber(v, m.yCol), si]] });
        });
      });
      root.append(svg("line", { x1: x(0), x2: x(0), y1: pad.t, y2: H - pad.b, class: "axis" }));
    } else if (m.type === "scatter") {
      H = Math.round(Math.min(360, Math.max(240, W * 0.6)));
      const pts = m.groups.flatMap((g) => g.points);
      const xs = niceScale(Math.min(...pts.map((p) => p.x)), Math.max(...pts.map((p) => p.x)), narrow ? 3 : 5);
      const ys = niceScale(Math.min(...pts.map((p) => p.y)), Math.max(...pts.map((p) => p.y)), 4);
      const tickChars = Math.max(...ys.ticks.map((t) => compact(t).length));
      const pad = { l: tickChars * charW(11) + 30, r: 14, t: 10, b: 44 };
      const x = (v) => pad.l + (W - pad.l - pad.r) * ((v - xs.min) / (xs.max - xs.min || 1));
      const y = (v) => pad.t + (H - pad.t - pad.b) * (1 - (v - ys.min) / (ys.max - ys.min || 1));
      root = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "chart-svg" });
      grid(root, ys.ticks, y, pad, W, H);
      const xf = tickFormatter(xs.ticks);
      xs.ticks.forEach((t) => root.append(svg("text", { x: x(t), y: H - pad.b + 16, "text-anchor": "middle", class: "tick" }, xf(t))));
      axisTitles(root, xTitle, spec.y_title || pretty(m.yCol), pad, W, H);
      const r = pts.length > 200 ? 2.5 : 4;
      m.groups.forEach((g, gi) => g.points.forEach((p) => {
        const dot = svg("circle", { cx: x(p.x), cy: y(p.y), r, class: `mark scatter-dot s${gi + 1}` });
        root.append(dot);
        marks.push({ node: dot, label: p.label ? humanize(String(p.label)) : g.name,
                     rows: [[xTitle, formatNumber(p.x, m.xCol), -1], [spec.y_title || pretty(m.yCol), formatNumber(p.y, m.yCol), gi]] });
      }));
    } else {
      // Vertical: line, bar over time, histogram, stacked bar.
      H = Math.round(Math.min(340, Math.max(220, W * 0.52)));
      const n = m.categories.length;
      const stacked = m.type === "stacked_bar";
      let values = m.series.flatMap((s) => s.values).filter((v) => v !== null);
      if (stacked) values = m.categories.map((c, i) => m.series.reduce((a, s) => a + Math.max(0, s.values[i] || 0), 0));
      const sc = niceScale(Math.min(0, ...values), Math.max(0, ...values), 4);
      const tickChars = Math.max(...sc.ticks.map((t) => compact(t).length));
      const maxLabel = Math.max(...m.categories.map((c) => String(c).length), 1);
      const pad = { l: tickChars * charW(11) + 30, r: 12, t: 10, b: 44 };
      const plotW = W - pad.l - pad.r;
      const band = plotW / Math.max(1, n);
      const every = Math.max(1, Math.ceil(n / Math.floor(plotW / Math.max(36, Math.min(maxLabel, 10) * charW(11) + 10))));
      const rotate = band * every < maxLabel * charW(11) + 6;
      if (rotate) pad.b = 44 + Math.min(maxLabel, 14) * charW(11) * 0.6;
      const y = (v) => pad.t + (H - pad.t - pad.b) * (1 - (v - sc.min) / (sc.max - sc.min || 1));
      root = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "chart-svg" });
      grid(root, sc.ticks, y, pad, W, H);
      const cx = (i) => pad.l + band * (i + 0.5);
      m.categories.forEach((c, i) => {
        if (i % every) return;
        const ty = H - pad.b + 16;
        const t = svg("text", rotate ? { x: cx(i), y: ty, "text-anchor": "end", class: "tick", transform: `rotate(-35 ${cx(i)} ${ty})` }
          : { x: cx(i), y: ty, "text-anchor": "middle", class: "tick" }, truncate(c, rotate ? 14 : 12));
        root.append(t);
      });
      axisTitles(root, xTitle, yTitle, pad, W, H);
      if (m.type === "line") {
        m.series.forEach((s, si) => {
          let d = "", pen = false;
          s.values.forEach((v, i) => {
            if (v === null) { pen = false; return; }
            d += `${pen ? "L" : "M"}${cx(i).toFixed(1)},${y(v).toFixed(1)}`;
            pen = true;
          });
          root.append(svg("path", { d, class: `line s${si + 1}`, pathLength: 1 }));
        });
        const showDots = n <= 40;
        m.categories.forEach((c, i) => {
          const rows = m.series.map((s, si) => [s.name, s.values[i] === null ? "—" : formatNumber(s.values[i], m.yCol), si]);
          const top = Math.min(...m.series.map((s) => (s.values[i] === null ? H : y(s.values[i]))));
          const dot = svg("circle", { cx: cx(i), cy: top, r: showDots ? 3 : 0, class: `dot mark s${m.series.findIndex((s) => s.values[i] !== null && y(s.values[i]) === top) + 1}` });
          root.append(dot);
          marks.push({ node: dot, label: c, rows });
        });
        // Hovering anywhere over the plot picks the nearest point.
        const hit = svg("rect", { x: pad.l, y: pad.t, width: plotW, height: H - pad.t - pad.b, class: "hit" });
        hit.addEventListener("pointermove", (e) => {
          const box = root.getBoundingClientRect();
          const px = ((e.clientX - box.left) / box.width) * W;
          chart.activate(Math.max(0, Math.min(n - 1, Math.floor((px - pad.l) / band))), false);
        });
        hit.addEventListener("pointerleave", () => chart.hide());
        root.insertBefore(hit, root.firstChild.nextSibling);
      } else {
        const groups = stacked ? 1 : m.series.length;
        const gap = m.type === "histogram" ? 0.02 : 0.18;
        const inner = (band * (1 - gap * 2)) / groups;
        m.categories.forEach((c, i) => {
          let base = 0;
          m.series.forEach((s, si) => {
            const v = s.values[i];
            if (v === null) return;
            const x0 = pad.l + band * i + band * gap + (stacked ? 0 : inner * si);
            const lo = stacked ? base : 0, hi = stacked ? base + v : v;
            const rect = svg("rect", { x: x0, y: Math.min(y(hi), y(lo)), width: Math.max(1, inner - (m.type === "histogram" ? 0.5 : 1)),
              height: Math.max(0.5, Math.abs(y(hi) - y(lo))), rx: m.type === "histogram" ? 0 : 2, class: `mark s${si + 1}` });
            root.append(rect);
            const rows = stacked ? m.series.map((t, ti) => [t.name, t.values[i] === null ? "—" : formatNumber(t.values[i], m.yCol), ti])
              : [[s.name, formatNumber(v, m.yCol), si]];
            marks.push({ node: rect, label: c, rows });
            if (stacked) base += Math.max(0, v);
          });
        });
        root.append(svg("line", { x1: pad.l, x2: W - pad.r, y1: y(0), y2: y(0), class: "axis" }));
      }
    }

    root.setAttribute("role", "group");
    root.setAttribute("aria-label", chart.describe());
    root.setAttribute("tabindex", "0");
    root.setAttribute("preserveAspectRatio", "xMinYMin meet");
    root.removeAttribute("width");
    root.removeAttribute("height");
    // Each bar or point answers to the pointer and, when there aren't too many, to Tab; arrow keys walk them all.
    const focusable = marks.length <= 40;
    marks.forEach((mk, i) => {
      const aria = `${mk.label}: ${mk.rows.map((r) => (mk.rows.length > 1 || m.series?.length > 1 ? `${r[0]} ${r[1]}` : r[1])).join(", ")}`;
      mk.node.setAttribute("aria-label", aria);
      if (focusable) { mk.node.setAttribute("tabindex", "0"); mk.node.setAttribute("role", "img"); }
      mk.node.addEventListener("pointerenter", () => chart.activate(i, false));
      mk.node.addEventListener("pointerleave", () => chart.hide());
      mk.node.addEventListener("focus", () => chart.activate(i, true));
      mk.node.addEventListener("blur", () => chart.hide());
    });
    chart.marks = marks;
    chart.root = root;
    chart.body.replaceChildren(root, chart.tip);
    if (animate) {
      chart.figure.classList.add("drawing");
      setTimeout(() => chart.figure.classList.remove("drawing"), 700);
    }
  }

  function grid(root, ticks, y, pad, W) {
    const compact = tickFormatter(ticks);
    for (const t of ticks) {
      root.append(svg("line", { x1: pad.l, x2: W - pad.r, y1: y(t), y2: y(t), class: "grid" }));
      root.append(svg("text", { x: pad.l - 6, y: y(t) + 4, "text-anchor": "end", class: "tick" }, compact(t)));
    }
  }
  function axisTitles(root, xTitle, yTitle, pad, W, H) {
    if (xTitle) root.append(svg("text", { x: pad.l + (W - pad.l - pad.r) / 2, y: H - 6, "text-anchor": "middle", class: "axis-title" }, xTitle));
    if (yTitle) {
      const cy = pad.t + (H - pad.t - pad.b) / 2;
      root.append(svg("text", { x: 12, y: cy, "text-anchor": "middle", class: "axis-title", transform: `rotate(-90 12 ${cy})` }, yTitle));
    }
  }

  // ------------------------------------------------------------------ the chart object
  class Chart {
    constructor(spec) {
      this.spec = spec;
      this.model = model(spec);
      this.figure = el("figure", "chart");
      this.drawn = false;
      this.width = 0;
      this.hot = -1;
      const head = el("div", "chart-head");
      head.append(el("figcaption", "chart-title", spec.hideTitle ? "" : (spec.title || "")));  // still in the PNG and label
      const tools = el("div", "chart-tools");
      if (this.model.type !== "kpi") {
        const png = el("button", "", "Download PNG");
        png.type = "button";
        png.addEventListener("click", () => this.download());
        tools.append(png);
      }
      head.append(tools);
      this.body = el("div", "chart-body");
      this.tip = el("div", "chart-tip");
      this.tip.hidden = true;
      this.tip.setAttribute("aria-hidden", "true");
      this.figure.append(head, this.body);
      if (this.model.type === "kpi") { this.kpi(); return; }
      if (this.isEmpty()) { this.body.append(el("p", "caption", "No rows to chart.")); return; }
      const legendSeries = this.model.type === "scatter" ? this.model.groups : this.model.series;
      if (legendSeries.length > 1) {
        const legend = el("ul", "legend");
        legendSeries.forEach((s, i) => {
          const li = el("li");
          const sw = el("i");
          sw.style.background = `var(--series-${i + 1})`;
          li.append(sw, document.createTextNode(s.name));
          legend.append(li);
        });
        this.figure.append(legend);
      }
      this.observe();
      this.body.addEventListener("keydown", (e) => {
        if (!this.marks || !this.marks.length) return;
        const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
        if (!step) { if (e.key === "Escape") this.hide(); return; }
        e.preventDefault();
        this.activate(Math.max(0, Math.min(this.marks.length - 1, (this.hot < 0 ? -step : this.hot) + step)), true);
      });
      this.body.addEventListener("focusout", (e) => { if (!this.body.contains(e.relatedTarget)) this.hide(); });
    }

    isEmpty() {
      const m = this.model;
      return m.type === "scatter" ? !m.groups.length : !m.categories.length || !m.series.length;
    }

    describe() {
      const m = this.model;
      const kind = { line: "Line chart", bar: "Bar chart", scatter: "Scatter plot", histogram: "Histogram", stacked_bar: "Stacked bar chart" }[m.type] || "Chart";
      const n = m.type === "scatter" ? m.groups.reduce((a, g) => a + g.points.length, 0) : m.categories.length;
      return `${kind}${this.spec.title ? `: ${this.spec.title}` : ""}. ${n} ${m.type === "scatter" ? "points" : "values"}; use the arrow keys to read them.`;
    }

    observe() {
      const go = (width) => {
        if (!width || Math.abs(width - this.width) < 24) return;
        this.width = width;
        draw(this, width, !this.drawn && !document.hidden && !matchMedia("(prefers-reduced-motion: reduce)").matches);
        this.drawn = true;
      };
      if ("ResizeObserver" in window) {
        let timer;
        new ResizeObserver((entries) => {
          const w = entries[0].contentRect.width;
          if (!this.drawn) go(w); else { clearTimeout(timer); timer = setTimeout(() => go(w), 120); }
        }).observe(this.body);
      } else {
        requestAnimationFrame(() => go(this.body.clientWidth || 640));
      }
    }

    kpi() {
      const m = this.model;
      const box = el("div", "kpi");
      const value = el("p", "kpi-value", typeof m.value === "number" ? formatNumber(m.value, m.column) : cellText(m.value, m.column));
      if (m.unit) value.append(el("span", "kpi-unit", m.unit));
      box.append(value, el("p", "kpi-label", humanize(String(m.label ?? ""))));
      this.body.append(box);
    }

    activate(i, focused) {
      const mk = this.marks && this.marks[i];
      if (!mk) return;
      if (this.hot >= 0 && this.marks[this.hot]) this.marks[this.hot].node.classList.remove("hot");
      this.hot = i;
      mk.node.classList.add("hot");
      if (focused && mk.node.getAttribute("tabindex") === "0" && document.activeElement !== mk.node) mk.node.focus({ preventScroll: true });
      this.tip.replaceChildren();
      this.tip.append(el("b", "", mk.label));
      for (const [name, value, si] of mk.rows) {
        const line = el("div");
        if (si >= 0) {
          const sw = el("i");
          sw.style.cssText = `display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:6px;background:var(--series-${si + 1})`;
          line.append(sw);
        }
        line.append(document.createTextNode(mk.rows.length > 1 || (this.model.series || []).length > 1 ? `${name}: ${value}` : value));
        this.tip.append(line);
      }
      const box = this.body.getBoundingClientRect();
      const r = mk.node.getBoundingClientRect();
      const horizontal = this.root && this.root.classList.contains("horizontal");
      let left = (horizontal ? r.right : r.left + r.width / 2) - box.left;
      const top = (horizontal ? r.top + r.height / 2 - 4 : r.top) - box.top;
      this.tip.hidden = false;
      const half = this.tip.offsetWidth / 2;
      left = Math.max(half, Math.min(box.width - half, left));
      this.tip.style.left = `${left}px`;
      this.tip.style.top = `${Math.max(this.tip.offsetHeight + 10, top)}px`;
    }

    hide() {
      this.tip.hidden = true;
      if (this.hot >= 0 && this.marks && this.marks[this.hot]) this.marks[this.hot].node.classList.remove("hot");
      this.hot = -1;
    }

    // The SVG with its colours and fonts written in, on a paper background, as a PNG at twice the size.
    download() {
      if (!this.root) return;
      const clone = this.root.cloneNode(true);
      const src = this.root.querySelectorAll("*");
      const dst = clone.querySelectorAll("*");
      src.forEach((node, i) => {
        const cs = getComputedStyle(node);
        const target = dst[i];
        for (const prop of ["fill", "stroke", "stroke-width", "opacity", "fill-opacity", "font-family", "font-size", "font-weight"]) {
          target.style.setProperty(prop, cs.getPropertyValue(prop));
        }
        target.style.setProperty("stroke-dasharray", "none");
        target.style.setProperty("animation", "none");
        target.removeAttribute("tabindex");
      });
      const [, , w, h] = this.root.getAttribute("viewBox").split(" ").map(Number);
      const titleH = this.spec.title ? 30 : 0;
      clone.setAttribute("width", w);
      clone.setAttribute("height", h);
      clone.setAttribute("xmlns", NS);
      const paper = getComputedStyle(this.figure).getPropertyValue("--paper").trim() || "#fbfaf6";
      const ink = getComputedStyle(this.figure).getPropertyValue("--ink").trim() || "#17213a";
      const wrap = svg("svg", { xmlns: NS, width: w + 32, height: h + titleH + 32, viewBox: `0 0 ${w + 32} ${h + titleH + 32}` });
      wrap.append(svg("rect", { width: "100%", height: "100%", fill: paper }));
      if (titleH) wrap.append(svg("text", { x: 16, y: 32, fill: ink, "font-family": "IBM Plex Sans, sans-serif", "font-size": 15, "font-weight": 600 }, this.spec.title));
      const g = svg("g", { transform: `translate(16 ${16 + titleH})` });
      g.append(...clone.childNodes);
      wrap.append(g);
      const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(wrap)], { type: "image/svg+xml" }));
      const img = new Image();
      img.onload = () => {
        const canvas = document.createElement("canvas");
        canvas.width = (w + 32) * 2;
        canvas.height = (h + titleH + 32) * 2;
        const ctx = canvas.getContext("2d");
        ctx.scale(2, 2);
        ctx.drawImage(img, 0, 0);
        URL.revokeObjectURL(url);
        canvas.toBlob((blob) => {
          const a = document.createElement("a");
          a.href = URL.createObjectURL(blob);
          a.download = `${(this.spec.title || "plainsight-chart").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "chart"}.png`;
          document.body.append(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(a.href), 1000);
        }, "image/png");
      };
      img.src = url;
    }
  }

  // An older stored chart event carries no data: build it from its query's rows.
  function withData(spec, sources) {
    if (spec.data && spec.data.columns) return spec;
    const src = sources[spec.query_id || spec.python_id];
    if (!src) return null;
    const table = src.result || src;
    if (!table.columns || !table.rows) return null;
    return { ...spec, data: { columns: table.columns, rows: table.rows } };
  }

  // The replay (replay.js) calls PlainsightCharts.render(host, spec): draw into an element it already has.
  window.PlainsightCharts = {
    render(host, spec) {
      if (spec && !spec.type && spec.chart_type) spec = { ...spec, type: spec.chart_type };
      const figure = new Chart(spec).figure;
      if (host) host.replaceChildren(figure);
      return figure;
    },
  };
  window.PlainCharts = {
    render(spec) { return new Chart(spec).figure; },
    withData, humanize, pretty, cellText, formatNumber, LABEL_COLUMN,
  };
})();
