// The Ask page and shared runs: send a question, draw the agent's steps as they stream in, then the answer
// with its checked claims, chart, table, queries, CSV export and a share link. No framework.

const form = document.getElementById("ask");
const input = document.getElementById("question");
const button = document.getElementById("ask-button");
const results = document.getElementById("results");
const left = document.getElementById("left-count");

const KEYWORDS = /\b(SELECT|FROM|WHERE|GROUP BY|ORDER BY|HAVING|LIMIT|JOIN|LEFT JOIN|INNER JOIN|ON|AS|AND|OR|NOT|IN|IS|NULL|CASE|WHEN|THEN|ELSE|END|DISTINCT|WITH|UNION|ALL|DESC|ASC|BETWEEN|LIKE|OVER|PARTITION BY|COUNT|SUM|AVG|MIN|MAX|ROUND|FILTER)\b/g;
// Columns whose numbers are labels, not amounts: 2017 should not read "2,017".
const LABEL_COLUMN = /(^|_)(year|yr|id|zip|code|prefix|month)($|_)/i;
const SERIES_COLORS = ["#5b3fa6", "#d08a1e", "#22744a", "#c2415d", "#2c7fb8", "#7a7389"];
const STEP_LABELS = {
  list_tables: () => "Listed the tables",
  describe: (a) => `Described ${a.table || "a table"}`,
  sample: (a) => `Looked at sample rows of ${a.table || "a table"}`,
  chart: () => "Drew a chart",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function formatNumber(value, column) {
  if (typeof value !== "number") return value;
  if (column && LABEL_COLUMN.test(column)) return String(value);
  return value.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

function formatCell(value, column) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") return formatNumber(value, column);
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}T00:00:00(\.000)?$/.test(value)) return value.slice(0, 10);
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}T/.test(value)) return value.replace("T", " ").replace(/\.000$/, "");
  return String(value);
}

function prettyLabel(column) {
  const words = String(column).replace(/_/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function copyButton(label, getText) {
  const copy = el("button", "copy", label);
  copy.type = "button";
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(getText());
      copy.textContent = "Copied";
    } catch {
      copy.textContent = "Select and copy";
    }
    setTimeout(() => { copy.textContent = label; }, 1600);
  });
  return copy;
}

function sqlPre(sql) {
  const pre = el("pre", "sql");
  // Escaped first, so only our own <span> tags end up in the HTML.
  pre.innerHTML = escapeHtml(sql).replace(KEYWORDS, '<span class="kw">$1</span>');
  return pre;
}

function icon(kind) {
  const paths = {
    refused: '<circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/>',
    failed: '<path d="M12 3l10 18H2z"/><path d="M12 10v4M12 17.5v.5"/>',
    clarify: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6v.6M12 17v.5"/>',
  };
  const span = el("span", "icon");
  span.innerHTML = `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[kind]}</svg>`;
  return span;
}

function notice(kind, title, detail) {
  const box = el("div", `notice ${kind}`);
  const text = el("div");
  text.append(el("strong", "", title));
  if (detail) text.append(el("p", "", detail));
  box.append(icon(kind), text);
  return box;
}

function table(columns, numeric, rows) {
  const wrap = el("div", "table-wrap");
  const t = el("table");
  const head = el("tr");
  columns.forEach((c, i) => head.append(el("th", numeric[i] ? "num" : "", c)));
  const thead = el("thead");
  thead.append(head);
  t.append(thead);
  const body = t.appendChild(el("tbody"));
  for (const row of rows) {
    const tr = el("tr");
    row.forEach((value, i) => {
      const cls = [numeric[i] ? "num" : "", value === null ? "null" : ""].join(" ").trim();
      tr.append(el("td", cls, formatCell(value, columns[i])));
    });
    body.append(tr);
  }
  wrap.append(t);
  return wrap;
}

// ---------------------------------------------------------------------------
// Charts, drawn as SVG: bars over categories, lines over time, several series either way
// ---------------------------------------------------------------------------
const SVG_NS = "http://www.w3.org/2000/svg";
function svg(tag, attrs, text) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
  if (text !== undefined) node.textContent = text;
  return node;
}

function niceStep(range) {
  // A round step that splits the range into about four gridlines: 1, 2, 2.5 or 5 times a power of ten.
  const rough = range / 4 || 1;
  const power = 10 ** Math.floor(Math.log10(rough));
  for (const step of [1, 2, 2.5, 5, 10]) if (step * power >= rough) return step * power;
  return 10 * power;
}

function compact(value) {
  const abs = Math.abs(value);
  if (abs >= 1e9) return `${+(value / 1e9).toFixed(1)}B`;
  if (abs >= 1e6) return `${+(value / 1e6).toFixed(1)}M`;
  if (abs >= 1e3) return `${+(value / 1e3).toFixed(1)}k`;
  return `${+value.toFixed(2)}`;
}

function seriesFrom(query, spec) {
  const xi = query.columns.indexOf(spec.x);
  const categories = [];
  const seen = new Set();
  for (const row of query.rows) {
    const key = formatCell(row[xi], spec.x);
    if (!seen.has(key)) { seen.add(key); categories.push(key); }
  }
  const series = [];
  if (spec.series) {
    const si = query.columns.indexOf(spec.series);
    const yi = query.columns.indexOf(spec.y[0]);
    const names = [...new Set(query.rows.map((r) => String(r[si])))].slice(0, SERIES_COLORS.length);
    for (const name of names) {
      const values = new Map(query.rows.filter((r) => String(r[si]) === name).map((r) => [formatCell(r[xi], spec.x), r[yi]]));
      series.push({ name, values: categories.map((c) => values.get(c) ?? null) });
    }
  } else {
    for (const y of spec.y.slice(0, SERIES_COLORS.length)) {
      const yi = query.columns.indexOf(y);
      const values = new Map(query.rows.map((r) => [formatCell(r[xi], spec.x), r[yi]]));
      series.push({ name: prettyLabel(y), values: categories.map((c) => values.get(c) ?? null) });
    }
  }
  return { categories: categories.slice(0, 60), series: series.map((s) => ({ ...s, values: s.values.slice(0, 60) })) };
}

function chart(query, spec) {
  const { categories, series } = seriesFrom(query, spec);
  const figure = el("figure", "chart");
  if (spec.title) figure.append(el("figcaption", "chart-title", spec.title));
  if (!categories.length) return figure;
  const W = 640, H = 300, pad = { l: 56, r: 12, t: 12, b: 64 };
  const all = series.flatMap((s) => s.values).filter((v) => typeof v === "number");
  const step = niceStep(Math.max(...all, 0) - Math.min(0, ...all));
  const minV = Math.floor(Math.min(0, ...all) / step) * step;
  const maxV = Math.ceil(Math.max(...all, 0) / step) * step || step;
  const y = (v) => pad.t + (H - pad.t - pad.b) * (1 - (v - minV) / (maxV - minV || 1));
  const band = (W - pad.l - pad.r) / categories.length;
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", class: "chart-svg",
    "aria-label": `${spec.type === "line" ? "Line" : "Bar"} chart of ${series.map((s) => s.name).join(", ")} by ${prettyLabel(spec.x)}` });
  for (let v = minV; v <= maxV + step / 2; v += step) {
    root.append(svg("line", { x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v), class: "grid" }));
    root.append(svg("text", { x: pad.l - 6, y: y(v) + 4, "text-anchor": "end", class: "tick" }, compact(v)));
  }
  const every = Math.ceil(categories.length / 12);
  categories.forEach((c, i) => {
    if (i % every) return;
    const x = pad.l + band * (i + 0.5);
    const label = c.length > 12 ? `${c.slice(0, 11)}…` : c;
    root.append(svg("text", { x, y: H - pad.b + 16, "text-anchor": "end", class: "tick",
      transform: `rotate(-35 ${x} ${H - pad.b + 16})` }, label));
  });
  if (spec.type === "line") {
    series.forEach((s, si) => {
      const points = s.values.map((v, i) => (typeof v === "number" ? `${pad.l + band * (i + 0.5)},${y(v)}` : null)).filter(Boolean);
      root.append(svg("polyline", { points: points.join(" "), fill: "none", stroke: SERIES_COLORS[si], "stroke-width": 2.5,
        "stroke-linejoin": "round", "stroke-linecap": "round" }));
      s.values.forEach((v, i) => {
        if (typeof v !== "number") return;
        const dot = svg("circle", { cx: pad.l + band * (i + 0.5), cy: y(v), r: 3, fill: SERIES_COLORS[si] });
        dot.append(svg("title", {}, `${s.name}, ${categories[i]}: ${formatNumber(v)}`));
        root.append(dot);
      });
    });
  } else {
    const inner = (band * 0.8) / series.length;
    series.forEach((s, si) => {
      s.values.forEach((v, i) => {
        if (typeof v !== "number") return;
        const x = pad.l + band * i + band * 0.1 + inner * si;
        const rect = svg("rect", { x, y: Math.min(y(v), y(0)), width: Math.max(1, inner - 1),
          height: Math.abs(y(v) - y(0)), fill: SERIES_COLORS[si], rx: 2 });
        rect.append(svg("title", {}, `${s.name}, ${categories[i]}: ${formatNumber(v)}`));
        root.append(rect);
      });
    });
  }
  figure.append(root);
  if (series.length > 1) {
    const legend = el("ul", "legend");
    series.forEach((s, si) => {
      const item = el("li", "", s.name);
      item.style.setProperty("--swatch", SERIES_COLORS[si]);
      legend.append(item);
    });
    figure.append(legend);
  }
  return figure;
}

// ---------------------------------------------------------------------------
// One run, drawn from its events (live, or replayed from a stored run)
// ---------------------------------------------------------------------------
class RunView {
  constructor(question, { followUp = true } = {}) {
    this.queries = {};
    this.runId = null;
    this.sourceId = form ? form.dataset.source : null;
    this.followUp = followUp;
    this.node = el("article", "result latest pending");
    const head = el("div", "result-head");
    this.meta = el("span", "result-meta", "");
    head.append(el("h2", "result-q", question), this.meta);
    this.stepsBox = el("details", "steps-box");
    this.stepsBox.open = true;
    this.stepsSummary = el("summary", "", "Working…");
    this.stepList = el("ol", "step-list");
    this.stepsBox.append(this.stepsSummary, this.stepList);
    this.body = el("div", "result-body");
    this.thinking = el("p", "thinking", "Reading the notes and planning…");
    this.body.append(this.thinking);
    this.node.append(head, this.body, this.stepsBox);
  }

  step(text, extra) {
    const item = el("li", "step");
    item.append(el("span", "step-text", text));
    if (extra) item.append(extra);
    this.stepList.append(item);
    this.thinking.textContent = `${text}…`;
    return item;
  }

  queryDetails(q) {
    const box = el("details", "query");
    box.id = `${this.runId || "run"}-${q.id}`;
    const summary = el("summary");
    summary.append(el("span", "qid", q.id), el("span", "", q.purpose || "Query"));
    const meta = q.error ? "failed" : `${q.diagnostics.row_count.toLocaleString("en-US")} rows · ${q.ms} ms`;
    summary.append(el("span", `query-meta${q.error ? " bad" : ""}`, meta));
    box.append(summary);
    const inner = el("div", "query-inner");
    const head = el("div", "sql-head");
    head.append(el("p", "", "SQL"));
    const actions = el("div", "query-actions");
    actions.append(copyButton("Copy", () => q.sql));
    if (!q.error && this.runId) {
      const csv = el("a", "copy", "CSV");
      csv.href = `/r/${this.runId}/${q.id}.csv`;
      csv.setAttribute("download", "");
      actions.append(csv);
    }
    head.append(actions);
    inner.append(head, sqlPre(q.sql));
    if (q.error) {
      inner.append(el("p", "query-error", q.error));
    } else {
      if (q.diagnostics.flags.length) {
        const flags = el("ul", "flags");
        q.diagnostics.flags.forEach((f) => flags.append(el("li", "", f)));
        inner.append(flags);
      }
      if (q.rows.length) inner.append(table(q.columns, q.numeric, q.rows.slice(0, 50)));
      if (q.diagnostics.row_count > 50) inner.append(el("p", "caption", `Showing 50 of ${q.diagnostics.row_count.toLocaleString("en-US")} rows; the CSV has them all.`));
    }
    box.append(inner);
    q.node = box;
    return box;
  }

  handle(event) {
    switch (event.type) {
      case "start":
        this.runId = event.run_id;
        // On a shared run's page, the box at the top always follows up on the latest answer.
        if (form && document.body.classList.contains("shared")) form.dataset.parent = this.runId;
        if (event.cached) this.meta.textContent = "Answered before · no new model calls";
        break;
      case "step":
        if (event.tool !== "run_sql") this.step((STEP_LABELS[event.tool] || (() => event.tool))(event.args || {}));
        break;
      case "query": {
        this.queries[event.id] = event;
        const item = this.step(event.error ? `Query ${event.id} failed` : `Ran ${event.id}: ${event.purpose || "a query"}`);
        item.append(this.queryDetails(event));
        break;
      }
      case "chart":
        break; // drawn with the answer
      case "clarify":
        this.clarify(event);
        break;
      case "answer":
        this.answer(event);
        break;
      case "error":
        this.problem(event.message || "Something went wrong.");
        break;
      case "done":
        this.done(event);
        break;
      case "left":
        setLeft(event.left);
        break;
      default:
        break;
    }
  }

  clarify(event) {
    this.node.classList.remove("pending");
    this.body.replaceChildren(notice("clarify", event.question, "Pick one, or type your own answer above."));
    const options = el("div", "chips options");
    for (const option of event.options) {
      const chip = el("button", "chip", option);
      chip.type = "button";
      chip.addEventListener("click", () => ask(option, this.runId));
      options.append(chip);
    }
    this.body.append(options);
    if (form && this.runId) form.dataset.parent = this.runId;
  }

  answer(a) {
    this.node.classList.remove("pending");
    this.body.replaceChildren();
    if (a.cannot_answer) {
      this.body.append(notice("refused", "This data can't answer that.", a.summary));
    } else {
      this.body.append(el("p", "summary", a.summary));
    }
    if (a.claims.length) {
      const list = el("ul", "claims");
      for (const c of a.claims) {
        const item = el("li", `claim ${c.status.replace(" ", "-")}`);
        item.append(el("span", "claim-text", c.text));
        const badge = el("a", "badge", c.status === "checked" ? `✓ ${c.query_id}` : c.status === "no numbers" ? c.query_id : `not checked · ${c.query_id}`);
        badge.href = `#${this.runId || "run"}-${c.query_id}`;
        badge.title = c.status === "checked" ? "Every number in this claim appears in this query's result"
          : c.status === "no numbers" ? "No numbers to check in this claim" : "A number in this claim isn't in the cited query's result";
        badge.addEventListener("click", () => {
          const q = this.queries[c.query_id];
          if (q && q.node) { this.stepsBox.open = true; q.node.open = true; }
        });
        item.append(badge);
        list.append(item);
      }
      this.body.append(list);
    }
    const q = a.answer_query_id ? this.queries[a.answer_query_id] : null;
    if (q && !q.error) {
      if (a.chart) this.body.append(chart(q, a.chart));
      if (q.rows.length === 1 && q.columns.length === 1) {
        const value = el("p", "value");
        value.append(el("mark", "", formatCell(q.rows[0][0], q.columns[0])));
        this.body.append(el("p", "value-label", prettyLabel(q.columns[0])), value);
      } else if (q.rows.length) {
        this.body.append(table(q.columns, q.numeric, q.rows.slice(0, 50)));
      }
    }
    for (const [title, items] of [["Assumptions", a.assumptions], ["Caveats", a.caveats]]) {
      if (!items || !items.length) continue;
      const box = el("div", "notes-list");
      box.append(el("p", "sql-label", title));
      const ul = el("ul");
      items.forEach((i) => ul.append(el("li", "", i)));
      box.append(ul);
      this.body.append(box);
    }
  }

  problem(message) {
    this.node.classList.remove("pending");
    this.body.replaceChildren(el("p", "banner", message));
  }

  done(event) {
    this.node.classList.remove("pending");
    const steps = this.stepList.children.length;
    this.stepsSummary.textContent = `How I got this: ${steps} step${steps === 1 ? "" : "s"}`;
    this.stepsBox.open = false;
    if (!this.meta.textContent) {
      this.meta.textContent = `${(event.latency_ms / 1000).toFixed(1)} s · ${event.steps} tool call${event.steps === 1 ? "" : "s"} · ${money(event.cost_usd)}`;
    }
    if (event.status === "running" || event.status === "error") return;
    this.actions();
  }

  actions() {
    if (!this.runId) return;
    const bar = el("div", "run-actions");
    const share = `${location.origin}/r/${this.runId}`;
    bar.append(copyButton("Copy share link", () => share));
    const open = el("a", "copy", "Open");
    open.href = `/r/${this.runId}`;
    bar.append(open);
    if (this.followUp && form) {
      const follow = el("button", "copy", "Follow up on this");
      follow.type = "button";
      follow.addEventListener("click", () => {
        form.dataset.parent = this.runId;
        input.placeholder = "Ask a follow-up, like “now split that by state”";
        input.focus();
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
      bar.append(follow);
    }
    if (this.sourceId && this.sourceId !== "olist") bar.append(this.correctionBox());
    this.node.append(bar);
  }

  correctionBox() {
    const box = el("details", "correction");
    box.append(el("summary", "", "Correct this answer"));
    const area = el("textarea");
    area.rows = 2;
    area.maxLength = 500;
    area.placeholder = "For example: revenue should exclude canceled orders";
    const send = el("button", "copy", "Suggest a rule for the notes");
    send.type = "button";
    const out = el("div", "caption");
    send.addEventListener("click", async () => {
      send.disabled = true;
      out.textContent = "Thinking…";
      try {
        const r = await fetch(`/api/runs/${this.runId}/correction`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ correction: area.value }),
        });
        const data = await r.json();
        if (!r.ok) { out.textContent = data.error || "Couldn't do that."; return; }
        if (!data.proposal) { out.textContent = "That doesn't look like a rule about the data, so the notes stay as they are."; return; }
        out.replaceChildren(el("pre", "proposal", data.proposal));
        const link = el("a", "copy", "Review and add it to the notes");
        link.href = `/sources/${this.sourceId}?add=${encodeURIComponent(data.proposal)}#notes`;
        out.append(link);
      } catch {
        out.textContent = "Couldn't reach Plainsight.";
      } finally {
        send.disabled = false;
      }
    });
    box.append(area, send, out);
    return box;
  }
}

function money(usd) {
  if (!usd) return "$0";
  return usd < 0.01 ? `$${usd.toPrecision(2)}` : `$${usd.toFixed(3)}`;
}

function setLeft(count) {
  if (left && typeof count === "number") {
    left.textContent = `${count} question${count === 1 ? "" : "s"} left this hour`;
  }
}

async function ask(question, parentId) {
  question = question.trim();
  if (!question || button.disabled) return;
  document.body.classList.add("asked");
  results.querySelectorAll(".result.latest").forEach((r) => r.classList.remove("latest"));
  const view = new RunView(question);
  results.prepend(view.node);
  window.scrollTo({ top: 0, behavior: "smooth" });
  button.disabled = true;
  const parent = parentId || form.dataset.parent || null;
  delete form.dataset.parent;
  input.value = "";
  input.placeholder = "Ask another question";

  try {
    const response = await fetch("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, source_id: form.dataset.source, parent_id: parent }),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      view.problem(typeof data.error === "string" ? data.error
        : response.status === 422 ? "Please keep the question under 300 characters."
        : "Something went wrong on our side. Please try again.");
      return;
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newline;
      while ((newline = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, newline).trim();
        buffer = buffer.slice(newline + 1);
        if (line) view.handle(JSON.parse(line));
      }
    }
    if (view.node.classList.contains("pending")) view.problem("The answer stopped part-way. Please try again.");
  } catch {
    view.problem("Couldn't reach Plainsight. Check your connection and try again.");
  } finally {
    button.disabled = false;
  }
}

if (form) {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    ask(input.value);
  });
}

document.querySelectorAll(".chip[data-question]").forEach((chip) => {
  chip.addEventListener("click", () => {
    if (button.disabled) return; // one question at a time
    ask(chip.dataset.question);
  });
});

// A shared run (/r/<id>): replay the stored events, oldest turn at the bottom like a live conversation.
const stored = document.getElementById("stored-runs");
if (stored) {
  const runs = JSON.parse(stored.textContent);
  for (const events of runs) {
    const start = events.find((e) => e.type === "start");
    const view = new RunView(start ? start.question : "");
    for (const e of events) view.handle(e);
    results.prepend(view.node);
  }
  results.querySelectorAll(".result").forEach((r, i) => r.classList.toggle("latest", i === 0));
}

// /?q=... asks that question straight away.
const shared = new URLSearchParams(location.search).get("q");
if (shared && form && !stored) ask(shared);
