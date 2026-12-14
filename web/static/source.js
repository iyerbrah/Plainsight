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

const fixable = (issue) => Boolean(issue.fix || issue.action);

if (list) {
  for (const issue of issues) {
    const li = el("li", "issue");
    const where = issue.column ? `${issue.table}.${issue.column}` : issue.table;
    const head = el("div", "issue-head");
    const id = `fix-${issue.id.replace(/[^a-z0-9]/gi, "-")}`;
    if (fixable(issue)) {
      head.append(checkbox(id, approved.has(issue.id), (v) => {
        if (v) approved.add(issue.id); else approved.delete(issue.id);
      }));
    } else {
      li.classList.add("info");
    }
    const label = el("label", "issue-label");
    label.htmlFor = id;
    label.append(el("code", "", where), el("span", "tag", issue.kind.replace(/_/g, " ")));
    if (issue.action) label.append(el("span", "small muted", ACTIONS[issue.action] || issue.action));
    if (issue.routine) label.append(el("span", "small muted", "applied on upload: every value already reads cleanly"));
    head.append(label);
    li.append(head, el("p", "issue-detail", issue.detail));
    const facts = [];
    if (issue.rows_affected) facts.push(`${issue.rows_affected.toLocaleString("en-US")} rows affected`);
    if (issue.fix) facts.push(`${issue.fix.failed_after.toLocaleString("en-US")} values still fail after the fix`);
    if (issue.examples && issue.examples.length) facts.push(`for example ${issue.examples.slice(0, 3).map((e) => `“${e}”`).join(", ")}`);
    if (facts.length) li.append(el("p", "caption", facts.join(" · ")));
    if (issue.fix) li.append(el("pre", "sql small-sql", issue.fix.sql_expr));
    list.append(li);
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
