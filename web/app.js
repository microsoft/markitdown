// UI for MarkItDown Web. The conversion itself runs in worker.js (Pyodide).

// Each format lists the file extensions it accepts and the optional
// dependency groups (see worker.js) it needs.
const FORMATS = [
  { id: "pdf",   label: "PDF",                         ext: [".pdf"],  groups: ["pdf"] },
  { id: "docx",  label: "Word document (.docx)",       ext: [".docx"], groups: ["docx"] },
  { id: "pptx",  label: "PowerPoint (.pptx)",          ext: [".pptx"], groups: ["pptx"] },
  { id: "excel", label: "Excel (.xlsx, .xls)",         ext: [".xlsx", ".xls"], groups: ["excel"] },
  { id: "csv",   label: "CSV",                         ext: [".csv"],  groups: [] },
  { id: "html",  label: "HTML web page",               ext: [".html", ".htm"], groups: [] },
  { id: "text",  label: "Text, JSON or Markdown",      ext: [".txt", ".json", ".jsonl", ".md", ".markdown"], groups: [] },
  { id: "xml",   label: "XML, RSS or Atom feed",       ext: [".xml", ".rss", ".atom"], groups: [] },
  { id: "epub",  label: "EPUB e-book",                 ext: [".epub"], groups: [] },
  { id: "ipynb", label: "Jupyter Notebook (.ipynb)",   ext: [".ipynb"], groups: [] },
  { id: "msg",   label: "Outlook email (.msg)",        ext: [".msg"],  groups: ["outlook"] },
  { id: "zip",   label: "ZIP archive (converts every file inside)", ext: [".zip"], groups: ["pdf", "docx", "pptx", "excel", "outlook"] },
];
const AUTO = { id: "auto", label: "Detect from file extension", ext: FORMATS.flatMap((f) => f.ext), groups: null };
const MAX_BYTES = 50 * 1024 * 1024;

const $ = (id) => document.getElementById(id);
const els = {
  format: $("format"), hint: $("format-hint"), file: $("file"), dropzone: $("dropzone"),
  acceptList: $("accept-list"), fileInfo: $("file-info"), fileName: $("file-name"),
  fileSize: $("file-size"), clearFile: $("clear-file"), convert: $("convert"), status: $("status"),
  output: $("output"), stats: $("out-stats"), markdown: $("markdown"), preview: $("preview"),
  tabRaw: $("tab-raw"), tabPreview: $("tab-preview"), copy: $("copy"), download: $("download"),
};

let selectedFile = null;
let resultName = "output.md";
let busy = false;

// ---------- worker ----------
const worker = new Worker(new URL("worker.js", import.meta.url), { type: "module" });
let nextId = 1;
const pending = new Map();
worker.onmessage = ({ data }) => {
  if (data.type === "status") {
    if (busy) setStatus(data.text, "busy");
    return;
  }
  const p = pending.get(data.id);
  if (!p) return;
  pending.delete(data.id);
  data.type === "result" ? p.resolve(data.markdown) : p.reject(new Error(data.message));
};
worker.onerror = (e) => {
  for (const p of pending.values()) p.reject(new Error(e.message || "The converter failed to start."));
  pending.clear();
};
function callWorker(msg, transfer = []) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    worker.postMessage({ ...msg, id }, transfer);
  });
}
// Start downloading the Python runtime while the user picks a file.
callWorker({ type: "warmup" }).catch(() => {});

// ---------- format picker ----------
for (const f of [AUTO, ...FORMATS]) {
  els.format.add(new Option(f.label, f.id));
}
const currentFormat = () => (els.format.value === "auto" ? AUTO : FORMATS.find((f) => f.id === els.format.value));

function updateFormatUI() {
  const f = currentFormat();
  els.file.accept = f.ext.join(",");
  els.acceptList.textContent = "Accepted: " + f.ext.join(", ");
  els.hint.textContent = f === AUTO
    ? "The converter is chosen from the file's extension."
    : `Only ${f.ext.join(" / ")} files are accepted for this format.`;
  if (selectedFile) validateFile(selectedFile);
}
els.format.addEventListener("change", updateFormatUI);

// ---------- file selection ----------
const extOf = (name) => {
  const i = name.lastIndexOf(".");
  return i > 0 ? name.slice(i).toLowerCase() : "";
};
const formatForExt = (ext) => FORMATS.find((f) => f.ext.includes(ext));
const prettySize = (n) => (n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);

function validateFile(file) {
  const f = currentFormat();
  const ext = extOf(file.name);
  let problem = null;
  if (!f.ext.includes(ext)) {
    problem = f === AUTO
      ? `“${ext || "no extension"}” files are not supported. Supported: ${AUTO.ext.join(", ")}.`
      : `This file is “${ext || "no extension"}”, but you chose ${f.label}. Pick a ${f.ext.join(" / ")} file or change the format.`;
  } else if (file.size > MAX_BYTES) {
    problem = `The file is ${prettySize(file.size)}; the limit is ${prettySize(MAX_BYTES)}.`;
  }
  els.convert.disabled = !!problem || busy;
  setStatus(problem || "", problem ? "error" : "");
  return !problem;
}

function setFile(file) {
  selectedFile = file;
  els.fileInfo.hidden = !file;
  if (!file) {
    els.file.value = "";
    els.convert.disabled = true;
    setStatus("");
    return;
  }
  els.fileName.textContent = file.name;
  els.fileSize.textContent = prettySize(file.size);
  validateFile(file);
}
els.file.addEventListener("change", () => setFile(els.file.files[0] || null));
els.clearFile.addEventListener("click", () => setFile(null));
for (const ev of ["dragenter", "dragover"]) {
  els.dropzone.addEventListener(ev, (e) => { e.preventDefault(); els.dropzone.classList.add("drag"); });
}
for (const ev of ["dragleave", "drop"]) {
  els.dropzone.addEventListener(ev, () => els.dropzone.classList.remove("drag"));
}
els.dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  const file = e.dataTransfer.files[0];
  if (file) setFile(file);
});

// ---------- convert ----------
function setStatus(text, kind = "") {
  els.status.textContent = text;
  els.status.className = "status" + (kind ? " " + kind : "");
}

els.convert.addEventListener("click", async () => {
  if (!selectedFile || !validateFile(selectedFile)) return;
  const file = selectedFile;
  const ext = extOf(file.name);
  const fmt = currentFormat() === AUTO ? formatForExt(ext) : currentFormat();

  busy = true;
  els.convert.disabled = true;
  setStatus("Reading file…", "busy");
  const started = performance.now();
  try {
    const buffer = await file.arrayBuffer();
    const markdown = await callWorker(
      { type: "convert", name: file.name, ext, groups: fmt.groups, buffer },
      [buffer],
    );
    showResult(file.name, markdown);
    const secs = (performance.now() - started) / 1000;
    setStatus(secs < 0.1 ? "Converted." : `Converted in ${secs.toFixed(1)}s.`, "ok");
  } catch (err) {
    setStatus(err.message, "error");
  } finally {
    busy = false;
    els.convert.disabled = !selectedFile;
  }
});

// ---------- output ----------
function showResult(sourceName, markdown) {
  const base = sourceName.replace(/\.[^.]+$/, "") || "output";
  resultName = `${base}.md`;
  els.markdown.value = markdown;
  const lines = markdown ? markdown.split("\n").length : 0;
  els.stats.textContent = `${resultName} · ${lines.toLocaleString()} lines · ${markdown.length.toLocaleString()} characters`;
  els.output.hidden = false;
  if (!markdown.trim()) setStatus("No text could be extracted from this file.", "error");
  selectTab(els.tabPreview.getAttribute("aria-selected") === "true" ? "preview" : "raw");
  els.output.scrollIntoView({ behavior: "smooth", block: "start" });
}

let renderer = null;
async function renderPreview() {
  renderer ??= Promise.all([
    import("https://cdn.jsdelivr.net/npm/marked@15/lib/marked.esm.js"),
    import("https://cdn.jsdelivr.net/npm/dompurify@3/dist/purify.es.mjs"),
  ]);
  try {
    const [{ marked }, { default: DOMPurify }] = await renderer;
    els.preview.innerHTML = DOMPurify.sanitize(marked.parse(els.markdown.value));
  } catch {
    renderer = null;
    els.preview.textContent = "The preview could not be loaded. Check your internet connection.";
  }
}

function selectTab(which) {
  const preview = which === "preview";
  els.tabRaw.setAttribute("aria-selected", String(!preview));
  els.tabPreview.setAttribute("aria-selected", String(preview));
  els.markdown.hidden = preview;
  els.preview.hidden = !preview;
  if (preview) renderPreview();
}
els.tabRaw.addEventListener("click", () => selectTab("raw"));
els.tabPreview.addEventListener("click", () => selectTab("preview"));

els.copy.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(els.markdown.value);
    els.copy.textContent = "Copied!";
  } catch {
    els.markdown.select();
    els.copy.textContent = "Press Ctrl+C";
  }
  setTimeout(() => (els.copy.textContent = "Copy"), 1500);
});

els.download.addEventListener("click", () => {
  // Users may have edited the textarea; export exactly what they see.
  const blob = new Blob([els.markdown.value], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = Object.assign(document.createElement("a"), { href: url, download: resultName });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

updateFormatUI();
