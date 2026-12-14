// The cleaning and notes page for one upload: tick fixes, apply them, draft and edit the notes.
const page = document.getElementById("source");
const sourceId = page.dataset.source;
const issues = JSON.parse(document.getElementById("issues-data").textContent);
const approved = new Set(JSON.parse(document.getElementById("approved-data").textContent));
const list = document.getElementById("issues");
const notes = document.getElementById("notes");
const ACTIONS = {
  dedupe: "Remove the duplicate rows",
  drop_empty_rows: "Remove the empty rows",
  drop_column: "Leave this column out",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function checkbox(id, checked, onChange) {
  const box = el("input");
  box.type = "checkbox";
  box.id = id;
  box.checked = checked;
  box.addEventListener("change", () => onChange(box.checked));
  return box;
}

const fixable = (issue) => Boolean((issue.fix || issue.action) && !issue.flag_only);
const KINDS = {
  impossible_value: "impossible value", near_duplicate: "near-duplicate rows", case_variants: "capitalisation",
  null_markers: "placeholders", number_as_text: "numbers as text", date_as_text: "dates as text",
  mixed_date_formats: "mixed date formats", messy_headers: "column names", whitespace: "stray spaces",
  duplicate_rows: "duplicate rows", empty_rows: "empty rows", empty_column: "empty column",
  duplicate_ids: "repeated ids", mixed_types: "mixed values",
};

function issueItem(issue) {
  const li = el("li", "clean-item");
  const id = `fix-${issue.id.replace(/[^a-z0-9]/gi, "-")}`;
  const head = el("div", "clean-head");
  if (fixable(issue)) {
    li.classList.add("has-box");
    head.append(checkbox(id, approved.has(issue.id), (v) => {
      if (v) approved.add(issue.id); else approved.delete(issue.id);
    }));
  }
  if (issue.flag_only) li.classList.add("flag");
  const body = el("div");
  const text = issue.plain || issue.detail;
  if (fixable(issue)) {
    const label = el("label", "clean-plain", text);
    label.htmlFor = id;
    body.append(label);
  } else {
    body.append(el("p", "clean-plain", text));
  }
  const where = el("div", "clean-where");
  where.append(el("code", "", issue.column ? `${issue.table}.${issue.column}` : issue.table));
  const kind = KINDS[issue.kind] || issue.kind.replace(/_/g, " ");
  where.append(el("span", `clean-badge${issue.flag_only ? " flag" : ""}`, issue.flag_only ? `Flagged · ${kind}` : kind));
  if (issue.routine) where.append(el("span", "clean-badge auto", "Applied on upload"));
  const n = issue.rows_affected;
  if (n) where.append(el("span", "", `${n.toLocaleString("en-US")} row${n === 1 ? "" : "s"}`));
  if (issue.fix && issue.fix.failed_after) {
    where.append(el("span", "", `${issue.fix.failed_after.toLocaleString("en-US")} still don't convert`));
  }
  body.append(where);
  head.append(body);
  li.append(head);
  // Before -> after pairs from the real values (older uploads only have raw samples).
  const pairs = (issue.examples || []).filter((e) => e && typeof e === "object").slice(0, 3);
  if (pairs.length) {
    const ul = el("ul", "clean-examples");
    ul.setAttribute("aria-label", "Examples");
    for (const e of pairs) {
      const row = el("li");
      row.append(el("span", "clean-before", e.before), el("span", "clean-arrow", "→"), el("span", "clean-after", e.after));
      ul.append(row);
    }
    li.append(ul);
  }
  if (issue.fix) {
    const details = el("details", "clean-sql");
    details.append(el("summary", "", "Show the SQL"), el("pre", "", issue.fix.sql_expr));
    li.append(details);
  }
  return li;
}

if (list) {
  const groups = [
    ["Fixes to approve", issues.filter(fixable)],
    ["Flagged, kept as they are", issues.filter((i) => i.flag_only)],
    ["Worth knowing", issues.filter((i) => !fixable(i) && !i.flag_only)],
  ];
  for (const [title, members] of groups) {
    if (!members.length) continue;
    const group = el("li");
    group.append(el("h3", "clean-group", title));
    const ul = el("ul", "clean-list");
    members.forEach((issue) => ul.append(issueItem(issue)));
    group.append(ul);
    list.append(group);
  }
  document.getElementById("approve-all").addEventListener("click", () => {
    issues.filter(fixable).forEach((issue) => approved.add(issue.id));
    list.querySelectorAll("input[type=checkbox]").forEach((b) => { b.checked = true; });
  });
  const fixStatus = document.getElementById("fix-status");
  const saveFixes = document.getElementById("save-fixes");
  saveFixes.addEventListener("click", async () => {
    saveFixes.disabled = true;
    fixStatus.textContent = "Rebuilding the cleaned views…";
    try {
      // Rebuilding takes well under a second on the server, so a request that hangs is stuck on the
      // way there: give up and say so rather than showing "Rebuilding" forever.
      const r = await fetch(`/api/sources/${sourceId}/fixes`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ approved: [...approved] }), signal: AbortSignal.timeout(30000),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) { fixStatus.textContent = data.error || "Couldn't apply them. Please try again."; return; }
      const n = data.approved.length;
      for (const t of data.tables) {
        const cell = document.querySelector(`[data-rows="${CSS.escape(t.name)}"]`);
        if (cell) cell.textContent = t.rows.toLocaleString("en-US");
      }
      fixStatus.textContent = `Applied ${n} fix${n === 1 ? "" : "es"}. The agent now reads the cleaned tables: `
        + data.tables.map((t) => `${t.name} (${t.rows.toLocaleString("en-US")} rows)`).join(", ") + ". ";
      const see = el("a", "", "See the cleaned rows");
      see.href = "#preview-section";
      fixStatus.append(see);
      showPreview(previewTable, false);
    } catch {
      fixStatus.textContent = "The request didn't get through. Check your connection and press the button again: "
        + "applying the same fixes twice is safe.";
    } finally {
      saveFixes.disabled = false;
    }
  });
}

// Preview: the first rows of one table, cleaned (the view the agent reads) or as uploaded.
const previewBox = document.getElementById("preview");
const previewStatus = document.getElementById("preview-status");
const tableButtons = [...document.querySelectorAll("[data-preview-table]")];
const rawButtons = [...document.querySelectorAll("[data-preview-raw]")];
let previewTable = tableButtons.length ? tableButtons[0].dataset.previewTable : null;
let previewRaw = false;

async function showPreview(table, raw) {
  if (!table) return;
  previewTable = table;
  previewRaw = raw;
  tableButtons.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.previewTable === table)));
  rawButtons.forEach((b) => b.setAttribute("aria-pressed", String((b.dataset.previewRaw === "1") === raw)));
  previewStatus.textContent = "Loading…";
  try {
    const q = new URLSearchParams({ table, raw: raw ? "1" : "0" });
    const r = await fetch(`/api/sources/${sourceId}/preview?${q}`, { signal: AbortSignal.timeout(30000) });
    const data = await r.json().catch(() => ({}));
    if (table !== previewTable || raw !== previewRaw) return; // a newer click won
    if (!r.ok) { previewStatus.textContent = data.error || "Couldn't load the preview."; return; }
    const tableEl = el("table");
    const head = el("tr");
    data.columns.forEach((c) => head.append(el("th", "", c)));
    tableEl.append(el("thead"), el("tbody"));
    tableEl.tHead.append(head);
    for (const row of data.rows) {
      const tr = el("tr");
      row.forEach((v) => tr.append(v === null ? el("td", "null", "empty") : el("td", "", v)));
      tableEl.tBodies[0].append(tr);
    }
    previewBox.replaceChildren(tableEl);
    previewStatus.textContent = `${raw ? "As uploaded" : "Cleaned"}: the first ${data.rows.length} of `
      + `${data.total.toLocaleString("en-US")} rows in ${table}.`;
  } catch {
    previewStatus.textContent = "Couldn't load the preview. Check your connection and try again.";
  }
}

tableButtons.forEach((b) => b.addEventListener("click", () => showPreview(b.dataset.previewTable, previewRaw)));
rawButtons.forEach((b) => b.addEventListener("click", () => showPreview(previewTable, b.dataset.previewRaw === "1")));
showPreview(previewTable, false);

const notesStatus = document.getElementById("notes-status");
document.getElementById("draft-notes").addEventListener("click", async (e) => {
  if (notes.value.trim() && !confirm("Replace the current notes with a new draft?")) return;
  e.target.disabled = true;
  notesStatus.textContent = "Profiling every column and drafting the notes…";
  try {
    const r = await fetch(`/api/sources/${sourceId}/draft-notes`, { method: "POST" });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { notesStatus.textContent = data.error || "Couldn't draft them."; return; }
    notes.value = data.notes;
    notesStatus.textContent = "Drafted. Check every line, fix what's wrong, then save.";
  } finally {
    e.target.disabled = false;
  }
});

document.getElementById("save-notes").addEventListener("click", async () => {
  const r = await fetch(`/api/sources/${sourceId}/notes`, {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ notes: notes.value }),
  });
  notesStatus.textContent = r.ok ? "Saved. The agent uses these notes from the next question." : "Couldn't save the notes.";
});

// A correction from an answer arrives as ?add=...: put it under the Rules heading for the user to review.
const addition = new URLSearchParams(location.search).get("add");
if (addition) {
  const text = notes.value;
  const rules = text.search(/^## Rules\s*$/m);
  if (rules >= 0) {
    const end = text.indexOf("\n", rules) + 1;
    notes.value = `${text.slice(0, end)}${addition}\n${text.slice(end)}`;
  } else {
    notes.value = `${text.trim()}\n\n## Rules\n${addition}\n`;
  }
  notesStatus.textContent = "The suggested rule is added below the Rules heading. Edit it if needed, then save.";
  notes.focus();
}
