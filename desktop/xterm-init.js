import { Terminal } from "./vendor/xterm/xterm.mjs";
import { FitAddon } from "./vendor/xterm/addon-fit.mjs";

const params = new URLSearchParams(location.search);
const PORT = params.get("port") || "18766";
const API = "http://127.0.0.1:" + PORT + "/api";
const TOKEN = params.get("token") || window.__STYX_TOKEN__ || "";
let term = null;
let fit = null;
let currentId = "";
let lastOutput = "";

async function api(path, options) {
  const opts = Object.assign({}, options || {});
  opts.headers = Object.assign({}, opts.headers || {},
    TOKEN ? { "Authorization": "Bearer " + TOKEN } : {});
  const res = await fetch(API + path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || path);
  return data;
}

function ensureTerm() {
  if (term) return;
  term = new Terminal({ cursorBlink: true, fontFamily: "ui-monospace, SF Mono, Menlo, monospace", fontSize: 13, theme: { background: "#0B1226", foreground: "#e6f7ff", cursor: "#5EE7FF" } });
  fit = new FitAddon();
  window.styxFit = fit;
  term.loadAddon(fit);
  term.open(document.getElementById("xterm-right") || document.getElementById("xterm"));
  fit.fit();
  term.onData(async (data) => {
    if (!currentId) return;
    await api("/terminal/input", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: currentId, text: data }) });
  });
  window.styxXterm = term;
}

document.getElementById("new-terminal").addEventListener("click", async () => {
  ensureTerm();
  const t = await api("/terminal/create", { method: "POST" });
  currentId = t.id;
  window.styxTerminalId = t.id;
  lastOutput = "";
  term.clear();
  term.write("User terminal " + t.id + " ready.\r\n");
  // Poll server output and write only new text to xterm.
  setInterval(async () => {
    if (!currentId) return;
    try {
      const out = await api("/terminal/" + currentId);
      const text = out.output || "";
      if (text.length > lastOutput.length) {
        const added = text.slice(lastOutput.length);
        term.write(added.replace(/\n/g, "\r\n"));
      }
      lastOutput = text;
      document.getElementById("terminal-output").textContent = text;
    } catch (e) { /* polling retries */ }
  }, 500);
});

const nr = document.getElementById("new-terminal-right"); if (nr) nr.addEventListener("click", () => document.getElementById("new-terminal").click());
const sr = document.getElementById("stop-terminal-right"); if (sr) sr.addEventListener("click", () => document.getElementById("stop-terminal").click());
window.addEventListener("resize", () => { if (fit) { try { fit.fit(); } catch (e) {} } });
