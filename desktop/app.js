const params = new URLSearchParams(location.search);
const PORT = params.get("port") || "18766";
const API = "http://127.0.0.1:" + PORT + "/api";
let lastEventId = 0;
let currentFile = "";
let currentTerminal = "";
let currentApproval = "";

async function api(path, options) {
  const res = await fetch(API + path, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ("request failed: " + path));
  return data;
}
function on(id, event, fn) {
  const el = document.getElementById(id);
  if (el) el.addEventListener(event, fn);
}
function showPage(id) {
  document.querySelectorAll(".page").forEach((p) => p.classList.remove("active"));
  document.getElementById(id).classList.add("active");
  document.querySelectorAll("#sidebar-nav button[data-page]").forEach((b) => b.classList.toggle("active", b.dataset.page === id.replace("page-", "")));
}
function showRightPane(name) {
  document.getElementById("rightbar").classList.remove("hidden");
  document.querySelectorAll(".pane").forEach((p) => p.classList.remove("active"));
  const map = { files: "right-files", preview: "right-preview", review: "right-review", terminal: "right-terminal" };
  document.getElementById(map[name]).classList.add("active");
  document.getElementById("rightbar").classList.toggle("wide", name === "preview" || name === "terminal");
  document.querySelectorAll("#rightbar .tabstrip button").forEach((b) => b.classList.toggle("active", b.dataset.right === name));
  if (name === "preview" && window.styxMonaco) setTimeout(() => { try { window.styxMonaco.layout(); } catch (e) {} }, 50);
  if (name === "terminal" && window.styxFit) setTimeout(() => { try { window.styxFit.fit(); } catch (e) {} }, 50);
}
function openOverlay(id) {
  document.getElementById(id).classList.remove("hidden");
}
function closeOverlays() {
  document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
}

// Platform window controls: Hermes respects the platform. On Windows the
// controls live on the right, on macOS and Linux on the left.
if (window.styxPlatform === "win32") {
  const controls = document.getElementById("win-controls");
  const actions = document.querySelector(".title-actions");
  if (controls && actions) actions.appendChild(controls);
}
on("win-close", "click", () => { if (window.styxWindow) window.styxWindow.close(); else window.close(); });
on("win-minimize", "click", () => { if (window.styxWindow) window.styxWindow.minimize(); });
on("win-maximize", "click", () => { if (window.styxWindow) window.styxWindow.maximize(); });
on("toggle-sidebar", "click", () => document.getElementById("sidebar").classList.toggle("hidden"));
on("toggle-rightbar", "click", () => document.getElementById("rightbar").classList.toggle("hidden"));
on("open-settings-top", "click", () => openOverlay("settings-modal"));
document.querySelectorAll("#sidebar-nav button[data-page]").forEach((b) => b.addEventListener("click", () => showPage("page-" + b.dataset.page)));
on("new-session-btn", "click", () => document.getElementById("new-chat").click());
on("new-profile-btn", "click", () => openOverlay("profiles-modal"));
document.querySelectorAll("#overlays-nav button").forEach((b) => b.addEventListener("click", () => openOverlay(b.dataset.overlay)));
document.querySelectorAll(".close-overlay").forEach((b) => b.addEventListener("click", closeOverlays));

// Monaco editor, with textarea fallback if Monaco fails to load.
let monacoEditor = null;
let monacoLoaded = false;
function monacoLanguage(name) {
  if (name.endsWith(".py")) return "python";
  if (name.endsWith(".js")) return "javascript";
  if (name.endsWith(".ts")) return "typescript";
  if (name.endsWith(".json")) return "json";
  if (name.endsWith(".html")) return "html";
  if (name.endsWith(".css")) return "css";
  if (name.endsWith(".md")) return "markdown";
  return "plaintext";
}
function initMonaco() {
  if (typeof require === "undefined" || !window.require) return;
  try {
    window.require.config({ paths: { vs: "vendor/monaco/vs" } });
    window.require(["vs/editor/editor.main"], function () {
      monacoLoaded = true;
      document.getElementById("editor").style.display = "none";
      const dark = document.documentElement.getAttribute("data-theme") === "dark" || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches && document.documentElement.getAttribute("data-theme") !== "light");
      monacoEditor = monaco.editor.create(document.getElementById("monaco-editor"), {
        value: "", language: "plaintext", theme: dark ? "vs-dark" : "vs",
        automaticLayout: true, fontFamily: "ui-monospace, SF Mono, Menlo, monospace", fontSize: 13,
      });
      window.styxMonaco = monacoEditor;
      window.styxMonacoLoaded = true;
    });
  } catch (e) { /* textarea fallback stays visible */ }
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initMonaco); else initMonaco();

// Sessions | Bots tab strip, bot and profile pickers, right pane tabs.
document.querySelectorAll(".tabstrip button[data-side]").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tabstrip button[data-side]").forEach((x) => x.classList.remove("active"));
  b.classList.add("active");
  document.getElementById("side-bots").classList.toggle("active", b.dataset.side === "bots");
  document.getElementById("side-sessions").classList.toggle("active", b.dataset.side === "sessions");
}));
document.querySelectorAll("[data-bot]").forEach((b) => b.addEventListener("click", () => {
  document.getElementById("provider-select").value = b.dataset.bot;
}));
document.querySelectorAll("[data-profile]").forEach((b) => b.addEventListener("click", () => {
  document.getElementById("provider-select").value = b.dataset.profile;
  document.getElementById("profile-status").textContent = "Profile: " + b.dataset.profile;
}));
document.querySelectorAll(".tabstrip button[data-right]").forEach((b) => b.addEventListener("click", () => showRightPane(b.dataset.right)));

on("new-chat", "click", () => {
  document.getElementById("events").innerHTML = "";
  document.getElementById("final-report").textContent = "";
  document.getElementById("task-input").value = "";
  document.getElementById("task-progress").textContent = "Task: idle";
  document.getElementById("welcome-intro").style.display = "";
  showPage("page-chat");
});

async function loadStatus() {
  try {
    const s = await api("/status");
    document.getElementById("pane-cwd").textContent = s.workspace;
    document.getElementById("status-left").textContent = "Runtime: ready" + (s.task && s.task.status === "running" ? " - Task running" : "");
  } catch (e) {
    document.getElementById("status-left").textContent = "Runtime: unavailable";
  }
}
async function openFile(path) {
  currentFile = path;
  const file = await api("/file?name=" + encodeURIComponent(path));
  document.getElementById("editor").value = file.content;
  if (monacoEditor) { const model = monacoEditor.getModel(); if (model) monaco.editor.setModelLanguage(model, monacoLanguage(path)); monacoEditor.setValue(file.content); }
  document.getElementById("editor-title").textContent = "Preview: " + path;
  document.getElementById("preview-box").textContent = file.content.slice(0, 4000);
  document.getElementById("detail-box").textContent = "File: " + path + "\n" + file.content.slice(0, 1000);
  document.getElementById("editor-status").textContent = "Opened " + path;
  showRightPane("preview");
}
async function loadTree() {
  const data = await api("/workspace");
  const list = document.getElementById("file-tree");
  list.innerHTML = "";
  data.files.forEach((f) => {
    const li = document.createElement("li");
    const b = document.createElement("button");
    b.textContent = (f.type === "folder" ? "Folder: " : "") + f.path;
    b.addEventListener("click", async () => {
      if (f.type === "folder") return;
      await openFile(f.path);
    });
    li.appendChild(b); list.appendChild(li);
  });
}
on("refresh-tree", "click", loadTree);
on("new-file-btn", "click", async () => {
  const name = prompt("New file name, inside the workspace:");
  if (!name) return;
  await api("/file", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({name, content: ""})});
  await loadTree();
});
on("save-file", "click", async () => {
  if (!currentFile) return;
  const content = monacoEditor ? monacoEditor.getValue() : document.getElementById("editor").value;
  await api("/file", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({name: currentFile, content})});
  document.getElementById("editor-status").textContent = "Saved " + currentFile;
  await loadChanges();
});
on("close-file", "click", () => { currentFile = ""; document.getElementById("editor").value = ""; if (monacoEditor) monacoEditor.setValue(""); });
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); document.getElementById("save-file").click(); }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); document.getElementById("cmd-modal").classList.remove("hidden"); }
  if ((e.ctrlKey || e.metaKey) && e.key === "`") { e.preventDefault(); document.getElementById("rightbar").classList.remove("hidden"); showRightPane("terminal"); }
  if (e.key === "Escape") closeOverlays();
});
async function loadChanges() {
  const data = await api("/changes");
  const list = document.getElementById("change-list");
  list.innerHTML = "";
  data.changes.forEach((c) => {
    const li = document.createElement("li");
    const b = document.createElement("button");
    b.textContent = c.status + ": " + c.path;
    b.addEventListener("click", async () => {
      const d = await api("/diff?name=" + encodeURIComponent(c.path));
      document.getElementById("diff-box").textContent = d.diff || "No diff available.";
      document.getElementById("diff-original").textContent = d.original;
      document.getElementById("diff-current").textContent = d.current;
      showRightPane("review");
    });
    li.appendChild(b); list.appendChild(li);
  });
}
on("refresh-changes", "click", loadChanges);
on("refresh-artifacts", "click", async () => {
  const data = await api("/changes");
  const list = document.getElementById("artifact-list");
  list.innerHTML = "";
  (data.changes || []).forEach((c) => {
    const li = document.createElement("li");
    li.textContent = c.path + " (" + c.status + ")";
    li.addEventListener("click", () => { document.getElementById("detail-box").textContent = "Artifact: " + c.path + " (" + c.status + ")"; openFile(c.path); });
    list.appendChild(li);
  });
});
on("refresh-git", "click", async () => {
  const data = await api("/git");
  document.getElementById("git-status").textContent = data.is_repo ? ("Branch: " + data.branch + "\n" + (data.files.join("\n") || "Clean")) : "Not a git repository in this workspace.";
});
async function loadSessions() {
  const data = await api("/sessions");
  const list = document.getElementById("session-list");
  list.innerHTML = "";
  const count = document.getElementById("session-count");
  if (count) count.textContent = data.sessions.length ? "(" + data.sessions.length + ")" : "";
  data.sessions.forEach((s) => {
    const li = document.createElement("li");
    const b = document.createElement("button");
    const title = s.task ? s.task : s.id;
    b.textContent = "• " + (title.length > 34 ? title.slice(0, 34) + "…" : title);
    b.title = s.task + " (" + s.status + ")";
    b.addEventListener("click", async () => {
      const detail = await api("/sessions/" + s.id);
      document.getElementById("events").innerHTML = "";
      document.getElementById("welcome-intro").style.display = "none";
      const box = document.getElementById("events");
      const div = document.createElement("div");
      div.className = "event";
      const strong = document.createElement("strong");
      strong.textContent = "Session " + detail.id.slice(0, 8) + " - " + detail.status;
      div.appendChild(strong);
      box.appendChild(div);
      document.getElementById("final-report").textContent = detail.summary || "";
      document.getElementById("detail-box").textContent = "Session: " + detail.id + "\nStatus: " + detail.status + "\nTask: " + detail.task + "\nSummary: " + (detail.summary || "") + "\nCommands: " + (detail.commands_run || []).join(", ") + "\nHistory entries: " + (detail.history || []).length;
      showPage("page-chat");
    });
    li.appendChild(b); list.appendChild(li);
  });
}
on("refresh-sessions", "click", loadSessions);
on("session-search", "input", (e) => {
  const q = e.target.value.toLowerCase();
  document.querySelectorAll("#session-list li").forEach((li) => { li.style.display = li.textContent.toLowerCase().includes(q) ? "" : "none"; });
});
async function loadMemory() {
  const data = await api("/memory");
  const list = document.getElementById("memory-list");
  list.innerHTML = "";
  data.entries.forEach((e) => {
    const li = document.createElement("li");
    li.textContent = e.id + " [" + e.kind + "] " + e.text + " ";
    const b = document.createElement("button");
    b.textContent = "Delete";
    b.addEventListener("click", async () => { await fetch(API + "/memory/" + e.id, {method: "DELETE"}); await loadMemory(); });
    li.appendChild(b); list.appendChild(li);
  });
}
on("refresh-memory", "click", loadMemory);
on("refresh-audit", "click", async () => {
  const data = await api("/audit");
  document.getElementById("audit-box").textContent = JSON.stringify(data.events, null, 2);
});
on("search-btn", "click", async () => {
  const q = document.getElementById("search-input").value;
  const data = await api("/search?q=" + encodeURIComponent(q));
  const list = document.getElementById("search-results");
  list.innerHTML = "";
  data.results.forEach((r) => {
    const li = document.createElement("li");
    li.textContent = r.path + ":" + r.line + " " + r.text;
    li.addEventListener("click", () => openFile(r.path));
    list.appendChild(li);
  });
});
on("save-settings", "click", async () => {
  const theme = document.getElementById("theme-select").value;
  await api("/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({theme, permission_mode: document.getElementById("mode-select").value, provider: document.getElementById("provider-select").value})});
  document.documentElement.setAttribute("data-theme", theme === "system" ? "" : theme);
  document.getElementById("settings-status").textContent = "Settings saved.";
});
on("open-workspace", "click", async () => {
  const path = prompt("Workspace folder path:");
  if (!path) return;
  await api("/workspace/open", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({path})});
  await loadStatus(); await loadTree();
});
on("create-workspace", "click", async () => {
  const path = prompt("New workspace folder path:");
  if (!path) return;
  await api("/workspace/create", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({path})});
  await loadStatus(); await loadTree();
});
async function startTask(task) {
  document.getElementById("welcome-intro").style.display = "none";
  await api("/task/start", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({task, provider: document.getElementById("provider-select").value, permission_mode: document.getElementById("mode-select").value})});
  showPage("page-chat");
}
on("start-task", "click", () => startTask(document.getElementById("task-input").value));
on("task-input", "keydown", (e) => { if (e.key === "Enter") startTask(document.getElementById("task-input").value); });
on("demo-btn", "click", () => startTask("Create hello.txt, write 'Hello from Styx', list the workspace, verify the file contents, and explain the completed work."));
on("stop-task", "click", () => api("/task/cancel", {method: "POST"}));
async function pollEvents() {
  try {
    const data = await api("/events?since=" + lastEventId);
    data.events.forEach((ev) => {
      lastEventId = Math.max(lastEventId, ev.id);
      if (ev.type === "runtime.ready") return;
      document.getElementById("welcome-intro").style.display = "none";
      if (ev.type === "approval.requested") {
        currentApproval = ev.payload.approval_id;
        document.getElementById("approval-command").textContent = "Command: " + ev.payload.command;
        document.getElementById("approval-meta").textContent = "Directory: " + ev.payload.cwd + " Risk: " + ev.payload.risk;
        document.getElementById("approval-reasons").textContent = "Reasons: " + (ev.payload.reasons || []).join("; ");
        document.getElementById("approval-modal").classList.remove("hidden");
      }
      if (ev.type === "approval.resolved") document.getElementById("approval-modal").classList.add("hidden");
      const box = document.getElementById("events");
      const div = document.createElement("div");
      div.className = "event";
      const pl = ev.payload || {};
      let summary = ev.type;
      if (pl.command) summary += " - " + pl.command;
      else if (pl.task) summary += " - " + pl.task;
      else if (pl.summary) summary += " - " + pl.summary;
      else if (pl.exit_code !== undefined) summary += " - exit " + pl.exit_code;
      const strong = document.createElement("strong");
      strong.textContent = summary;
      div.appendChild(strong);
      const details = document.createElement("details");
      const sum = document.createElement("summary");
      sum.textContent = "Details";
      details.appendChild(sum);
      const pre = document.createElement("pre");
      pre.textContent = JSON.stringify(pl, null, 2).slice(0, 2000);
      details.appendChild(pre);
      div.appendChild(details);
      box.appendChild(div);
      if (ev.type === "task.completed" || ev.type === "task.failed") {
        loadStatus(); loadTree(); loadChanges(); loadSessions();
      }
    });
  } catch (e) { /* runtime polling will retry */ }
}
setInterval(pollEvents, 1000);
on("approve-btn", "click", async () => { await api("/approvals/" + currentApproval, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({decision: "approve"})}); document.getElementById("approval-modal").classList.add("hidden"); });
on("reject-btn", "click", async () => { await api("/approvals/" + currentApproval, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({decision: "reject"})}); document.getElementById("approval-modal").classList.add("hidden"); });
on("cancel-approval-btn", "click", async () => { await api("/approvals/" + currentApproval, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({decision: "cancel"})}); document.getElementById("approval-modal").classList.add("hidden"); });
on("cmd-btn", "click", () => document.getElementById("cmd-modal").classList.remove("hidden"));
on("close-cmd", "click", () => document.getElementById("cmd-modal").classList.add("hidden"));
const STYX_COMMANDS = [
  ["New chat", () => document.getElementById("new-chat").click()],
  ["Start demo task", () => document.getElementById("demo-btn").click()],
  ["Open workspace", () => document.getElementById("open-workspace").click()],
  ["Create workspace", () => document.getElementById("create-workspace").click()],
  ["Open settings", () => openOverlay("settings-modal")],
  ["Open sessions", () => showPage("page-chat")],
  ["Open skills page", () => showPage("page-skills")],
  ["Open artifacts page", () => showPage("page-artifacts")],
  ["Open messaging page", () => showPage("page-messaging")],
  ["Open git review pane", () => showRightPane("review")],
  ["Open files pane", () => showRightPane("files")],
  ["Open preview pane", () => showRightPane("preview")],
  ["Open terminal pane", () => showRightPane("terminal")],
  ["Open memory overlay", () => openOverlay("memory-modal")],
  ["Open audit overlay", () => openOverlay("audit-modal")],
  ["Open cron overlay", () => openOverlay("cron-modal")],
  ["Open profiles overlay", () => openOverlay("profiles-modal")],
  ["Use Mock provider", () => { document.getElementById("provider-select").value = "mock"; }],
  ["Use 9Router provider", () => { document.getElementById("provider-select").value = "openai_compatible"; }],
  ["Refresh files", () => loadTree()],
  ["Refresh changes", () => loadChanges()],
  ["Refresh sessions", () => loadSessions()],
];
function renderCommands(filter) {
  const list = document.getElementById("cmd-list");
  list.innerHTML = "";
  const q = (filter || "").toLowerCase();
  STYX_COMMANDS.filter((c) => c[0].toLowerCase().includes(q)).forEach((c) => {
    const li = document.createElement("li");
    li.textContent = c[0];
    li.addEventListener("click", () => { document.getElementById("cmd-modal").classList.add("hidden"); c[1](); });
    list.appendChild(li);
  });
}
renderCommands("");
on("cmd-input", "input", (e) => renderCommands(e.target.value));
on("cmd-input", "keydown", (e) => {
  if (e.key === "Enter") { const first = document.querySelector("#cmd-list li"); if (first) first.click(); }
});
on("stop-terminal", "click", async () => { if (currentTerminal) await api("/terminal/stop", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: currentTerminal})}); });
on("terminal-input", "keydown", async (e) => {
  const termId = currentTerminal || window.styxTerminalId;
  if (e.key !== "Enter" || !termId) return;
  const text = e.target.value + "\n";
  e.target.value = "";
  await api("/terminal/input", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: termId, text})});
  setTimeout(async () => {
    const t = await api("/terminal/" + termId);
    document.getElementById("terminal-output").textContent = t.output;
  }, 400);
});
loadStatus(); loadTree(); loadChanges(); loadSessions(); loadMemory(); pollEvents();
