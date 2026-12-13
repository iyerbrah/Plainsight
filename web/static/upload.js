// The Upload page: pick or drop files, send them, then go to the cleaning and notes page.
const uploadForm = document.getElementById("upload");
const fileInput = document.getElementById("files");
const list = document.getElementById("file-list");
const uploadButton = document.getElementById("upload-button");
const status = document.getElementById("upload-status");
const MAX_BYTES = 20 * 1024 * 1024;
let chosen = [];

function sizeText(bytes) {
  return bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function show(files) {
  chosen = [...files];
  list.replaceChildren();
  let total = 0;
  for (const f of chosen) {
    total += f.size;
    const li = document.createElement("li");
    li.textContent = `${f.name} · ${sizeText(f.size)}`;
    list.append(li);
  }
  const tooBig = total > MAX_BYTES;
  status.textContent = tooBig ? `That's ${sizeText(total)}; the limit is 20 MB in total.` : "";
  uploadButton.disabled = !chosen.length || tooBig || chosen.length > 10;
  if (chosen.length > 15) status.textContent = "Upload at most 15 files at a time.";
}

fileInput.addEventListener("change", () => show(fileInput.files));
uploadForm.addEventListener("dragover", (e) => { e.preventDefault(); uploadForm.classList.add("over"); });
uploadForm.addEventListener("dragleave", () => uploadForm.classList.remove("over"));
uploadForm.addEventListener("drop", (e) => {
  e.preventDefault();
  uploadForm.classList.remove("over");
  show(e.dataTransfer.files);
});

uploadForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!chosen.length) return;
  const body = new FormData();
  chosen.forEach((f) => body.append("files", f, f.name));
  uploadButton.disabled = true;
  status.textContent = "Uploading and checking every column…";
  try {
    const r = await fetch("/api/sources", { method: "POST", body });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      status.textContent = data.error || (r.status === 413 ? "Files can add up to 20 MB at most." : "The upload failed.");
      uploadButton.disabled = false;
      return;
    }
    location.href = data.url;
  } catch {
    status.textContent = "Couldn't reach Plainsight. Check your connection and try again.";
    uploadButton.disabled = false;
  }
});
