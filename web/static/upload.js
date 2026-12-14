// The Upload page: pick or drop files, check them against the limits, send them, then go to the cleaning page.
const uploadForm = document.getElementById("upload");
const drop = document.getElementById("drop");
const fileInput = document.getElementById("files");
const list = document.getElementById("file-list");
const uploadButton = document.getElementById("upload-button");
const status = document.getElementById("upload-status");
const MAX_FILES = Number(uploadForm.dataset.maxFiles) || 15;
const MAX_BYTES = Number(uploadForm.dataset.maxBytes) || 20 * 1024 * 1024;
let chosen = [];
let busy = false;

function sizeText(bytes) {
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function render() {
  list.replaceChildren();
  let total = 0;
  chosen.forEach((f, i) => {
    total += f.size;
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.className = "intake-file-name";
    name.textContent = f.name;
    const size = document.createElement("span");
    size.className = "intake-file-size";
    size.textContent = sizeText(f.size);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "intake-remove";
    remove.textContent = "Remove";
    remove.setAttribute("aria-label", `Remove ${f.name}`);
    remove.addEventListener("click", () => {
      chosen.splice(i, 1);
      render();
      (list.querySelector(".intake-remove") || fileInput).focus();
    });
    li.append(name, size, remove);
    list.append(li);
  });
  let problem = "";
  if (chosen.length > MAX_FILES) problem = `That's ${chosen.length} files; upload at most ${MAX_FILES} at a time.`;
  else if (total > MAX_BYTES) problem = `That's ${sizeText(total)}; the limit is ${sizeText(MAX_BYTES)} in total.`;
  status.textContent = problem || (chosen.length ? `${chosen.length} file${chosen.length === 1 ? "" : "s"}, ${sizeText(total)}.` : "");
  status.classList.toggle("bad", Boolean(problem));
  uploadButton.disabled = busy || !chosen.length || Boolean(problem);
}

function add(files) {
  for (const f of files) {
    if (!chosen.some((c) => c.name === f.name && c.size === f.size)) chosen.push(f);
  }
  render();
}

fileInput.addEventListener("change", () => { add(fileInput.files); fileInput.value = ""; });
for (const type of ["dragenter", "dragover"]) {
  drop.addEventListener(type, (e) => { e.preventDefault(); drop.classList.add("over"); });
}
for (const type of ["dragleave", "dragend"]) {
  drop.addEventListener(type, (e) => { if (!drop.contains(e.relatedTarget)) drop.classList.remove("over"); });
}
drop.addEventListener("drop", (e) => {
  e.preventDefault();
  drop.classList.remove("over");
  add(e.dataTransfer.files);
});
// A file dropped outside the zone shouldn't make the browser leave the page.
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => e.preventDefault());

uploadForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!chosen.length || uploadButton.disabled) return;
  const body = new FormData();
  chosen.forEach((f) => body.append("files", f, f.name));
  busy = true;
  uploadButton.disabled = true;
  status.classList.remove("bad");
  status.textContent = "Uploading and checking every column…";
  try {
    const r = await fetch("/api/sources", { method: "POST", body });
    const data = await r.json().catch(() => ({}));
    if (r.ok) {
      status.textContent = "Checked. Opening the cleaning page…";
      location.href = data.url;
      return;
    }
    fail(data.error || (r.status === 413 ? "Files can add up to 20 MB at most." : "The upload failed."));
  } catch {
    fail("Couldn't reach Plainsight. Check your connection and try again.");
  }
});

function fail(message) {
  busy = false;
  render();
  status.textContent = message;
  status.classList.add("bad");
}
