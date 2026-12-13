// The cleaning and notes page for one upload: tick fixes, apply them, draft and edit the notes.
const page = document.getElementById("source");
const sourceId = page.dataset.source;
const issues = JSON.parse(document.getElementById("issues-data").textContent);
const approved = new Set(JSON.parse(document.getElementById("approved-data").textContent));
const dedupe = new Set(JSON.parse(document.getElementById("dedupe-data").textContent));
const list = document.getElementById("issues");
const notes = document.getElementById("notes");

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

if (list) {
  for (const issue of issues) {
    const li = el("li", "issue");
    const where = issue.column ? `${issue.table}.${issue.column}` : issue.table;
    const head = el("div", "issue-head");
    const id = `fix-${issue.id.replace(/[^a-z0-9]/gi, "-")}`;
    const canDedupe = issue.kind === "duplicate_rows";
    if (issue.fix || canDedupe) {
      const on = canDedupe ? dedupe.has(issue.table) : approved.has(issue.id);
      head.append(checkbox(id, on, (v) => {
        const set = canDedupe ? dedupe : approved;
        const key = canDedupe ? issue.table : issue.id;
        if (v) set.add(key); else set.delete(key);
      }));
    }
    const label = el("label", "issue-label");
    label.htmlFor = id;
    label.append(el("code", "", where), el("span", "tag", issue.kind.replace(/_/g, " ")));
    head.append(label);
    li.append(head, el("p", "issue-detail", issue.detail));
    const facts = [];
    if (issue.rows_affected) facts.push(`${issue.rows_affected.toLocaleString("en-US")} rows affected`);
    if (issue.fix) facts.push(`${issue.fix.failed_after.toLocaleString("en-US")} values still fail after the fix`);
    if (facts.length) li.append(el("p", "caption", facts.join(" · ")));
    if (issue.fix) li.append(el("pre", "sql small-sql", issue.fix.sql_expr));
    list.append(li);
  }
  document.getElementById("approve-all").addEventListener("click", () => {
    for (const issue of issues) {
      if (issue.fix) approved.add(issue.id);
      if (issue.kind === "duplicate_rows") dedupe.add(issue.table);
    }
    list.querySelectorAll("input[type=checkbox]").forEach((b) => { b.checked = true; });
  });
  const fixStatus = document.getElementById("fix-status");
  document.getElementById("save-fixes").addEventListener("click", async () => {
    fixStatus.textContent = "Rebuilding the cleaned views…";
    const r = await fetch(`/api/sources/${sourceId}/fixes`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ approved: [...approved], dedupe: [...dedupe] }),
    });
    const data = await r.json().catch(() => ({}));
    fixStatus.textContent = r.ok ? `Applied ${data.approved.length} fix${data.approved.length === 1 ? "" : "es"}`
      + (data.dedupe.length ? ` and removed duplicate rows in ${data.dedupe.join(", ")}.` : ".") : (data.error || "Couldn't apply them.");
  });
}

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
