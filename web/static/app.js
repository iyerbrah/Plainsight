// The workbench: a notebook of finding cards in the middle, the data on the left, the receipts (every query,
// check and Python step) on the right. Asks stream in as NDJSON events; each ask continues the thread until
// "New topic". Shared runs (/r/<id>) replay their stored events. Charts come from charts.js. No framework.

const $ = (id) => document.getElementById(id);
const bench = $("workbench");
const form = $("ask");
const input = $("question");
const button = $("ask-button");
const stream = $("stream");
const receiptsBody = $("receipts-body");
const emptyState = $("empty");
const threadLine = $("thread-line");
const threadQ = $("thread-q");
const scrim = $("scrim");
const Charts = window.PlainCharts;
const firstPlaceholder = input ? input.placeholder : "";
const narrowScreen = window.matchMedia("(max-width: 1199px)");

const state = {
  sourceId: form ? form.dataset.source : bench && bench.dataset.source,
  parent: form && form.dataset.parent ? form.dataset.parent : null,
  parentQuestion: "",
  thread: null,
  busy: false,
  groups: 0,
};

const KEYWORDS = /\b(SELECT|FROM|WHERE|GROUP BY|ORDER BY|HAVING|LIMIT|JOIN|LEFT JOIN|INNER JOIN|ON|AS|AND|OR|NOT|IN|IS|NULL|CASE|WHEN|THEN|ELSE|END|DISTINCT|WITH|UNION|ALL|DESC|ASC|BETWEEN|LIKE|OVER|PARTITION BY|COUNT|SUM|AVG|MIN|MAX|ROUND|FILTER)\b/g;
const NUMBER = /(?<![\w.\-−/])(?:R\$\s?|\$)?[-−]?\d[\d,]*(?:\.\d+)?(?!\d|[\-−/]\d)(?:\s?%|\s?(?:pp|k|M|B)\b)?/g; // not inside dates or ranges
const YEAR = /^(19|20)\d\d$/;
const STEP_LABELS = {
  list_tables: () => "Listing the tables",
  describe: (a) => `Describing ${a.table || "a table"}`,
  sample: (a) => `Looking at sample rows of ${a.table || "a table"}`,
  run_sql: () => "Running a query",
  chart: () => "Drawing a chart",
};

// ---------------------------------------------------------------------------- small helpers
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}
function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}
function plural(n, word, many) { return `${n.toLocaleString("en-US")} ${n === 1 ? word : many || `${word}s`}`; }
function money(usd) {
  if (!usd) return "$0";
  return usd < 0.01 ? `$${usd.toPrecision(2)}` : `$${usd.toFixed(3)}`;
}
function copyButton(label, getText, className = "copy") {
  const copy = el("button", className, label);
  copy.type = "button";
  copy.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(getText()); copy.textContent = "Copied"; } catch { copy.textContent = "Select and copy"; }
    setTimeout(() => { copy.textContent = label; }, 1600);
  });
  return copy;
}
function sqlPre(sql) {
  const pre = el("pre", "sql");
  pre.innerHTML = escapeHtml(sql).replace(KEYWORDS, '<span class="kw">$1</span>'); // escaped first: only our spans
  return pre;
}
// Receipts show values as the query returned them; cards show category codes as words.
function table(columns, numeric, rows, raw = false) {
  const wrap = el("div", "table-wrap");
  const t = el("table");
  const head = el("tr");
  columns.forEach((c, i) => head.append(el("th", numeric && numeric[i] ? "num" : "", c)));
  const thead = el("thead");
  thead.append(head);
  t.append(thead);
  const body = t.appendChild(el("tbody"));
  for (const row of rows) {
    const tr = el("tr");
    row.forEach((value, i) => {
      const cls = [numeric && numeric[i] ? "num" : "", value === null ? "null" : ""].join(" ").trim();
      const text = raw && typeof value === "string" ? value : Charts.cellText(value, columns[i]);
      tr.append(el("td", cls, text));
    });
    body.append(tr);
  }
  wrap.append(t);
  return wrap;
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
function setLeft(count) {
  const left = $("left-count");
  if (left && typeof count === "number") left.textContent = `${plural(count, "question")} left this hour`;
}
function claimStatus(status) {
  // Older runs said "not checked" and "no numbers".
  if (status === "not checked") return "unmatched";
  if (status === "no numbers") return "unchecked";
  return status || "unchecked";
}
function numbersIn(text) {
  return (String(text).match(NUMBER) || []).map((n) => n.replace(/\s+/g, "")).filter((n) => !YEAR.test(n));
}

// Prose: category codes become words, checked numbers are bold with a small check; the rest stay plain (the Check receipt
// lists every claim with its status).
function proseHtml(text, claims, categories) {
  let raw = String(text || "");
  for (const code of categories) raw = raw.replace(new RegExp(`\\b${code}\\b`, "g"), Charts.humanize(code));
  const checked = new Set(), unmatched = new Set();
  for (const c of claims || []) {
    const s = claimStatus(c.status);
    for (const n of numbersIn(c.text)) (s === "checked" ? checked : s === "unmatched" ? unmatched : new Set()).add(n);
  }
  let html = "", last = 0;
  for (const m of raw.matchAll(NUMBER)) {
    const key = m[0].replace(/\s+/g, "");
    const bound = /[<>≤≥]\s*$/.test(raw.slice(Math.max(0, m.index - 3), m.index));  // "p < 0.001" is a threshold
    const cls = checked.has(key) && !bound ? "checked" : null;
    if (!cls) continue;
    html += escapeHtml(raw.slice(last, m.index));
    html += `<mark class="checked" title="Checked against its query">${escapeHtml(m[0])}`
      + `<span class="tick" aria-hidden="true">✓</span><span class="sr-only"> (checked)</span></mark>`;
    last = m.index + m[0].length;
  }
  return html + escapeHtml(raw.slice(last));
}
function categoryCodes(tables) {
  const codes = new Set();
  for (const t of tables) for (const row of (t && t.rows) || []) for (const v of row) {
    if (typeof v === "string" && /^[a-z0-9]+(_[a-z0-9]+)+$/.test(v)) codes.add(v);
  }
  return [...codes].sort((a, b) => b.length - a.length);
}
function humanizeSpec(spec) {
  if (!spec || !spec.data) return spec;
  return { ...spec, title: spec.title ? spec.title.replace(/\b[a-z0-9]+(_[a-z0-9]+)+\b/g, (w) => Charts.humanize(w)) : spec.title };
}

// ---------------------------------------------------------------------------- panels
function openPanel(name) {
  if (!narrowScreen.matches) return;
  document.body.classList.remove("rail-open", "receipts-open");
  document.body.classList.add(`${name}-open`);
  if (scrim) scrim.hidden = false;
}
function closePanels() {
  document.body.classList.remove("rail-open", "receipts-open");
  if (scrim) scrim.hidden = true;
}
document.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", () => openPanel(b.dataset.open)));
document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", closePanels));
if (scrim) scrim.addEventListener("click", closePanels);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closePanels(); });

// ---------------------------------------------------------------------------- receipts
function receiptGroup(title) {
  if (!receiptsBody) return el("div");
  const empty = $("receipts-empty");
  if (empty) empty.remove();
  const group = el("section", "receipt-group");
  group.append(el("h3", "", title));
  const list = el("div");
  group.append(list);
  receiptsBody.append(group);
  return list;
}
function receipt(list, key, name, meta, bad) {
  const box = el("details", "receipt");
  box.id = key;
  const summary = el("summary");
  summary.append(el("span", "name", name));
  if (meta) summary.append(el("span", `meta-r${bad ? " bad" : ""}`, meta));
  box.append(summary);
  const inner = el("div", "receipt-inner");
  box.append(inner);
  list.append(box);
  return inner;
}
function showReceipt(key) {
  const box = document.getElementById(key);
  if (!box) return;
  box.open = true;
  openPanel("receipts");
  box.scrollIntoView({ block: "nearest", behavior: "smooth" });
  box.classList.add("flash");
  setTimeout(() => box.classList.remove("flash"), 1200);
}

// ---------------------------------------------------------------------------- exports
// A plain link that still works without JavaScript; with it, the file is fetched first so a refusal (the rate
// limit, an expired upload) shows its own message next to the button instead of a bare error page.
function exportLink(label, href, filename, note) {
  const link = el("a", "copy", label);
  link.href = href;
  link.addEventListener("click", async (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    if (link.getAttribute("aria-busy") === "true") return;
    link.setAttribute("aria-busy", "true");
    link.textContent = "Preparing…";
    note.hidden = true;
    try {
      const response = await fetch(href);
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        note.textContent = typeof data.error === "string" ? data.error
          : response.status === 429 ? "Too many downloads just now. Please try again in a few minutes."
          : "That download didn't work. Please try again.";
        note.hidden = false;
        return;
      }
      const blob = await response.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      const named = /filename="?([^";]+)"?/.exec(response.headers.get("content-disposition") || "");
      a.download = named ? named[1] : filename;
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    } catch {
      note.textContent = "Couldn't reach Plainsight. Check your connection and try again.";
      note.hidden = false;
    } finally {
      link.textContent = label;
      link.removeAttribute("aria-busy");
    }
  });
  return link;
}

// ---------------------------------------------------------------------------- one run
class RunView {
  constructor(question, { insightMode = false } = {}) {
    const calm = document.hidden;
    this.question = question;
    this.key = `g${++state.groups}`;
    this.queries = {};
    this.pythons = {};
    this.order = [];
    this.charts = [];
    this.runId = null;
    this.model = bench ? bench.dataset.model : "";
    this.sawProgress = false;
    this.finished = false;
    this.insightMode = insightMode;
    this.list = null;

    this.node = el("article", calm ? "finding pending" : "finding enter pending");
    const asked = el("p", "asked-line");
    asked.hidden = true; // shown once the answer has its own title
    asked.append(el("span", "", "Asked"), el("span", "q", question));
    this.title = el("h2", "finding-title", question);
    this.progress = el("p", "progress", "Reading the notes and planning");
    this.progress.setAttribute("aria-live", "polite");
    this.body = el("div", "finding-body");
    this.foot = el("div", "card-foot");
    this.foot.hidden = true;
    this.hood = el("p", "hood-meta hood-only");
    this.asked = asked;
    this.node.append(asked, this.title, this.progress, this.body, this.hood, this.foot);
  }

  receipts() {
    if (!this.list) this.list = receiptGroup(this.question);
    return this.list;
  }
  receiptKey(id) { return `rc-${this.key}-${id}`; }
  label(id) {
    const q = this.queries[id] || this.pythons[id];
    return q ? q.label : id;
  }

  setProgress(text) {
    this.progress.hidden = false;
    this.progress.textContent = text;
  }

  addQuery(q) {
    const n = Object.keys(this.queries).length + 1;
    q.label = `Query ${n} · ${q.title || q.purpose || "a query"}`;
    this.queries[q.id] = q;
    this.order.push(q.id);
    const rows = q.diagnostics ? q.diagnostics.row_count : (q.rows || []).length;
    const inner = receipt(this.receipts(), this.receiptKey(q.id), q.label, q.error ? "failed" : `${plural(rows, "row")} · ${q.ms} ms`, !!q.error);
    if (q.purpose && q.title) inner.append(el("p", "caption", q.purpose));
    const actions = el("div", "query-actions");
    actions.append(copyButton("Copy SQL", () => q.sql));
    inner.append(sqlPre(q.sql));
    if (q.error) {
      inner.append(el("p", "query-error", q.error));
    } else {
      const flags = (q.diagnostics && q.diagnostics.flags) || [];
      if (flags.length) {
        const ul = el("ul", "flags");
        flags.forEach((f) => ul.append(el("li", "", f)));
        inner.append(ul);
      }
      if (q.rows && q.rows.length) inner.append(table(q.columns, q.numeric, q.rows.slice(0, 20), true));
      if (rows > 20) inner.append(el("p", "caption", `First 20 of ${plural(rows, "row")}${this.runId ? "; the CSV has them all" : ""}.`));
      this.csvSlot = actions;
      q.actions = actions;
    }
    inner.append(actions);
    if (!this.sawProgress) this.setProgress(q.error ? `${q.label} failed; trying again` : `Ran ${q.label}`);
  }

  addPython(p) {
    const n = Object.keys(this.pythons).length + 1;
    p.label = `Python ${n} · ${p.title || p.purpose || "a step"}`;
    this.pythons[p.id] = p;
    this.order.push(p.id);
    const inner = receipt(this.receipts(), this.receiptKey(p.id), p.label, p.error ? "failed" : `${p.ms || 0} ms`, !!p.error);
    if (p.purpose && p.title) inner.append(el("p", "caption", p.purpose));
    if (p.inputs && p.inputs.length) inner.append(el("p", "caption", `Reads ${p.inputs.map((id) => this.label(id)).join(", ")}`));
    const pre = el("pre", "code", p.code || "");
    inner.append(pre);
    const actions = el("div", "query-actions");
    actions.append(copyButton("Copy code", () => p.code || ""));
    inner.append(actions);
    if (p.stdout) inner.append(el("pre", "stdout", p.stdout));
    if (p.error) inner.append(el("p", "query-error", p.error));
    if (p.result && p.result.rows && p.result.rows.length) inner.append(table(p.result.columns, null, p.result.rows.slice(0, 20), true));
    if (!this.sawProgress) this.setProgress(`Ran ${p.label}`);
  }

  handle(event) {
    switch (event.type) {
      case "start":
        this.runId = event.run_id;
        if (event.model) this.model = event.model;
        if (event.cached) this.cached = true;
        break;
      case "progress":
        this.sawProgress = true;
        this.setProgress(event.text);
        break;
      case "step":
        if (!this.sawProgress && event.tool !== "run_sql" && event.tool !== "final_answer") {
          this.setProgress((STEP_LABELS[event.tool] || (() => "Working"))(event.args || {}));
        }
        break;
      case "query": this.addQuery(event); break;
      case "python": this.addPython(event); break;
      case "chart":
        // The event's own "type" is "chart"; the chart's type is chart_type (or inside event.chart).
        this.charts.push(event.chart || { ...event, type: event.chart_type || "bar" });
        break;
      case "line":
      case "bar":
        // Older stored runs: the spec was spread into the event, so its type is the chart type.
        if (event.query_id) this.charts.push(event);
        break;
      case "delta": this.delta(event.text || ""); break;
      case "revise":
        // The draft named numbers no result holds: it goes back to be worked out, so take the streamed draft away.
        if (this.streaming) { this.streaming.remove(); this.streaming = null; }
        break;
      case "clarify": this.clarify(event); break;
      case "answer": this.answer(event); break;
      case "error": this.problem(event.message || "Something went wrong."); break;
      case "done": this.done(event); break;
      case "left": setLeft(event.left); break;
      default: break;
    }
  }

  delta(text) {
    if (!this.streaming) {
      this.streaming = el("p", "summary streaming");
      this.body.append(this.streaming);
    }
    this.streaming.textContent += text;
  }

  // The result an answer points at: a query's rows, or a Python step's result table.
  resultOf(id) {
    if (!id) return null;
    if (this.queries[id]) return this.queries[id];
    const p = this.pythons[id];
    if (!p || p.error || !p.result || !p.result.columns) return null;
    return { columns: p.result.columns, rows: p.result.rows || [], label: p.label,
             numeric: (p.result.rows && p.result.rows[0] || []).map((v) => typeof v === "number") };
  }

  sources() {
    const out = {};
    for (const [id, q] of Object.entries(this.queries)) if (!q.error) out[id] = { columns: q.columns, rows: q.rows };
    for (const [id, p] of Object.entries(this.pythons)) if (p.result) out[id] = p.result;
    return out;
  }

  chartsFor(a) {
    let specs = a.charts && a.charts.length ? a.charts : this.charts.length ? this.charts : a.chart ? [a.chart] : [];
    const seen = new Set();
    specs = specs.filter((s) => {
      const k = JSON.stringify([s.type, s.query_id, s.python_id, s.x, s.y, s.series, s.title]);
      if (seen.has(k)) return false;
      seen.add(k);
      return true;
    });
    const src = this.sources();
    return specs.map((s) => Charts.withData(s, src)).filter(Boolean).map(humanizeSpec);
  }

  clarify(event) {
    this.node.classList.remove("pending");
    this.progress.hidden = true;
    this.title.textContent = "A quick question first";
    this.body.replaceChildren(notice("clarify", event.question, "Pick one, or type your own answer below."));
    const options = el("div", "chips options");
    for (const option of event.options || []) {
      const chip = el("button", "chip", option);
      chip.type = "button";
      chip.addEventListener("click", () => ask(option));
      options.append(chip);
    }
    this.body.append(options);
  }

  answer(a) {
    this.node.classList.remove("pending");
    this.progress.hidden = true;
    this.body.replaceChildren();
    this.streaming = null;
    if (a.title && a.title !== this.question) { this.title.textContent = a.title; this.asked.hidden = false; }
    const claims = (a.claims || []).map((c) => ({ ...c, status: claimStatus(c.status) }));
    const tables = [...Object.values(this.queries), ...Object.values(this.pythons).map((p) => p.result)];
    const codes = categoryCodes(tables);

    if (a.cannot_answer) {
      this.body.append(notice("refused", "This data can't answer that.", a.summary));
    } else {
      // Charts first, then the prose.
      const specs = this.chartsFor(a);
      const q = this.resultOf(a.answer_query_id);
      if (!specs.length && q && !q.error && q.rows && q.rows.length === 1 && q.columns.length === 1 && typeof q.rows[0][0] === "number") {
        specs.push({ type: "kpi", data: { columns: ["label", q.columns[0]], rows: [[Charts.pretty(q.columns[0]), q.rows[0][0]]] } });
      }
      specs.forEach((spec) => this.body.append(Charts.render(spec)));
      const summary = el("p", "summary");
      summary.innerHTML = proseHtml(a.summary, claims, codes);
      this.body.append(summary);
      if (q && !q.error && q.rows && q.rows.length && !(q.rows.length === 1 && q.columns.length === 1)) {
        const peek = el("details", "data-peek");
        peek.open = !specs.length;
        peek.append(el("summary", "", `Data · ${q.label} · ${plural(q.diagnostics ? q.diagnostics.row_count : q.rows.length, "row")}`));
        peek.append(table(q.columns, q.numeric, q.rows.slice(0, 50)));
        this.body.append(peek);
      }
    }

    // How many numbers were checked against their queries. Every claim, matched or not, is listed in the Check
    // receipt; the card itself only reports what was checked.
    let checked = 0;
    for (const c of claims) {
      const n = Math.max(1, numbersIn(c.text).length);
      if (c.status === "checked") checked += n;
    }
    if (checked) {
      const line = el("div", "claim-status");
      line.append(el("span", "ok", `${plural(checked, "number")} checked against ${checked === 1 ? "its query" : "their queries"}.`));
      this.body.append(line);
    }
    for (const [title, items] of [["Assumptions", a.assumptions], ["Caveats", a.caveats]]) {
      if (!items || !items.length) continue;
      const box = el("div", "quiet");
      box.append(el("h3", "", title));
      const ul = el("ul");
      items.forEach((i) => ul.append(el("li", "", i)));
      box.append(ul);
      this.body.append(box);
    }

    // Under the hood: the SQL inline.
    const used = this.order.filter((id) => this.queries[id] && !this.queries[id].error);
    if (used.length) {
      const inline = el("details", "inline-sql hood-only");
      inline.append(el("summary", "", `SQL · ${plural(used.length, "query", "queries")}`));
      used.forEach((id) => { inline.append(el("p", "caption", this.queries[id].label), sqlPre(this.queries[id].sql)); });
      this.body.append(inline);
    }

    // The check, in the receipts.
    if (claims.length) {
      const inner = receipt(this.receipts(), this.receiptKey("check"), `Check · ${plural(checked, "number")} checked`, "", false);
      const ul = el("ul", "check-list");
      for (const c of claims) {
        const li = el("li", c.status, c.text);
        li.append(document.createTextNode(" "), el("span", "cite", this.label(c.query_id)));
        if (claimStatus(c.status) !== "checked") {
          li.append(document.createTextNode(" "), el("span", "cite", claimStatus(c.status) === "unmatched"
            ? "· not found in that result" : "· not pinned to one cell"));
        }
        ul.append(li);
      }
      inner.append(ul);
      this.checkLine = { checked };
    }

    // Footer: the receipts this answer cites.
    const cited = [...new Set([a.answer_query_id, ...claims.map((c) => c.query_id)].filter((id) => id && (this.queries[id] || this.pythons[id])))];
    for (const id of cited) {
      const chip = el("button", "qchip", this.label(id));
      chip.type = "button";
      chip.addEventListener("click", () => showReceipt(this.receiptKey(id)));
      this.foot.append(chip);
    }
    if (claims.length && checked) {
      const chip = el("button", "qchip", `${plural(checked, "number")} checked`);
      chip.type = "button";
      chip.addEventListener("click", () => showReceipt(this.receiptKey("check")));
      this.foot.append(chip);
    }
    this.foot.hidden = !this.foot.children.length;
  }

  problem(message) {
    this.node.classList.remove("pending");
    this.progress.hidden = true;
    this.finished = true;
    this.body.replaceChildren(el("p", "banner", message));
  }

  done(event) {
    this.node.classList.remove("pending");
    this.progress.hidden = true;
    this.finished = true;
    const bits = [this.model, this.cached ? "answered before, no new model calls" : money(event.cost_usd)];
    if (!this.cached) {
      bits.push(`${(event.input_tokens || 0).toLocaleString("en-US")} in / ${(event.output_tokens || 0).toLocaleString("en-US")} out tokens`);
      const py = Object.keys(this.pythons).length;
      bits.push(`${plural(event.steps || 0, "tool call")}: ${plural(Object.keys(this.queries).length, "query", "queries")}${py ? `, ${plural(py, "Python step")}` : ""}`);
      if (event.latency_ms) bits.push(`${(event.latency_ms / 1000).toFixed(1)} s`);
    }
    this.hood.textContent = bits.filter(Boolean).join(" · ");
    if (event.status === "error" || event.status === "running" || !this.runId) return;
    this.okay = true;
    for (const [id, q] of Object.entries(this.queries)) {
      if (q.error || !q.actions) continue;
      const csv = el("a", "copy", "CSV");
      csv.href = `/r/${this.runId}/${id}.csv`;
      csv.setAttribute("download", "");
      q.actions.append(csv);
    }
    this.actions();
  }

  actions() {
    const spacer = el("span", "foot-spacer");
    this.foot.append(spacer);
    if (form && !this.insightMode) {
      const follow = el("button", "copy", "Follow up");
      follow.type = "button";
      follow.addEventListener("click", () => {
        continueFrom(this.runId, this.question, this.node.closest(".thread"));
        input.focus();
      });
      this.foot.append(follow);
    }
    const note = el("p", "caption export-note");
    note.setAttribute("aria-live", "polite");
    note.hidden = true;
    const nb = exportLink("Download notebook", `/r/${this.runId}/notebook`, `plainsight-${this.runId}.zip`, note);
    const pdf = exportLink("PDF report", `/r/${this.runId}/report.pdf`, `plainsight-${this.runId}.pdf`, note);
    this.foot.append(nb, pdf, copyButton("Copy link", () => `${location.origin}/r/${this.runId}`), note);
    if (state.sourceId && bench && bench.dataset.example !== "true") this.foot.append(this.correctionBox());
    this.foot.hidden = false;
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
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ correction: area.value }),
        });
        const data = await r.json();
        if (!r.ok) { out.textContent = data.error || "Couldn't do that."; return; }
        if (!data.proposal) { out.textContent = "That doesn't look like a rule about the data, so the notes stay as they are."; return; }
        out.replaceChildren(el("pre", "proposal", data.proposal));
        const link = el("a", "copy", "Review and add it to the notes");
        link.href = `/sources/${state.sourceId}?add=${encodeURIComponent(data.proposal)}#notes`;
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

// ---------------------------------------------------------------------------- threads
function paintThread() {
  if (!threadLine) return;
  threadLine.hidden = !state.parent;
  if (threadQ) threadQ.textContent = state.parentQuestion;
  if (input) input.placeholder = state.parent ? "Ask a follow-up, like “now split that by state”" : firstPlaceholder;
}
function continueFrom(runId, question, threadNode) {
  state.parent = runId;
  state.parentQuestion = question;
  if (threadNode) state.thread = threadNode;
  paintThread();
}
function newTopic() {
  state.parent = null;
  state.parentQuestion = "";
  state.thread = null;
  paintThread();
  if (input) input.focus();
}
if ($("new-topic")) $("new-topic").addEventListener("click", newTopic);

async function readStream(response, onEvent) {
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
      if (line) onEvent(JSON.parse(line));
    }
  }
}

async function ask(question, { newThread = false } = {}) {
  question = (question || "").trim();
  if (!question || state.busy || !form) return;
  if (newThread) newTopic();
  if (emptyState) emptyState.hidden = true;
  const replaySlot = $("replay-slot");
  if (replaySlot) replaySlot.hidden = true;
  const parent = state.parent;
  if (!parent || !state.thread) {
    state.thread = el("div", "thread");
    stream.append(state.thread);
  }
  const view = new RunView(question);
  state.thread.append(view.node);
  view.node.scrollIntoView({ block: "start", behavior: "smooth" });
  state.busy = true;
  button.disabled = true;
  input.value = "";

  try {
    const response = await fetch("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, source_id: state.sourceId, parent_id: parent }),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      view.problem(typeof data.error === "string" ? data.error
        : response.status === 422 ? "Please keep the question under 300 characters."
        : "Something went wrong on our side. Please try again.");
      return;
    }
    await readStream(response, (e) => view.handle(e));
    if (view.node.classList.contains("pending")) view.problem("The answer stopped part-way. Please try again.");
  } catch {
    view.problem("Couldn't reach Plainsight. Check your connection and try again.");
  } finally {
    state.busy = false;
    button.disabled = false;
    // Each ask continues the thread: the next question follows up on this one, until "New topic".
    if (view.runId && view.okay) continueFrom(view.runId, question, view.node.closest(".thread"));
  }
}

if (form) {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    ask(input.value);
  });
}
function wireChip(chip) {
  chip.addEventListener("click", () => ask(chip.dataset.question, { newThread: true }));
}
document.querySelectorAll(".chip[data-question]").forEach(wireChip);

// ---------------------------------------------------------------------------- first look
async function firstLook() {
  const section = $("first-look");
  if (!section || !state.sourceId) return;
  const box = $("insights");
  const progress = $("first-look-progress");
  const shown = [];
  const render = (insight, sources) => {
    const card = el("article", "insight enter");
    card.append(el("h3", "insight-title", insight.title || "A first look"));
    const spec = insight.chart ? Charts.withData(insight.chart, sources || {}) : null;
    if (spec) {
      const chartSpec = humanizeSpec(spec);
      if ((chartSpec.title || "").trim() === (insight.title || "").trim()) chartSpec.hideTitle = true;  // the card says it
      card.append(Charts.render(chartSpec));
    }
    const text = el("p", "");
    text.innerHTML = proseHtml(insight.text, insight.claims, categoryCodes(Object.values(sources || {})));
    card.append(text);
    if (insight.followup) {
      const open = el("button", "chip", "Open thread");
      open.type = "button";
      open.title = insight.followup;
      open.addEventListener("click", () => ask(insight.followup, { newThread: true }));
      card.append(open);
      shown.push(insight.followup);
    }
    box.append(card);
  };
  const suggest = () => {
    // Uploads have no example questions: offer the first look's follow-ups instead.
    const chips = $("examples");
    if (!chips || chips.children.length || !shown.length) return;
    shown.slice(0, 4).forEach((q) => {
      const chip = el("button", "chip", q);
      chip.type = "button";
      chip.dataset.question = q;
      wireChip(chip);
      chips.append(chip);
    });
  };
  try {
    const cached = await fetch(`/api/sources/${encodeURIComponent(state.sourceId)}/first-look`);
    if (cached.ok) {
      const data = await cached.json();
      if (!data.insights || !data.insights.length) return;
      section.hidden = false;
      data.insights.forEach((i) => render(i, {}));
      suggest();
      return;
    }
    // The example's first look is precomputed: never start one from here.
    if (cached.status !== 404 || (bench && bench.dataset.example === "true")) return;
    const response = await fetch(`/api/sources/${encodeURIComponent(state.sourceId)}/first-look`, { method: "POST" });
    if (!response.ok || !(response.headers.get("content-type") || "").includes("ndjson")) return;
    section.hidden = false;
    progress.classList.remove("idle");
    progress.textContent = "Taking a first look at the data";
    const view = new RunView("First look", { insightMode: true });
    await readStream(response, (e) => {
      if (e.type === "progress") progress.textContent = e.text;
      else if (e.type === "query" || e.type === "python" || e.type === "chart") view.handle(e);
      else if (e.type === "insight") render(e, view.sources());
      else if (e.type === "error") progress.textContent = e.message || "The first look stopped part-way.";
    });
    if (!box.children.length) section.hidden = true;
    progress.textContent = "";
    progress.classList.add("idle");
    suggest();
  } catch {
    if (!box.children.length) section.hidden = true;
  }
}

// ---------------------------------------------------------------------------- start up
const stored = $("stored-runs");
if (stored) {
  // A shared run (/r/<id>): the whole chain, oldest first, as one thread.
  const runs = JSON.parse(stored.textContent);
  state.thread = el("div", "thread");
  stream.append(state.thread);
  let last = null;
  for (const events of runs) {
    const start = events.find((e) => e.type === "start");
    const view = new RunView(start ? start.question : "");
    for (const e of events) view.handle(e);
    view.node.classList.remove("enter");
    state.thread.append(view.node);
    last = view;
  }
  if (last && last.runId && form && !form.closest("[hidden]")) continueFrom(last.runId, last.question, state.thread);
} else {
  paintThread();
  firstLook();
  const shared = new URLSearchParams(location.search).get("q");
  if (shared && form) ask(shared, { newThread: true });
}
