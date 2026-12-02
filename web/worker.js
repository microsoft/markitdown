// Runs MarkItDown inside Pyodide (Python compiled to WebAssembly), off the UI thread.
import { loadPyodide } from "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/pyodide.mjs";

// Dependencies, loaded only when a format needs them.
//   pyodide: packages shipped with Pyodide
//   pip:     pure-Python packages from PyPI (installed with their dependencies)
//   noDeps:  PyPI packages installed without dependencies, because one of their
//            dependencies can't run in the browser and is replaced in convert.py
const GROUPS = {
  base:    { pyodide: ["micropip", "beautifulsoup4", "charset-normalizer", "requests"], pip: ["markdownify", "defusedxml"] },
  pdf:     { pyodide: ["pillow"], noDeps: ["pdfminer.six>=20251230", "pdfplumber>=0.11.9"] },
  docx:    { pyodide: ["lxml"], pip: ["mammoth>=1.12.2,<2"] },
  pptx:    { pyodide: ["lxml", "pillow"], pip: ["python-pptx"] },
  excel:   { pyodide: ["pandas", "xlrd"], pip: ["openpyxl"] },
  outlook: { pip: ["olefile"] },
};

const say = (text) => self.postMessage({ type: "status", text });

let pyodide = null;
let ready = null;
const loaded = new Map(); // group name -> Promise

function init() {
  ready ??= (async () => {
    say("Loading the Python runtime (first time only)…");
    pyodide = await loadPyodide();
    await installGroup("base");

    say("Loading MarkItDown…");
    const [zip, glue] = await Promise.all([
      fetch(new URL("markitdown.zip", import.meta.url)).then(okOrThrow).then((r) => r.arrayBuffer()),
      fetch(new URL("convert.py", import.meta.url)).then(okOrThrow).then((r) => r.text()),
    ]);
    pyodide.unpackArchive(zip, "zip", { extractDir: "/home/pyodide/src" });
    pyodide.FS.writeFile("/home/pyodide/src/web_convert.py", glue);
    pyodide.runPython("import sys; sys.path.insert(0, '/home/pyodide/src'); import web_convert");
  })();
  ready.catch(() => { ready = null; }); // allow a retry after a network error
  return ready;
}

function okOrThrow(r) {
  if (!r.ok) throw new Error(`Could not download ${r.url} (${r.status}).`);
  return r;
}

function installGroup(name) {
  if (!loaded.has(name)) {
    const g = GROUPS[name];
    const p = (async () => {
      if (name !== "base") say(`Loading ${name.toUpperCase()} support…`);
      if (g.pyodide) await pyodide.loadPackage(g.pyodide, { messageCallback: () => {} });
      const micropip = pyodide.pyimport("micropip");
      if (g.pip) await micropip.install(g.pip);
      if (g.noDeps) await micropip.install.callKwargs(g.noDeps, { deps: false });
    })();
    p.catch(() => loaded.delete(name));
    loaded.set(name, p);
  }
  return loaded.get(name);
}

self.onmessage = async ({ data }) => {
  const { id } = data;
  try {
    await init();
    if (data.type === "warmup") {
      self.postMessage({ type: "result", id, markdown: "" });
      return;
    }
    const glue = pyodide.pyimport("web_convert");
    const fresh = data.groups.filter((g) => !loaded.has(g));
    for (const g of data.groups) await installGroup(g);
    if (fresh.length) glue.reload();
    say("Converting…");
    const markdown = glue.convert(new Uint8Array(data.buffer), data.name, data.ext);
    self.postMessage({ type: "result", id, markdown });
  } catch (err) {
    self.postMessage({ type: "error", id, message: friendlyError(err) });
  }
};

// Python errors arrive with a full traceback; show only the exception's message.
function friendlyError(err) {
  const msg = String(err?.message ?? err);
  console.error(msg);
  const lines = msg.trim().split("\n");
  const isExc = (l) => /^[\w.]+(Exception|Error|Exceeded): /.test(l);
  let start = -1;
  for (let i = lines.length - 1; i >= 0; i--) if (isExc(lines[i])) { start = i; break; }
  let text = start < 0 ? lines[lines.length - 1] : lines.slice(start).join(" ").replace(/^[\w.]+?: /, "");
  text = text.replace(/\s+/g, " ").trim() || "Conversion failed.";
  return text.length > 400 ? text.slice(0, 400) + "…" : text;
}
