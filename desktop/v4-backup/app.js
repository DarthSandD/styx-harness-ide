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
function showTab(id) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
  document.getElementById(id).classList.add("active");
}
function showView(view) {
  document.querySelectorAll("#nav button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".side").forEach((s) => s.classList.remove("active"));
  const map = {agent: "side-agent", explorer: "side-explorer", search: "side-search", changes: "side-changes", tasks: "side-tasks", sessions: "side-sessions", memory: "side-memory", audit: "side-audit", settings: "side-settings"};
  document.getElementById(map[view]).classList.add("active");
  if (view === "explorer") showTab("editor-tab");
  if (view === "agent") showTab("agent-tab");
  if (view === "changes") showTab("diff-tab");
}
document.querySelectorAll("#nav button").forEach((b) => b.addEventListener("click", () => showView(b.dataset.view)));
document.querySelectorAll("#bottom-tabs button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll("#bottom-tabs button").forEach((x) => x.classList.remove("active"));
  document.querySelectorAll(".bottom-panel").forEach((x) => x.classList.remove("active"));
  b.classList.add("active");
  document.getElementById(b.dataset.panel === "terminal" ? "terminal-panel" : "output-panel").classList.add("active");
}));


// Apple-like window controls, functional, not decorative.
document.getElementById("win-close").addEventListener("click", () => { if (window.styxWindow) window.styxWindow.close(); else window.close(); });
document.getElementById("win-minimize").addEventListener("click", () => { if (window.styxWindow) window.styxWindow.minimize(); });
document.getElementById("win-maximize").addEventListener("click", () => { if (window.styxWindow) window.styxWindow.maximize(); });
document.querySelectorAll(".segmented button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".segmented button").forEach((x) => x.classList.remove("active"));
  b.classList.add("active");
  showTab(b.dataset.tabview);
}));
document.getElementById("open-workspace-top").addEventListener("click", () => document.getElementById("open-workspace").click());
document.getElementById("demo-btn-top").addEventListener("click", () => document.getElementById("demo-btn").click());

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


// Hermes-layout: Sessions | Bots tab strip, Artifacts, Git, Profiles, composer picker, preview, new chat.
document.querySelectorAll(".tabstrip button[data-side]").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tabstrip button[data-side]").forEach((x) => x.classList.remove("active"));
  b.classList.add("active");
  document.getElementById("side-bots").classList.toggle("active", b.dataset.side === "bots");
  if (b.dataset.side === "sessions") showView("sessions");
}));
document.querySelectorAll("[data-bot]").forEach((b) => b.addEventListener("click", () => {
  document.getElementById("provider-select").value = b.dataset.bot;
  document.getElementById("composer-provider").value = b.dataset.bot;
}));
document.querySelectorAll("[data-profile]").forEach((b) => b.addEventListener("click", () => {
  document.getElementById("provider-select").value = b.dataset.profile;
  document.getElementById("composer-provider").value = b.dataset.profile;
  document.getElementById("profile-status").textContent = "Profile: " + b.dataset.profile;
}));
document.querySelectorAll(".tabstrip button[data-right]").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tabstrip button[data-right]").forEach((x) => x.classList.remove("active"));
  b.classList.add("active");
  document.getElementById("right-preview").classList.toggle("active", b.dataset.right === "preview");
  document.getElementById("right-terminal").classList.toggle("active", b.dataset.right === "terminal");
}));
document.getElementById("refresh-artifacts").addEventListener("click", async () => {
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
document.getElementById("refresh-git").addEventListener("click", async () => {
  const data = await api("/git");
  document.getElementById("git-status").textContent = data.is_repo ? ("Branch: " + data.branch + "\n" + (data.files.join("\n") || "Clean")) : "Not a git repository in this workspace.";
});
document.getElementById("composer-provider").addEventListener("change", (e) => { document.getElementById("provider-select").value = e.target.value; });
document.getElementById("provider-select").addEventListener("change", (e) => { document.getElementById("composer-provider").value = e.target.value; });
document.getElementById("new-chat").addEventListener("click", () => {
  document.getElementById("events").innerHTML = "";
  document.getElementById("final-report").textContent = "";
  document.getElementById("task-input").value = "";
  document.getElementById("task-progress").textContent = "Task: idle";
});

async function loadStatus() {
  try {
    const s = await api("/status");
    document.getElementById("workspace-name").textContent = s.workspace;
    document.getElementById("status-workspace").textContent = "Workspace: " + s.workspace;
    document.getElementById("status-provider").textContent = "Provider: " + s.provider;
    document.getElementById("status-mode").textContent = "Mode: " + s.permission_mode;
    document.getElementById("provider-indicator").textContent = s.provider;
    document.getElementById("runtime-indicator").textContent = "Runtime: ready";
    document.getElementById("task-indicator").textContent = s.task && s.task.status === "running" ? "Task running" : "Idle";
  } catch (e) {
    document.getElementById("runtime-indicator").textContent = "Runtime: unavailable";
  }
}
async function openFile(path) {
  currentFile = path;
  const file = await api("/file?name=" + encodeURIComponent(path));
  document.getElementById("editor").value = file.content;
  if (monacoEditor) { const model = monacoEditor.getModel(); if (model) monaco.editor.setModelLanguage(model, monacoLanguage(path)); monacoEditor.setValue(file.content); }
  document.getElementById("editor-title").textContent = "Editor: " + path;
  document.getElementById("preview-box").textContent = file.content.slice(0, 4000);
  document.getElementById("detail-box").textContent = "File: " + path + "\n" + file.content.slice(0, 1000);
  document.getElementById("editor-status").textContent = "Opened " + path;
  showTab("editor-tab");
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
document.getElementById("refresh-tree").addEventListener("click", loadTree);
document.getElementById("new-file-btn").addEventListener("click", async () => {
  const name = prompt("New file name, inside the workspace:");
  if (!name) return;
  await api("/file", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({name, content: ""})});
  await loadTree();
});
document.getElementById("save-file").addEventListener("click", async () => {
  if (!currentFile) return;
  const content = monacoEditor ? monacoEditor.getValue() : document.getElementById("editor").value;
  await api("/file", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({name: currentFile, content})});
  document.getElementById("editor-status").textContent = "Saved " + currentFile;
  await loadChanges();
});
document.getElementById("close-file").addEventListener("click", () => { currentFile = ""; document.getElementById("editor").value = ""; if (monacoEditor) monacoEditor.setValue(""); });
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); document.getElementById("save-file").click(); }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); document.getElementById("cmd-modal").classList.remove("hidden"); }
  if (e.key === "Escape") { document.getElementById("cmd-modal").classList.add("hidden"); }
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
      showTab("diff-tab");
    });
    li.appendChild(b); list.appendChild(li);
  });
}
document.getElementById("refresh-changes").addEventListener("click", loadChanges);
async function loadSessions() {
  const data = await api("/sessions");
  const list = document.getElementById("session-list");
  list.innerHTML = "";
  data.sessions.forEach((s) => {
    const li = document.createElement("li");
    const b = document.createElement("button");
    b.textContent = s.id + " " + s.status + " " + s.task;
    b.addEventListener("click", async () => {
      const detail = await api("/sessions/" + s.id);
      document.getElementById("events").innerHTML = "";
      const box = document.getElementById("events");
      const pre = document.createElement("pre");
      pre.textContent = JSON.stringify(detail, null, 2);
      box.appendChild(pre);
      document.getElementById("final-report").textContent = detail.summary || "";
      document.getElementById("detail-box").textContent = "Session: " + detail.id + "\nStatus: " + detail.status + "\nTask: " + detail.task + "\nSummary: " + (detail.summary || "") + "\nCommands: " + (detail.commands_run || []).join(", ") + "\nHistory entries: " + (detail.history || []).length;
      showTab("agent-tab"); showView("agent");
    });
    li.appendChild(b); list.appendChild(li);
  });
}
document.getElementById("refresh-sessions").addEventListener("click", loadSessions);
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
document.getElementById("refresh-memory").addEventListener("click", loadMemory);
document.getElementById("refresh-audit").addEventListener("click", async () => {
  const data = await api("/audit");
  document.getElementById("audit-box").textContent = JSON.stringify(data.events, null, 2);
});
document.getElementById("search-btn").addEventListener("click", async () => {
  const q = document.getElementById("search-input").value;
  const data = await api("/search?q=" + encodeURIComponent(q));
  const list = document.getElementById("search-results");
  list.innerHTML = "";
  data.results.forEach((r) => {
    const li = document.createElement("li");
    li.textContent = r.path + ":" + r.line + " " + r.text;
    list.appendChild(li);
  });
});
document.getElementById("save-settings").addEventListener("click", async () => {
  const theme = document.getElementById("theme-select").value;
  await api("/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({theme, permission_mode: document.getElementById("mode-select").value, provider: document.getElementById("provider-select").value})});
  document.documentElement.setAttribute("data-theme", theme === "system" ? "" : theme);
  document.getElementById("settings-status").textContent = "Settings saved.";
});
document.getElementById("open-workspace").addEventListener("click", async () => {
  const path = prompt("Workspace folder path:");
  if (!path) return;
  await api("/workspace/open", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({path})});
  await loadStatus(); await loadTree();
});
document.getElementById("create-workspace").addEventListener("click", async () => {
  const path = prompt("New workspace folder path:");
  if (!path) return;
  await api("/workspace/create", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({path})});
  await loadStatus(); await loadTree();
});
async function startTask(task) {
  await api("/task/start", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({task, provider: document.getElementById("provider-select").value, permission_mode: document.getElementById("mode-select").value})});
  showTab("agent-tab");
}
document.getElementById("start-task").addEventListener("click", () => startTask(document.getElementById("task-input").value));
document.getElementById("demo-btn").addEventListener("click", () => startTask("Create hello.txt, write 'Hello from Styx', list the workspace, verify the file contents, and explain the completed work."));
document.getElementById("stop-task").addEventListener("click", () => api("/task/cancel", {method: "POST"}));
document.getElementById("cancel-task").addEventListener("click", () => api("/task/cancel", {method: "POST"}));
async function pollEvents() {
  try {
    const data = await api("/events?since=" + lastEventId);
    data.events.forEach((ev) => {
      lastEventId = Math.max(lastEventId, ev.id);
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
      document.getElementById("output-box").textContent += ev.type + " " + JSON.stringify(ev.payload).slice(0, 500) + "\n";
      if (ev.type === "task.completed" || ev.type === "task.failed") {
        loadStatus(); loadTree(); loadChanges(); loadSessions();
      }
    });
  } catch (e) { /* runtime polling will retry */ }
}
setInterval(pollEvents, 1000);
document.getElementById("approve-btn").addEventListener("click", async () => { await api("/approvals/" + currentApproval, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({decision: "approve"})}); document.getElementById("approval-modal").classList.add("hidden"); });
document.getElementById("reject-btn").addEventListener("click", async () => { await api("/approvals/" + currentApproval, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({decision: "reject"})}); document.getElementById("approval-modal").classList.add("hidden"); });
document.getElementById("cancel-approval-btn").addEventListener("click", async () => { await api("/approvals/" + currentApproval, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({decision: "cancel"})}); document.getElementById("approval-modal").classList.add("hidden"); });
document.getElementById("cmd-btn").addEventListener("click", () => document.getElementById("cmd-modal").classList.remove("hidden"));
document.getElementById("close-cmd").addEventListener("click", () => document.getElementById("cmd-modal").classList.add("hidden"));

const STYX_COMMANDS = [
  ["New chat", () => document.getElementById("new-chat").click()],
  ["Start demo task", () => document.getElementById("demo-btn").click()],
  ["Open workspace", () => document.getElementById("open-workspace").click()],
  ["Create workspace", () => document.getElementById("create-workspace").click()],
  ["Open settings", () => showView("settings")],
  ["Open sessions", () => showView("sessions")],
  ["Open artifacts", () => showView("changes")],
  ["Open git review", () => showView("changes")],
  ["Open memory", () => showView("memory")],
  ["Open audit", () => showView("audit")],
  ["Open search", () => showView("search")],
  ["Open explorer", () => showView("explorer")],
  ["Open agent chat", () => showView("agent")],
  ["Toggle terminal", () => document.querySelector('.tabstrip button[data-right="terminal"]').click()],
  ["Show preview", () => document.querySelector('.tabstrip button[data-right="preview"]').click()],
  ["Use Mock provider", () => { document.getElementById("provider-select").value = "mock"; document.getElementById("composer-provider").value = "mock"; }],
  ["Use 9Router provider", () => { document.getElementById("provider-select").value = "openai_compatible"; document.getElementById("composer-provider").value = "openai_compatible"; }],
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
document.getElementById("cmd-input").addEventListener("input", (e) => renderCommands(e.target.value));
document.getElementById("cmd-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { const first = document.querySelector("#cmd-list li"); if (first) first.click(); }
});

// New terminal is handled by xterm-init.js (real xterm.js rendering).

document.getElementById("stop-terminal").addEventListener("click", async () => { if (currentTerminal) await api("/terminal/stop", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: currentTerminal})}); });
document.getElementById("terminal-input").addEventListener("keydown", async (e) => {
  if (e.key !== "Enter" || !currentTerminal) return;
  const text = e.target.value + "\n";
  e.target.value = "";
  await api("/terminal/input", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: currentTerminal, text})});
  setTimeout(async () => {
    const t = await api("/terminal/" + currentTerminal);
    document.getElementById("terminal-output").textContent = t.output;
  }, 400);
});
loadStatus(); loadTree(); loadChanges(); loadSessions(); loadMemory(); pollEvents();
