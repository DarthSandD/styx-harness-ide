const params = new URLSearchParams(location.search);
const PORT = params.get("port") || "18766";
const API = "http://127.0.0.1:" + PORT + "/api";
const TOKEN = params.get("token") || window.__STYX_TOKEN__ || "";
let lastEventId = 0;
let currentFile = "";
let currentTerminal = "";
let currentApproval = "";
let activeSessionId = "";
let currentModel = "";
let modelCatalog = null;
let ghostSuggestion = "";
let suggestEnabled = true;
// Past-prompt recall (Stage 60): promptHistory is seeded from the
// open session's user messages and appended on submit, capped at
// 100 with consecutive duplicates collapsed, mirroring the TUI
// editor. historyIndex is null when not browsing; historyDraft
// holds the in-progress text ArrowDown returns to. historyGhost
// is the full past prompt whose dim suffix the prefix ghost is
// showing (empty composer next-prompt ghost stays ghostSuggestion).
let promptHistory = [];
let historyIndex = null;
let historyDraft = "";
let historyGhost = "";
// Custom accent: "" means the theme default. Previewing in Settings
// applies live but persists only on Save; closing reverts to this.
let savedAccent = "";
const ACCENT_RE = /^#[0-9a-fA-F]{6}$/;
function applyAccent(hex) {
  const root = document.documentElement;
  if (hex && ACCENT_RE.test(hex)) {
    const value = hex.toLowerCase();
    root.style.setProperty("--accent", value);
    root.style.setProperty("--focus", value);
    // Ink on the accent (send button, badges) must follow the
    // chosen colour: a near-black or saturated accent makes the
    // default dark ink invisible. Pick by relative luminance.
    const channel = (i) => {
      const c = parseInt(value.slice(i, i + 2), 16) / 255;
      return c <= 0.03928 ? c / 12.92
        : Math.pow((c + 0.055) / 1.055, 2.4);
    };
    const luminance = 0.2126 * channel(1) + 0.7152 * channel(3)
      + 0.0722 * channel(5);
    // Whichever ink contrasts better against this accent:
    // white ratio (1.05 / (L + 0.05)) vs dark-ink ratio
    // ((L + 0.05) / (L_dark + 0.05)), L_dark ~= 0.006.
    const whiteRatio = 1.05 / (luminance + 0.05);
    const darkRatio = (luminance + 0.05) / 0.056;
    root.style.setProperty("--on-accent",
      darkRatio >= whiteRatio ? "#141310" : "#ffffff");
  } else {
    root.style.removeProperty("--accent");
    root.style.removeProperty("--focus");
    root.style.removeProperty("--on-accent");
  }
}
function syncAccentControls(hex) {
  const picker = document.getElementById("accent-input");
  const text = document.getElementById("accent-hex");
  if (text) text.value = hex || "";
  if (!picker) return;
  if (hex && ACCENT_RE.test(hex)) {
    picker.value = hex.toLowerCase();
  } else {
    // Empty means the theme default: the picker must show that
    // colour, not the last previewed one.
    const current = getComputedStyle(document.documentElement)
      .getPropertyValue("--accent").trim();
    if (ACCENT_RE.test(current)) picker.value = current.toLowerCase();
  }
}
function revertAccentPreview() {
  applyAccent(savedAccent);
  syncAccentControls(savedAccent);
}
// Transcript integrity: one poll in flight at a time, every
// event id rendered at most once, and no polling until the
// boot cursor is adopted (a reload must not replay history).
let pollInFlight = false;
let cursorReady = false;
const seenEventIds = new Set();
let mcpSlashRows = [];

// Next-prompt ghost suggestion: dim text in the empty composer
// after a task completes. Tab accepts it into the input (never
// submits), Escape dismisses it, typing clears it.
function clearGhost() {
  ghostSuggestion = "";
  historyGhost = "";
  const ghost = document.getElementById("task-ghost");
  if (ghost) ghost.textContent = "";
  const input = document.getElementById("task-input");
  if (input) input.classList.remove("ghost-active");
}
function rememberPrompt(text) {
  const entry = String(text || "").trim();
  // The composer is a single-line input: a multiline past prompt
  // would lose its line breaks on recall, so it is not seeded.
  if (!entry || entry.includes("\n")) return;
  if (promptHistory[promptHistory.length - 1] !== entry) {
    promptHistory.push(entry);
  }
  if (promptHistory.length > 100) {
    promptHistory = promptHistory.slice(-100);
  }
}
function seedPromptHistory(messages) {
  promptHistory = [];
  historyIndex = null;
  historyDraft = "";
  clearGhost();
  (messages || []).forEach((m) => {
    if (m && m.role === "user" && typeof m.content === "string") {
      rememberPrompt(m.content);
    }
  });
}
// Prefix ghost: while typing, the most recent past prompt that
// starts with the current text (and is longer) shows its suffix
// dim after the caret, reusing #task-ghost with an invisible
// spacer for the typed prefix. Non-empty composer only, so it
// never fights the empty-composer next-prompt ghost; slash
// position belongs to the palette, as in the TUI.
function updateHistoryGhost() {
  const input = document.getElementById("task-input");
  const ghost = document.getElementById("task-ghost");
  historyGhost = "";
  if (!input || !ghost || ghostSuggestion) return;
  if (input.value && !input.value.startsWith("/")
      && input.selectionStart === input.value.length) {
    for (let i = promptHistory.length - 1; i >= 0; i--) {
      const entry = promptHistory[i];
      if (entry.length > input.value.length
          && entry.startsWith(input.value)) {
        historyGhost = entry;
        break;
      }
    }
  }
  if (!historyGhost) { ghost.textContent = ""; return; }
  ghost.innerHTML = "";
  const typed = document.createElement("span");
  typed.className = "ghost-prefix";
  typed.textContent = input.value;
  ghost.appendChild(typed);
  ghost.appendChild(document.createTextNode(
    historyGhost.slice(input.value.length)));
}
// ArrowUp/ArrowDown recall, mirroring TUI history_prev/next:
// the first ArrowUp stashes the in-progress draft, ArrowDown
// past the newest entry restores it. Returns true when the key
// was consumed; ArrowDown while not browsing and any arrow with
// an empty history stay native caret movement.
function recallHistory(direction) {
  const input = document.getElementById("task-input");
  if (!input || !promptHistory.length) return false;
  if (direction < 0) {
    if (historyIndex === null) {
      historyDraft = input.value;
      historyIndex = promptHistory.length - 1;
    } else if (historyIndex > 0) {
      historyIndex -= 1;
    } else {
      return true; // oldest entry: consumed, nothing older
    }
  } else {
    if (historyIndex === null) return false;
    if (historyIndex < promptHistory.length - 1) {
      historyIndex += 1;
    } else {
      historyIndex = null;
      clearGhost();
      input.value = historyDraft;
      input.focus();
      input.setSelectionRange(input.value.length, input.value.length);
      return true;
    }
  }
  clearGhost();
  input.value = promptHistory[historyIndex];
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
  return true;
}
// Reply-to-message (Stage 61): Reply on a user/assistant row
// (or on a selected excerpt inside it) quotes a bounded
// single-line snippet above the composer; sending prefixes the
// quote to the task text so the agent sees it, exactly as the
// sent bubble shows it. Client-only: the server already accepts
// arbitrary task text. The transcript retains no message ids,
// so jump-back from a sent quote is best-effort: the live source
// row reference this session, then snippet match against rows
// rendered in a replayed session.
let replyTarget = null;
const replySources = [];
const REPLY_SNIPPET_MAX = 140;
function replySnippet(text) {
  const flat = String(text || "").replace(/\s+/g, " ").trim();
  if (flat.length <= REPLY_SNIPPET_MAX) return flat;
  return flat.slice(0, REPLY_SNIPPET_MAX - 1).trimEnd() + "\u2026";
}
function formatReplyMessage(snippet, text) {
  return "> " + snippet + "\n\n" + text;
}
function splitReplyQuote(text) {
  const value = String(text || "");
  if (!value.startsWith("> ")) return null;
  const split = value.indexOf("\n\n");
  if (split < 0) return null;
  return {snippet: value.slice(2, split), rest: value.slice(split + 2)};
}
function renderReplyChip() {
  const bar = document.getElementById("reply-bar");
  if (!bar) return;
  bar.classList.toggle("hidden", !replyTarget);
  if (replyTarget) {
    document.getElementById("reply-who").textContent = replyTarget.who;
    const snippet = document.getElementById("reply-snippet");
    snippet.textContent = replyTarget.snippet;
    snippet.title = replyTarget.snippet;
  }
}
function clearReply() {
  replyTarget = null;
  renderReplyChip();
}
function setReplyTarget(who, text, sourceRow) {
  const snippet = replySnippet(text);
  if (!snippet) return;
  replyTarget = {who, snippet, sourceRow: sourceRow || null};
  if (sourceRow) {
    replySources.push({snippet, row: sourceRow});
    if (replySources.length > 50) replySources.shift();
  }
  renderReplyChip();
  const input = document.getElementById("task-input");
  if (input) input.focus();
}
function findReplySource(snippet) {
  for (let i = replySources.length - 1; i >= 0; i--) {
    if (replySources[i].snippet === snippet
        && replySources[i].row.isConnected) {
      return replySources[i].row;
    }
  }
  return null;
}
function jumpToReplySource(row) {
  if (!row || !row.isConnected) return;
  row.scrollIntoView({behavior: "smooth", block: "center"});
  row.classList.add("reply-highlight");
  setTimeout(() => row.classList.remove("reply-highlight"), 1600);
}
// Append message text to a row; a leading "> snippet" quote (a
// sent reply) renders as a jump-back control when its source
// row is known, plain quoted text when it is not.
function appendMessageText(row, text, sourceRow) {
  const quote = splitReplyQuote(text);
  if (!quote) {
    row.appendChild(document.createTextNode(text));
    return;
  }
  const source = sourceRow || findReplySource(quote.snippet);
  const quoted = document.createElement(source ? "button" : "span");
  quoted.className = "reply-quote";
  quoted.textContent = "> " + quote.snippet;
  if (source) {
    quoted.setAttribute("aria-label", "Jump to quoted message");
    quoted.addEventListener("click", () => jumpToReplySource(source));
  }
  row.appendChild(quoted);
  row.appendChild(document.createTextNode(quote.rest));
}
function selectedExcerptIn(row) {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed) return "";
  if (!row.contains(selection.anchorNode)
      || !row.contains(selection.focusNode)) return "";
  return selection.toString();
}
function addReplyButton(row, who, getText) {
  const button = document.createElement("button");
  button.className = "reply-btn";
  button.textContent = "Reply";
  button.setAttribute("aria-label",
    "Reply to " + (who === "You" ? "your" : who) + " message");
  // Mousedown would collapse a text selection inside the row
  // before click fires; capture the excerpt first and keep it.
  let excerpt = "";
  button.addEventListener("mousedown", (e) => {
    excerpt = selectedExcerptIn(row);
    if (excerpt) e.preventDefault();
  });
  button.addEventListener("click", () => {
    const picked = excerpt || selectedExcerptIn(row);
    excerpt = "";
    setReplyTarget(who, picked || getText(), row);
  });
  row.appendChild(button);
  return button;
}
function showGhost(text) {
  ghostSuggestion = text;
  document.getElementById("task-ghost").textContent = text;
  document.getElementById("task-input").classList.add("ghost-active");
}
async function fetchGhostSuggestion() {
  if (!suggestEnabled) return;
  const input = document.getElementById("task-input");
  if (!input || input.value) return;
  try {
    const data = await api("/suggest", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({provider: document.getElementById("provider-select").value, model: currentModel || undefined, session_id: activeSessionId})});
    if (data && data.suggestion && suggestEnabled && !input.value) showGhost(data.suggestion);
  } catch (e) { /* suggestions are optional: stay silent */ }
}
// The settings controls are a view of the saved record, never a
// second source of truth: every control syncs from the server on
// load and on open, closing without saving reverts all of them,
// and Save therefore cannot clobber a saved theme/mode with the
// hardcoded HTML defaults.
let savedSettings = null;
function applyTheme(theme) {
  if (theme === "light" || theme === "dark") {
    document.documentElement.setAttribute("data-theme", theme);
  } else {
    document.documentElement.removeAttribute("data-theme");
  }
}
function syncSettingsControls(s) {
  if (!s) return;
  savedSettings = s;
  const themeSelect = document.getElementById("theme-select");
  if (themeSelect) themeSelect.value =
    ["light", "dark"].includes(s.theme) ? s.theme : "system";
  const modeSelect = document.getElementById("mode-select");
  if (modeSelect && [...modeSelect.options].some(
      (o) => o.value === s.permission_mode)) {
    modeSelect.value = s.permission_mode;
  }
  suggestEnabled = s.next_prompt_suggestions !== false;
  const toggle = document.getElementById("suggest-toggle");
  if (toggle) toggle.checked = suggestEnabled;
  if (!suggestEnabled) clearGhost();
  savedAccent = ACCENT_RE.test(s.accent_color || "")
    ? s.accent_color.toLowerCase() : "";
  applyTheme(s.theme);
  revertAccentPreview();
  const effortSelect = document.getElementById("effort-select");
  if (effortSelect && typeof s.effort === "string") {
    effortSelect.value = s.effort;
  }
}
async function loadSettings() {
  try {
    syncSettingsControls(await api("/settings"));
  } catch (e) { /* keep the default: suggestions on */ }
}

// Session presence: the session is also open on another surface
// (terminal, gateway, editor); the two cannot see each other's
// work. Warning only, shown as a banner until the session changes.
function showPresenceWarning(warning) {
  const banner = document.getElementById("presence-banner");
  if (!banner) return;
  banner.textContent = warning || "";
  banner.classList.toggle("hidden", !warning);
}
async function api(path, options) {
  const opts = Object.assign({}, options || {});
  opts.headers = Object.assign({}, opts.headers || {},
    TOKEN ? { "Authorization": "Bearer " + TOKEN } : {});
  const res = await fetch(API + path, opts);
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
  const map = { files: "right-files", preview: "right-preview", review: "right-review", terminal: "right-terminal", context: "right-context" };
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
  // Closing without saving reverts every previewed control,
  // not just the accent.
  if (savedSettings) syncSettingsControls(savedSettings);
  else revertAccentPreview();
}

// Platform window controls follow the platform. On Windows the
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
on("open-settings-top", "click", async () => {
  await loadSettings();
  openOverlay("settings-modal");
  const first = document.getElementById("theme-select");
  if (first) first.focus();
});
document.querySelectorAll("#sidebar-nav button[data-page]").forEach((b) => b.addEventListener("click", () => { showPage("page-" + b.dataset.page); if (b.dataset.page === "mcp") loadMcp(); if (b.dataset.page === "skills") loadSkills(); }));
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
  const select = document.getElementById("provider-select");
  select.value = b.dataset.bot;
  select.dispatchEvent(new Event("change"));
}));
// Isolated profiles load from /api/profiles in loadProfiles().
document.querySelectorAll(".tabstrip button[data-right]").forEach((b) => b.addEventListener("click", () => showRightPane(b.dataset.right)));

on("new-chat", "click", async () => {
  clearGhost();
  clearReply();
  replySources.length = 0;
  activeSessionId = "";
  try {
    const fresh = await api("/session/new", {method: "POST"});
    // Adopt the cursor so pending events from the previous
    // chat cannot reappear in the fresh one.
    if (typeof fresh.event_cursor === "number") lastEventId = Math.max(lastEventId, fresh.event_cursor);
  } catch (e) { /* task running: server keeps active */ }
  document.getElementById("events").innerHTML = "";
  document.getElementById("final-report").textContent = "";
  document.getElementById("task-input").value = "";
  document.getElementById("task-progress").textContent = "Task: idle";
  document.getElementById("welcome-intro").style.display = "";
  showPage("page-chat");
});

async function loadStatus() {
  try {
    const s = await api("/overview");
    document.getElementById("pane-cwd").textContent = s.workspace;
    document.getElementById("status-left").textContent =
      (s.provider || "mock") + "/" + (s.model || "default") +
      (s.task && s.task.status === "running" ? " - running" : " - ready");
    document.getElementById("status-mode").textContent = "mode " + s.permission_mode +
      (s.goal && s.goal.state !== "achieved"
        ? " \u00b7 goal " + s.goal.turns_used + "/" + s.goal.budget +
          (s.goal.state !== "active" ? " " + s.goal.state.replace("_", " ") : "")
        : "");
    const ctx = s.context || {};
    document.getElementById("status-context").textContent =
      ctx.total_tokens == null ? "context ?" :
      "context ~" + ctx.total_tokens + "/" + ctx.window_tokens +
      " (" + (ctx.fraction * 100).toFixed(1) + "%)";
    document.getElementById("status-cost").textContent =
      s.cost && s.cost.known ? "cost USD " + s.cost.usd.toFixed(6) : "cost unknown";
    if (s.fanout && (s.fanout.max_tokens || s.fanout.max_cost_usd)) {
      const parts = [];
      if (s.fanout.max_tokens) {
        parts.push(s.fanout.spent_tokens + "/" +
                   s.fanout.max_tokens + " tok");
      }
      if (s.fanout.max_cost_usd) {
        parts.push(s.fanout.spent_cost_usd == null
          ? "cost unknown/" + s.fanout.max_cost_usd.toFixed(4)
          : "USD " + s.fanout.spent_cost_usd.toFixed(4) + "/" +
            s.fanout.max_cost_usd.toFixed(4));
      }
      document.getElementById("status-cost").textContent +=
        " \u00b7 fan-out " + parts.join(" ");
    }
    document.getElementById("status-inbox").textContent = "inbox " + s.inbox_pending;
    if (s.version) document.getElementById("status-version").textContent = "Styx " + s.version;
    const providerSelect = document.getElementById("provider-select");
    if (s.provider && providerSelect.querySelector('option[value="' + s.provider + '"]')) providerSelect.value = s.provider;
    currentModel = s.model || "";
    document.getElementById("model-btn").textContent = "Model: " + (currentModel || "not set");
    const effortSelect = document.getElementById("effort-select");
    if (effortSelect && typeof s.effort === "string") effortSelect.value = s.effort;
    if (typeof s.active_session_id === "string") activeSessionId = s.active_session_id;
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
function renderSession(detail) {
  clearReply();
  replySources.length = 0;
  activeSessionId = detail.id;
  seedPromptHistory(detail.messages);
  if (typeof detail.event_cursor === "number") lastEventId = Math.max(lastEventId, detail.event_cursor);
  document.getElementById("events").innerHTML = "";
  document.getElementById("welcome-intro").style.display = "none";
  const box = document.getElementById("events");
  const div = document.createElement("div");
  div.className = "event";
  const strong = document.createElement("strong");
  strong.textContent = "Session " + detail.id.slice(0, 8) + " - " + detail.status;
  div.appendChild(strong);
  box.appendChild(div);
  const renderedRows = [];
  (detail.messages || []).forEach((m) => {
    if (!m || (m.role !== "user" && m.role !== "assistant")) return;
    const text = typeof m.content === "string" ? m.content : "";
    if (!text.trim()) return;
    const row = document.createElement("div");
    row.className = "event";
    const who = document.createElement("strong");
    who.textContent = m.role === "user" ? "You" : "Styx";
    row.appendChild(who);
    row.appendChild(document.createTextNode(" "));
    // A replayed reply quote jumps to the earliest rendered row
    // whose flattened text contains the snippet (best-effort:
    // no message ids survive in the transcript).
    let source = null;
    const quote = splitReplyQuote(text);
    if (quote) {
      const needle = quote.snippet.replace(/\u2026$/, "");
      for (let i = renderedRows.length - 1; i >= 0; i--) {
        if (renderedRows[i].flat.includes(needle)) {
          source = renderedRows[i].row;
          break;
        }
      }
    }
    appendMessageText(row, text, source);
    addReplyButton(row, who.textContent, () => text);
    renderedRows.push({flat: text.replace(/\s+/g, " "), row});
    box.appendChild(row);
  });
  // The summary is the final assistant message, already in the
  // replay above; repeating it under the transcript duplicates it.
  document.getElementById("final-report").textContent = "";
  document.getElementById("detail-box").textContent = "Session: " + detail.id + "\nStatus: " + detail.status + "\nTask: " + detail.task + "\nSummary: " + (detail.summary || "") + "\nCommands: " + (detail.commands_run || []).join(", ") + "\nHistory entries: " + (detail.history || []).length;
  showPage("page-chat");
}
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
      try {
        const opened = await api("/session/open", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({session_id: detail.id})});
        showPresenceWarning(opened.presence_warning || "");
      } catch (e) {
        showPresenceWarning("");
        document.getElementById("task-progress").textContent = "Session not opened: " + e.message;
      }
      renderSession(detail);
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
    b.addEventListener("click", async () => { await api("/memory/" + e.id, {method: "DELETE"}); await loadMemory(); });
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
on("suggest-toggle", "change", (e) => {
  suggestEnabled = e.target.checked;
  if (!suggestEnabled) clearGhost();
});
on("accent-input", "input", (e) => {
  syncAccentControls(e.target.value);
  applyAccent(e.target.value);
});
on("accent-hex", "input", (e) => {
  const value = e.target.value.trim();
  if (value === "") { applyAccent(""); return; }
  if (ACCENT_RE.test(value)) {
    document.getElementById("accent-input").value = value.toLowerCase();
    applyAccent(value);
  }
});
on("accent-reset", "click", () => {
  syncAccentControls("");
  applyAccent("");
});
on("save-settings", "click", async () => {
  const theme = document.getElementById("theme-select").value;
  suggestEnabled = document.getElementById("suggest-toggle").checked;
  if (!suggestEnabled) clearGhost();
  const accentText = document.getElementById("accent-hex").value.trim();
  if (accentText !== "" && !ACCENT_RE.test(accentText)) {
    document.getElementById("settings-status").textContent = "Accent color must be a #rrggbb hex value, or empty for the theme default.";
    return;
  }
  const saved = await api("/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({theme, permission_mode: document.getElementById("mode-select").value, provider: document.getElementById("provider-select").value, model: currentModel, effort: document.getElementById("effort-select").value, next_prompt_suggestions: suggestEnabled, accent_color: accentText.toLowerCase()})});
  syncSettingsControls(saved);
  document.getElementById("settings-status").textContent = "Settings saved.";
  loadStatus();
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
let pendingImages = [];
function renderImageChips() {
  const box = document.getElementById("image-chips");
  box.innerHTML = "";
  pendingImages.forEach((img, i) => {
    const chip = document.createElement("span");
    chip.className = "image-chip";
    chip.title = img.name;
    const chipName = document.createElement("span");
    chipName.className = "chip-name";
    chipName.textContent = img.name;
    chip.appendChild(chipName);
    const drop = document.createElement("button");
    drop.textContent = "\u00d7";
    drop.setAttribute("aria-label", "Remove " + img.name);
    drop.addEventListener("click", () => { pendingImages.splice(i, 1); renderImageChips(); });
    chip.appendChild(drop);
    box.appendChild(chip);
  });
}
on("attach-image", "click", () => document.getElementById("image-file").click());
on("image-file", "change", async (e) => {
  for (const file of e.target.files) {
    if (pendingImages.length >= 8) break;
    const total = pendingImages.reduce((n, i) => n + i.data.length, 0);
    if (file.size > 5 * 1024 * 1024 || total + file.size * 1.4 > 11000000) {
      document.getElementById("task-progress").textContent =
        "Image too large: 5 MiB each, about 8 MiB total per message on desktop.";
      continue;
    }
    const data = await new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
      reader.readAsDataURL(file);
    });
    pendingImages.push({name: file.name, media_type: file.type, data});
  }
  e.target.value = "";
  renderImageChips();
});
async function startTask(task) {
  clearGhost();
  rememberPrompt(task);
  historyIndex = null;
  // Composer clears on send (the ghost suggestion needs the empty
  // composer after completion); a failed start restores the text.
  const input = document.getElementById("task-input");
  // The reply quote rides only on a real composer send: the
  // demo task and slash commands never inherit it. History and
  // failure-restore keep the raw typed text, not the quote.
  const reply = replyTarget && input.value === task
    && task.trim() && !task.trimStart().startsWith("/")
    ? replyTarget : null;
  const sentTask = reply
    ? formatReplyMessage(reply.snippet, task) : task;
  if (input.value === task) input.value = "";
  document.getElementById("final-report").textContent = "";
  document.getElementById("welcome-intro").style.display = "none";
  try {
    const started = await api("/task/start", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({task: sentTask, provider: document.getElementById("provider-select").value, model: currentModel || undefined, permission_mode: document.getElementById("mode-select").value, effort: document.getElementById("effort-select").value, continue: !!activeSessionId, session_id: activeSessionId || undefined, images: pendingImages.length ? pendingImages : undefined})});
    pendingImages = []; renderImageChips();
    if (reply && replyTarget === reply) clearReply();
    if (started.session_id) activeSessionId = started.session_id;
    if (started.goal_message) {
      document.getElementById("task-progress").textContent = started.goal_message;
      loadStatus();
    }
    if (started.model) currentModel = started.model;
    showPresenceWarning(started.presence_warning || "");
  } catch (e) {
    if (!input.value) input.value = task;
    if (reply && !replyTarget) {
      replyTarget = reply;
      renderReplyChip();
    }
    document.getElementById("task-progress").textContent = "Not started: " + e.message;
    if (/choose a model/.test(e.message)) openModelPicker();
  }
  showPage("page-chat");
}
on("start-task", "click", () => startTask(document.getElementById("task-input").value));
on("reply-clear", "click", () => {
  clearReply();
  document.getElementById("task-input").focus();
});
on("task-input", "keydown", (e) => {
  const input = document.getElementById("task-input");
  if (e.key === "Escape" && replyTarget) {
    e.preventDefault();
    e.stopPropagation();
    clearReply();
    return;
  }
  if (e.key === "Tab" && ghostSuggestion) {
    // Accept the ghost into the composer; never submit it.
    e.preventDefault();
    input.value = ghostSuggestion;
    clearGhost();
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
    return;
  }
  if (e.key === "Escape" && ghostSuggestion) {
    e.preventDefault();
    e.stopPropagation();
    clearGhost();
    return;
  }
  if (e.key === "Tab" && historyGhost) {
    // Accept the prefix ghost's full past prompt; never submit.
    e.preventDefault();
    input.value = historyGhost;
    clearGhost();
    historyIndex = null;
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
    return;
  }
  if (e.key === "Escape" && historyGhost) {
    e.preventDefault();
    e.stopPropagation();
    clearGhost();
    return;
  }
  if (e.key === "ArrowUp" || e.key === "ArrowDown") {
    // An open slash palette owns the arrows (the palette itself
    // is click-picked; recall must not fire under it).
    const palette = document.getElementById("slash-palette");
    if (palette && !palette.classList.contains("hidden")) return;
    if (recallHistory(e.key === "ArrowUp" ? -1 : 1)) {
      e.preventDefault();
    }
    return;
  }
  if (e.key === "Enter") startTask(input.value);
});
on("task-input", "input", (e) => {
  // Typing ends history browsing (the edited text becomes the
  // draft the next ArrowUp stashes) and recomputes the prefix
  // ghost; the next-prompt ghost only lives on an empty composer.
  historyIndex = null;
  if (e.target.value) clearGhost();
  updateHistoryGhost();
});
on("demo-btn", "click", () => { const held = pendingImages; pendingImages = []; renderImageChips(); startTask("Create hello.txt, write 'Hello from Styx', list the workspace, verify the file contents, and explain the completed work."); pendingImages = held; renderImageChips(); });
on("stop-task", "click", () => api("/task/cancel", {method: "POST"}));
async function pollEvents() {
  if (!cursorReady || pollInFlight) return;
  pollInFlight = true;
  try {
    const data = await api("/events?since=" + lastEventId);
    data.events.forEach((ev) => {
      if (seenEventIds.has(ev.id)) return;
      seenEventIds.add(ev.id);
      if (seenEventIds.size > 4000) seenEventIds.clear();
      lastEventId = Math.max(lastEventId, ev.id);
      // Another session's events never render into the chat on
      // screen, and never hijack the active session. Peer
      // messages are addressed to the running session, so
      // they pass.
      if (ev.session_id && activeSessionId
          && ev.session_id !== activeSessionId
          && ev.type !== "team.peer"
          && ev.type !== "team.updated") return;
      if (ev.type === "runtime.ready" || ev.type === "model.switched") return;
      if (ev.type === "session.new") { showPresenceWarning(""); return; }
      if (ev.type === "session.presence_warning") {
        showPresenceWarning((ev.payload || {}).warning || "");
        return;
      }
      if (ev.type === "task.started" && ev.session_id) activeSessionId = ev.session_id;
      document.getElementById("welcome-intro").style.display = "none";
      if (ev.type === "approval.requested") {
        currentApproval = ev.payload.approval_id;
        document.getElementById("approval-command").textContent = "Command: " + ev.payload.command;
        document.getElementById("approval-meta").textContent = "Directory: " + ev.payload.cwd + " Risk: " + ev.payload.risk;
        document.getElementById("approval-reasons").textContent = "Reasons: " + (ev.payload.reasons || []).join("; ");
        const diffBox = document.getElementById("approval-diff");
        if (ev.payload.diff) {
          diffBox.innerHTML = "";
          ev.payload.diff.split("\n").forEach((line) => {
            const span = document.createElement("span");
            span.className = line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
            span.textContent = line + "\n";
            diffBox.appendChild(span);
          });
          diffBox.classList.remove("hidden");
        } else {
          diffBox.classList.add("hidden");
        }
        document.getElementById("approval-modal").classList.remove("hidden");
      }
      if (ev.type === "approval.resolved") document.getElementById("approval-modal").classList.add("hidden");
      if (ev.type === "team.peer") {
        // Live peer push, shown as it lands in the running
        // session: labelled peer data, not a user message.
        const p = ev.payload || {};
        const box = document.getElementById("events");
        const div = document.createElement("div");
        div.className = "event peer";
        const head = document.createElement("strong");
        head.textContent = p.from + " in " + p.team + ": " + p.text;
        const note = document.createElement("div");
        note.className = "peer-note";
        note.textContent = "Peer message, delivered live. Data from another session, not your instruction.";
        div.appendChild(head); div.appendChild(note);
        box.appendChild(div);
        loadTeams();
        return;
      }
      if (ev.type === "team.updated") { loadTeams(); return; }
      const pl0 = ev.payload || {};
      if (ev.type === "agent.message" && (pl0.type === "assistant_delta" || pl0.type === "assistant_message") && pl0.text) {
        // Live prose: deltas grow one Styx row; the final
        // assistant_message replaces it (no duplicated text).
        const box0 = document.getElementById("events");
        let row = box0.querySelector(".event.prose.live");
        if (!row) {
          row = document.createElement("div");
          row.className = "event prose live";
          const who = document.createElement("strong");
          who.textContent = "Styx";
          row.appendChild(who);
          row.appendChild(document.createElement("span"));
          addReplyButton(row, "Styx",
            () => row.querySelector("span").textContent.trim());
          box0.appendChild(row);
        }
        const span = row.querySelector("span");
        if (pl0.type === "assistant_delta") span.textContent += " " + pl0.text;
        else { span.textContent = " " + pl0.text; row.classList.remove("live"); }
        return;
      }
      if (ev.type === "task.completed" || ev.type === "task.failed") {
        const live = document.querySelector(".event.prose.live");
        if (live) live.classList.remove("live");
      }
      // Transcript grammar, not raw event names: user bubble,
      // tool cards, one done line. Plumbing events stay hidden;
      // full payload remains under Details for audit.
      const pl = ev.payload || {};
      // Plumbing and state already shown in its own panel or
      // modal never becomes a transcript row. session.completed
      // repeats the task.completed summary verbatim; approval
      // events drive the modal above; file/memory/profile/
      // workspace/inbox/checkpoint events duplicate their
      // panels. command.completed/failed DO render: they are
      // the bash tool's one result row.
      if (ev.type === "session.started" || ev.type === "agent.message"
          || ev.type === "agent.action_summary"
          || ev.type === "session.completed"
          || ev.type === "session.failed"
          || ev.type === "session.rewound"
          || ev.type === "task.cancelled"
          || ev.type === "approval.requested"
          || ev.type === "approval.resolved"
          || ev.type === "checkpoint.created"
          || ev.type === "checkpoint.restored"
          || ev.type.startsWith("file.")
          || ev.type.startsWith("memory.")
          || ev.type.startsWith("workspace.")
          || ev.type.startsWith("inbox.")
          || ev.type === "profile.switched") return;
      const box = document.getElementById("events");
      const div = document.createElement("div");
      div.className = "event";
      const toolName = (pl.name || pl.tool || "").replace(/^./,
        (c) => c.toUpperCase());
      const args = pl.args || {};
      const subject = pl.path || args.path || pl.command
        || args.command || args.pattern || args.query || "";
      let summary;
      if (ev.type === "task.started") {
        div.className = "event user";
        summary = pl.task || "Task";
      } else if (ev.type === "tool.proposed" || ev.type === "tool.call") {
        div.className = "event tool";
        summary = "\u25cf " + (toolName || "Tool")
          + (subject ? "(" + subject + ")" : "");
      } else if (ev.type === "tool.completed" || ev.type === "tool.failed"
                 || ev.type === "command.completed"
                 || ev.type === "command.failed") {
        const res = pl.result || {};
        const failed = ev.type === "tool.failed"
          || ev.type === "command.failed";
        div.className = "event tool-result" + (failed ? " danger" : "");
        summary = "\u2514  " + (pl.summary || res.summary || pl.error
          || res.error
          || (res.exit_code != null ? "exit " + res.exit_code : "")
          || "done");
      } else if (ev.type.startsWith("goal.")) {
        summary = pl.message || ev.type.replace(/\./g, " ");
        loadStatus();
      } else if (ev.type === "provider.retry") {
        summary = "Provider connection dropped; retrying in "
          + Number(pl.delay_seconds || 0).toFixed(1) + "s (attempt "
          + (pl.attempt || "?") + "/" + (pl.max_attempts || "?") + ")";
      } else if (ev.type === "task.completed") {
        div.className = "event done";
        summary = "\u2713 Done";
      } else if (ev.type === "task.failed") {
        div.className = "event done danger";
        summary = "\u2717 " + (pl.summary || pl.error || "Failed");
      } else {
        summary = ev.type.replace(/\./g, " ");
        if (pl.summary || pl.error) summary += " - " + (pl.summary || pl.error);
      }
      const strong = document.createElement("strong");
      if (ev.type === "task.started") appendMessageText(strong, summary);
      else strong.textContent = summary;
      div.appendChild(strong);
      if (ev.type === "task.started") {
        addReplyButton(div, "You", () => summary);
      }
      if (!div.className.includes("tool")
          && !div.className.includes("user")
          && !div.className.includes("done")) {
      const details = document.createElement("details");
      const sum = document.createElement("summary");
      sum.textContent = "Details";
      details.appendChild(sum);
      const pre = document.createElement("pre");
      pre.textContent = JSON.stringify(pl, null, 2).slice(0, 2000);
      details.appendChild(pre);
      div.appendChild(details);
      }
      box.appendChild(div);
      if (ev.type === "task.completed" || ev.type === "task.failed") {
        loadStatus(); loadTree(); loadChanges(); loadSessions();
      }
      if (ev.type === "task.completed") {
        if (ev.session_id) activeSessionId = ev.session_id;
        fetchGhostSuggestion();
      }
    });
  } catch (e) { /* runtime polling will retry */ }
  pollInFlight = false;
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
  ["Open MCP page", () => { showPage("page-mcp"); loadMcp(); }],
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
  ["Choose model", () => openModelPicker()],
  ["Use Mock provider", () => { const s = document.getElementById("provider-select"); s.value = "mock"; s.dispatchEvent(new Event("change")); }],
  ["Use Router provider", () => { const s = document.getElementById("provider-select"); s.value = "openai_compatible"; s.dispatchEvent(new Event("change")); }],
  ["Open learning page", () => { showPage("page-learning"); loadLearning(); }],
  ["Open context pane", () => { showRightPane("context"); loadContext(); }],
  ["Toggle plan mode", () => document.getElementById("plan-toggle").click()],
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
loadStatus(); loadSettings(); loadTree(); loadChanges(); loadSessions(); loadMemory();
// Boot cursor: adopt the newest event id before the first poll
// so a reload does not replay every stored transcript (or
// reopen a stale approval modal). The active session, when
// there is one, is restored from its stored messages instead,
// and live events continue from the cursor.
(async () => {
  try {
    const status = await api("/status");
    if (typeof status.event_cursor === "number") lastEventId = Math.max(lastEventId, status.event_cursor);
    if (status.active_session_id) {
      const detail = await api("/sessions/" + status.active_session_id);
      renderSession(detail);
    }
  } catch (e) { /* fresh start: welcome page, cursor stays */ }
  cursorReady = true;
  pollEvents();
})();

// Learning plane, context, checkpoints, profiles, ops: the visible
// half of the harness. All data comes from the local session
// service; approvals here resolve the same inbox the CLI uses.
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
async function loadLearning() {
  try {
    const inbox = await api("/inbox");
    const list = document.getElementById("inbox-list");
    list.innerHTML = "";
    if (!inbox.pending.length) list.appendChild(el("li", "Inbox empty. Nothing is waiting for approval.", "muted"));
    inbox.pending.forEach((entry) => {
      const li = el("li");
      const prov = entry.provenance || {};
      li.appendChild(el("strong", (entry.kind || "proposal") + " " + (entry.action || "") + " " +
        (entry.skill_name || entry.memory_kind || "")));
      li.appendChild(el("div", entry.text || entry.description || entry.rationale || ""));
      li.appendChild(el("div", "from " + (prov.author || "?") + ", session " +
        (prov.source_session || "-") + ", confidence " +
        (entry.confidence == null ? "?" : entry.confidence), "muted small"));
      ["approve", "reject"].forEach((decision) => {
        const b = el("button", decision === "approve" ? "Approve" : "Reject");
        b.addEventListener("click", async () => {
          await api("/inbox/" + entry.id, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ decision }) });
          loadLearning(); loadStatus();
        });
        li.appendChild(b);
      });
      list.appendChild(li);
    });
    const bounded = await api("/memory/bounded");
    const caps = document.getElementById("memory-caps");
    caps.innerHTML = "";
    Object.values(bounded.files).forEach((file) => {
      caps.appendChild(el("div", file.filename + "  " + file.chars + "/" + file.cap + " chars"));
      const bar = el("div", "", "cap-bar");
      const fill = el("div", "", "cap-fill");
      fill.style.width = Math.min(100, file.cap ? file.chars / file.cap * 100 : 0) + "%";
      bar.appendChild(fill);
      caps.appendChild(bar);
      if (file.text.trim()) caps.appendChild(el("pre", file.text));
    });
    const journey = await api("/journey");
    const jlist = document.getElementById("journey-list");
    jlist.innerHTML = "";
    if (!journey.journey.length) jlist.appendChild(el("li", "No learning events yet.", "muted"));
    journey.journey.slice(-50).forEach((item) => {
      jlist.appendChild(el("li", item.ts + "  " + item.actor + "  " + item.action +
        (item.target ? "  " + item.target : "") + "  " + item.detail));
    });
  } catch (e) { /* page shows last good state */ }
}
async function loadSkills() {
  try {
    const data = await api("/skills");
    const list = document.getElementById("skill-list");
    list.innerHTML = "";
    if (!data.skills.length) list.appendChild(el("li", "No skills discovered yet.", "muted"));
    data.skills.forEach((skill) => {
      const li = el("li");
      li.appendChild(el("strong", skill.name + " "));
      li.appendChild(el("span", skill.state, "state-chip state-" + skill.state));
      li.appendChild(el("span", " [" + skill.source + "] " + skill.description +
        " (invoked " + skill.invoked + (skill.pinned ? ", pinned" : "") + ")"));
      list.appendChild(li);
    });
    const archived = document.getElementById("skill-archived");
    archived.innerHTML = "";
    (data.archived || []).forEach((name) => archived.appendChild(el("li", name + " (archived, restorable from the CLI)")));
    if (!data.archived.length) archived.appendChild(el("li", "None archived.", "muted"));
  } catch (e) { /* keep last good state */ }
}
async function loadMcp() {
  try {
    const data = await api("/mcp");
    const status = document.getElementById("mcp-status");
    status.textContent = (data.servers.length
      ? data.servers.length + " server(s) registered."
      : "No MCP servers configured for this profile.")
      + (data.trusted ? " Workspace trusted."
                      : " Workspace not trusted: project/local servers do not register.")
      + ((data.warnings || []).length
         ? " Warnings: " + data.warnings.join("; ") : "");
    const servers = document.getElementById("mcp-servers");
    servers.innerHTML = "";
    data.servers.forEach((server) => {
      const box = el("div", "", "mcp-card");
      const head = el("div", "", "mcp-card-head");
      head.appendChild(el("strong", server.name));
      head.appendChild(el("span", server.scope, "team-chip"));
      head.appendChild(el("span", server.transport, "team-chip"));
      box.appendChild(head);
      const meta = [
        ["Tools", server.tools.join(", ") || "none"],
        ["Prompts", server.prompts.join(", ") || "none"],
        ["Timeout", server.timeout_seconds + "s"],
        ["Output cap", String(server.max_output_chars)],
      ];
      if (server.rate_limit_per_minute)
        meta.push(["Rate", server.rate_limit_per_minute + "/min"]);
      if (server.allow_tools.length)
        meta.push(["Allow", server.allow_tools.join(", ")]);
      if (server.deny_tools.length)
        meta.push(["Deny", server.deny_tools.join(", ")]);
      const grid = el("div", "", "mcp-meta");
      meta.forEach(([label, value]) => {
        grid.appendChild(el("span", label, "mcp-meta-label"));
        grid.appendChild(el("span", value, "mcp-meta-value"));
      });
      box.appendChild(grid);
      servers.appendChild(box);
    });
    const prompts = document.getElementById("mcp-prompts");
    prompts.innerHTML = "";
    if (!data.prompts.length) prompts.appendChild(el("li", "No prompt skills. Servers without prompts support still provide tools.", "muted"));
    mcpSlashRows = data.prompts.map((prompt) => [
      prompt.slash,
      "MCP prompt skill" + (prompt.arguments.length
        ? " [" + prompt.arguments.map((a) => a.name + (a.required ? "" : "?")).join(" ") + "]"
        : "") + ": " + (prompt.description || "load and send as your message"),
    ]);
    data.prompts.forEach((prompt) => {
      const li = el("li", "", "mcp-row");
      li.appendChild(el("code", prompt.slash, "mcp-name"));
      li.appendChild(el("span", "[mcp:" + prompt.server + "] "
        + prompt.description
        + (prompt.arguments.length
           ? " (" + prompt.arguments.map((a) => a.name + (a.required ? ", required" : ", optional")).join("; ") + ")"
           : ""), "mcp-desc"));
      const use = el("button", "Use in composer");
      use.addEventListener("click", () => {
        showPage("page-chat");
        const input = document.getElementById("task-input");
        input.value = prompt.slash + " ";
        input.focus();
      });
      li.appendChild(use);
      prompts.appendChild(li);
    });
    const tools = document.getElementById("mcp-tools");
    tools.innerHTML = "";
    if (!data.tools.length) tools.appendChild(el("li", "No deferred tools.", "muted"));
    data.tools.forEach((tool) => {
      const li = el("li", "", "mcp-row");
      li.appendChild(el("code", tool.server + "/" + tool.name, "mcp-name"));
      li.appendChild(el("span", tool.description || "", "mcp-desc"));
      tools.appendChild(li);
    });
  } catch (e) {
    document.getElementById("mcp-status").textContent =
      "MCP status unavailable: " + e.message;
  }
}
on("refresh-mcp", "click", loadMcp);
async function loadOps() {
  try {
    const gateway = await api("/gateway");
    document.getElementById("gateway-status").textContent =
      "Telegram: " + (gateway.telegram.configured ? "configured (token from environment)" : "not configured") +
      "\nAllowlisted principals: " + gateway.principals.length +
      "\nWhatsApp: " + gateway.whatsapp.detail;
    const cron = await api("/cron");
    const render = (list) => {
      if (!list) return;
      list.innerHTML = "";
      if (!cron.jobs.length) list.appendChild(el("li", "No cron jobs for this profile.", "muted"));
      cron.jobs.forEach((job) => list.appendChild(el("li",
        job.id + "  " + job.schedule + "  " + (job.enabled ? "enabled" : "disabled"))));
    };
    render(document.getElementById("cron-list"));
    render(document.getElementById("cron-modal-list"));
  } catch (e) { /* keep last good state */ }
}
async function loadContext() {
  try {
    const report = await api("/context");
    document.getElementById("context-text").textContent = report.text || "";
    const bars = document.getElementById("context-bars");
    bars.innerHTML = "";
    const total = report.total_tokens || 1;
    Object.entries(report.categories || {}).forEach(([label, tokens]) => {
      const row = el("div", "", "ctx-row");
      row.appendChild(el("span", label.trim()));
      row.appendChild(el("span", "~" + tokens));
      bars.appendChild(row);
      const bar = el("div", "", "cap-bar");
      const fill = el("div", "", "cap-fill");
      fill.style.width = Math.min(100, tokens / total * 100) + "%";
      bar.appendChild(fill);
      bars.appendChild(bar);
    });
  } catch (e) { /* keep last good state */ }
}
async function loadCheckpoints() {
  try {
    const data = await api("/checkpoints");
    const list = document.getElementById("checkpoint-list");
    list.innerHTML = "";
    if (!data.checkpoints.length) list.appendChild(el("li", "No checkpoints yet.", "muted"));
    data.checkpoints.slice(0, 20).forEach((item) => {
      const point = Number.isInteger(item.message_point) ? "message " + item.message_point : "no conversation point";
      const li = el("li", item.id.slice(0, 12) + "  " + String(item.created_at).replace("T", " ").slice(0, 16) + "  " + item.label + "  (" + point + ") ");
      const b = el("button", "Rewind");
      b.addEventListener("click", async () => {
        const mode = document.getElementById("rewind-mode").value;
        if (!confirm("Rewind " + mode + " to checkpoint " + item.id.slice(0, 12) + " (" + point + ")?")) return;
        try {
          const result = await api("/session/rewind", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: item.id, mode, confirm: true, session_id: activeSessionId || undefined }) });
          if (result.session_id) renderSession(await api("/sessions/" + result.session_id));
        } catch (e) { alert("Rewind failed: " + e.message); }
        loadTree(); loadChanges(); loadCheckpoints(); loadSessions();
      });
      li.appendChild(b);
      list.appendChild(li);
    });
  } catch (e) { /* keep last good state */ }
}
// Team panel: roster, shared tasks, peer mailbox. Polls while the
// page is open so teammate messages and task claims land live;
// the badge counts unread for the active session.
async function teamAction(payload) {
  const status = document.getElementById("teams-status");
  try {
    await api("/teams/action", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload) });
    status.textContent = "";
  } catch (e) { status.textContent = e.message; }
  loadTeams();
}
async function loadTeams() {
  try {
    const data = await api("/teams");
    const unread = data.teams.reduce((n, t) => n + (t.unread || 0), 0);
    const badge = document.getElementById("teams-badge");
    badge.textContent = unread ? String(unread) : "";
    badge.classList.toggle("hidden", !unread);
    const list = document.getElementById("team-list");
    if (!list || !document.getElementById("page-teams").classList.contains("active")) return;
    list.innerHTML = "";
    if (!data.teams.length) {
      list.appendChild(el("p", "No teams yet. A session joins with the team tool, or join below once a session is active.", "muted"));
    }
    data.teams.forEach((team) => {
      const card = el("div", "", "team-card");
      const h = el("h2", team.team);
      if (team.you) h.appendChild(el("span", "you are " + team.you, "team-you"));
      card.appendChild(h);
      const roster = el("div", "", "team-roster");
      team.members.forEach((m) => {
        const chip = el("span", "", "team-member" + (m.name === team.you ? " me" : ""));
        chip.appendChild(el("span", "\u25cf ", "dot-on"));
        chip.appendChild(el("span", m.name + (m.role ? " \u00b7 " + m.role : "")));
        roster.appendChild(chip);
      });
      card.appendChild(roster);
      const cols = el("div", "", "team-cols");
      const tasks = el("div"); tasks.appendChild(el("h3", "Shared tasks"));
      if (!team.tasks.length) tasks.appendChild(el("p", "No tasks yet.", "muted small"));
      team.tasks.forEach((t) => {
        const row = el("div", "", "team-task");
        row.appendChild(el("span", t.status, "team-chip " + t.status));
        row.appendChild(el("span", t.title + (t.claimed_by ? " (" + t.claimed_by + ")" : "")));
        if (team.you && t.status === "open") {
          const b = el("button", "Claim");
          b.addEventListener("click", () => teamAction({ action: "task_claim", team: team.team, task_id: t.id }));
          row.appendChild(b);
        }
        if (team.you && t.status === "claimed" && t.claimed_by === team.you) {
          const b = el("button", "Done");
          b.addEventListener("click", () => teamAction({ action: "task_done", team: team.team, task_id: t.id }));
          row.appendChild(b);
        }
        tasks.appendChild(row);
      });
      const msgs = el("div"); msgs.appendChild(el("h3", "Peer messages"));
      if (!team.messages.length) msgs.appendChild(el("p", "No messages yet.", "muted small"));
      team.messages.slice(-8).forEach((m) => {
        const row = el("div", "", "team-msg");
        row.appendChild(el("span", m.from + " \u2192 " + (m.to === "*" ? "everyone" : m.to) + ": ", "who"));
        row.appendChild(el("span", m.text));
        row.appendChild(el("span", String(m.at).slice(11, 16), "when"));
        msgs.appendChild(row);
      });
      cols.appendChild(tasks); cols.appendChild(msgs);
      card.appendChild(cols);
      const actions = el("div", "", "team-actions");
      if (team.you) {
        const to = el("input"); to.placeholder = "Message a teammate, or * for everyone";
        to.setAttribute("aria-label", "Recipient and message");
        const send = el("button", "Send");
        send.addEventListener("click", () => {
          const parts = to.value.trim().split(/\s+/);
          if (parts.length > 1) teamAction({ action: "send", team: team.team, to: parts[0], text: parts.slice(1).join(" ") });
        });
        const title = el("input"); title.placeholder = "New shared task";
        const add = el("button", "Add task");
        add.addEventListener("click", () => { if (title.value.trim()) teamAction({ action: "task_add", team: team.team, title: title.value.trim() }); });
        actions.appendChild(to); actions.appendChild(send);
        actions.appendChild(title); actions.appendChild(add);
      } else {
        const name = el("input"); name.placeholder = "Join as (name)";
        const join = el("button", "Join as active session");
        join.addEventListener("click", () => { if (name.value.trim()) teamAction({ action: "join", team: team.team, name: name.value.trim() }); });
        actions.appendChild(name); actions.appendChild(join);
      }
      card.appendChild(actions);
      list.appendChild(card);
    });
  } catch (e) { /* panel keeps last good state */ }
}
setInterval(loadTeams, 2000);
async function loadProfiles() {
  try {
    const data = await api("/profiles");
    const list = document.getElementById("profile-list");
    list.innerHTML = "";
    data.profiles.forEach((profile) => {
      const li = el("li", profile.name + (profile.name === data.current ? " (current)" : "") + " ");
      if (profile.name !== data.current) {
        const b = el("button", "Use");
        b.addEventListener("click", async () => {
          await api("/profiles/use", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: profile.name }) });
          document.getElementById("profile-status").textContent = "Profile: " + profile.name;
          loadProfiles(); loadStatus(); loadSessions(); loadProjects();
        });
        li.appendChild(b);
      }
      list.appendChild(li);
    });
  } catch (e) { /* keep last good state */ }
}
// Shared projects (Stage 51): the sidebar lists only projects
// visible to the selected profile (owned, shared by name, or
// shared with all). Clicking one opens its directory through
// the same /workspace/open path as Open workspace; trust and
// approvals apply as for any folder. A missing path is shown
// and cannot be opened.
async function loadProjects() {
  const list = document.getElementById("project-list");
  if (!list) return;
  try {
    const data = await api("/projects");
    list.innerHTML = "";
    if (!data.projects.length) {
      list.appendChild(el("li", "No projects shared with this profile.", "muted small"));
      return;
    }
    data.projects.forEach((project) => {
      const li = document.createElement("li");
      const b = el("button", "", "project-row");
      const badge = project.access === "owner" ? "owner"
        : project.access === "all" ? "all profiles, owner " + project.owner
        : "shared by " + project.owner;
      b.appendChild(el("span", project.name + " ", "project-name"));
      b.appendChild(el("span", badge, "project-badge"));
      // Show the tail of the path: the last segments are what
      // distinguish projects, and right-truncation ate exactly
      // those. The full path stays in the tooltip.
      const segments = String(project.path).split(/[\\/]+/)
        .filter(Boolean);
      const tail2 = segments.slice(-2).join("/");
      const shownPath = segments.length > 2
        ? "…/" + (tail2.length <= 28 ? tail2 : segments.at(-1))
        : project.path;
      b.appendChild(el("span",
        shownPath + (project.path_exists ? "" : " [missing path]"),
        "project-path"));
      b.title = project.path + (project.description
        ? "\n" + project.name + ": " + project.description : "");
      if (!project.path_exists) {
        b.disabled = true;
      } else {
        b.addEventListener("click", async () => {
          const status = document.getElementById("project-status");
          try {
            await api("/workspace/open", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ path: project.path }) });
            if (status) status.textContent = "Opened project " + project.name + ".";
            showPage("page-chat");
            await loadStatus(); await loadTree();
          } catch (e) {
            if (status) status.textContent = "Could not open " + project.name + ": " + e.message;
          }
        });
      }
      li.appendChild(b);
      list.appendChild(li);
    });
  } catch (e) {
    const status = document.getElementById("project-status");
    if (status) status.textContent = "Projects unavailable: " + e.message;
  }
}
on("refresh-learning", "click", loadLearning);
on("refresh-skills", "click", loadSkills);
on("refresh-ops", "click", loadOps);
on("refresh-teams", "click", loadTeams);
on("refresh-context", "click", loadContext);
on("refresh-checkpoints", "click", loadCheckpoints);
document.querySelectorAll("#sidebar-nav button[data-page]").forEach((b) =>
  b.addEventListener("click", () => {
    if (b.dataset.page === "learning") loadLearning();
    if (b.dataset.page === "skills") loadSkills();
    if (b.dataset.page === "messaging") loadOps();
    if (b.dataset.page === "teams") loadTeams();
  }));
on("new-profile-btn", "click", loadProfiles);


// Model picker: the list is the route's own /models answer, the
// current model is marked, search filters, and typing an id the
// route does not list saves it unverified with the warning shown,
// never as a fake confirmation.
function renderModelList(filter) {
  const list = document.getElementById("model-list");
  list.innerHTML = "";
  const q = (filter || "").trim().toLowerCase();
  const models = (modelCatalog && modelCatalog.models) || [];
  const shown = models.filter((m) => !q || m.id.toLowerCase().includes(q) || (m.label || "").toLowerCase().includes(q));
  if (!shown.length) {
    list.appendChild(el("li", q ? "No listed model matches. Press Enter to use \"" + filter.trim() + "\" unverified." : "No models listed for this route. Type a model id and press Enter.", "muted"));
    return;
  }
  shown.forEach((m) => {
    const li = el("li");
    const b = el("button", m.id + (m.label && m.label !== m.id ? "  " + m.label : "") + (m.current ? "  (current)" : "") + (m.listed === false ? "  (not in route list)" : ""));
    if (m.current) b.className = "model-current-row";
    b.addEventListener("click", () => chooseModel(m.id));
    li.appendChild(b);
    list.appendChild(li);
  });
}
async function openModelPicker() {
  openOverlay("model-modal");
  const provider = document.getElementById("provider-select").value;
  document.getElementById("model-current").textContent = "Loading models for " + provider + "...";
  document.getElementById("model-error").textContent = "";
  document.getElementById("model-search").value = "";
  try {
    modelCatalog = await api("/models?provider=" + encodeURIComponent(provider));
    document.getElementById("model-current").textContent =
      provider + " / " + (modelCatalog.current || "no model chosen") +
      (modelCatalog.source ? "  (list: " + modelCatalog.source + ")" : "");
    document.getElementById("model-error").textContent = modelCatalog.error || "";
    renderModelList("");
  } catch (e) {
    modelCatalog = null;
    document.getElementById("model-current").textContent = provider;
    document.getElementById("model-error").textContent = e.message;
    renderModelList("");
  }
  document.getElementById("model-search").focus();
}
async function chooseModel(model) {
  const provider = document.getElementById("provider-select").value;
  try {
    const result = await api("/model", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({provider, model})});
    currentModel = result.model;
    document.getElementById("model-btn").textContent = "Model: " + currentModel;
    document.getElementById("task-progress").textContent =
      "Model: " + result.provider + "/" + result.model + " (" + result.applies + ")" +
      (result.warning ? ". " + result.warning : "");
    document.getElementById("model-modal").classList.add("hidden");
    loadStatus();
  } catch (e) {
    document.getElementById("model-error").textContent = e.message;
  }
}
on("model-btn", "click", openModelPicker);
on("effort-select", "change", async (e) => {
  try {
    await api("/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({effort: e.target.value})});
  } catch (err) {
    document.getElementById("task-progress").textContent = "Effort: " + err.message;
    loadStatus();
  }
});
on("model-search", "input", (e) => renderModelList(e.target.value));
on("model-search", "keydown", (e) => {
  if (e.key !== "Enter") return;
  const typed = e.target.value.trim();
  if (typed) chooseModel(typed);
});
// Changing provider adopts that route's current/default model and
// persists the pair; a route with no model opens the picker
// instead of silently keeping the previous route's model.
on("provider-select", "change", async (e) => {
  const provider = e.target.value;
  try {
    const catalog = await api("/models?provider=" + encodeURIComponent(provider));
    if (!catalog.current) { openModelPicker(); return; }
    await chooseModel(catalog.current);
  } catch (err) {
    document.getElementById("task-progress").textContent = "Provider: " + err.message;
  }
});

// Plan mode presentation: a visible state, not a hidden flag.
// Leaving plan restores the mode that was active before it,
// never a hardcoded Ask.
let prePlanMode = "";
on("plan-toggle", "click", () => {
  const mode = document.getElementById("mode-select");
  const banner = document.getElementById("plan-banner");
  const toggle = document.getElementById("plan-toggle");
  const entering = mode.value !== "plan";
  if (entering) prePlanMode = mode.value;
  mode.value = entering ? "plan" : (prePlanMode || "ask");
  banner.classList.toggle("hidden", !entering);
  toggle.setAttribute("aria-pressed", entering ? "true" : "false");
  document.getElementById("status-mode").textContent = "mode " + mode.value;
});

// Slash command palette in the composer.
const SLASH = [
  ["/help", "slash help"], ["/status", "model, mode, context, cost"],
  ["/model", "show or switch model"], ["/effort", "reasoning effort"],
  ["/plan", "toggle plan mode"],
  ["/context", "context breakdown"], ["/checkpoints", "rewind picker"],
  ["/inbox", "learning inbox"], ["/memory", "bounded memory"],
  ["/skills", "skill library"], ["/mcp", "MCP servers, tools, prompts"],
  ["/team", "team panel"], ["/journey", "learning timeline"],
  ["/cron", "cron status"], ["/gateway", "gateway status"],
  ["/profile", "profiles"], ["/exit", "new chat"],
];
function runSlash(command) {
  const actions = {
    "/help": () => document.getElementById("cmd-btn").click(),
    "/status": loadStatus,
    "/model": () => openModelPicker(),
    "/effort": () => document.getElementById("effort-select").focus(),
    "/plan": () => document.getElementById("plan-toggle").click(),
    "/context": () => { showRightPane("context"); loadContext(); },
    "/checkpoints": () => { showRightPane("review"); loadCheckpoints(); },
    "/inbox": () => { showPage("page-learning"); loadLearning(); },
    "/memory": () => { showPage("page-learning"); loadLearning(); },
    "/skills": () => { showPage("page-skills"); loadSkills(); },
    "/mcp": () => { showPage("page-mcp"); loadMcp(); },
    "/team": () => { showPage("page-teams"); loadTeams(); },
    "/journey": () => { showPage("page-learning"); loadLearning(); },
    "/cron": () => { showPage("page-messaging"); loadOps(); },
    "/gateway": () => { showPage("page-messaging"); loadOps(); },
    "/profile": () => { openOverlay("profiles-modal"); loadProfiles(); },
    "/exit": () => document.getElementById("new-chat").click(),
  };
  if (actions[command]) actions[command]();
}
on("task-input", "input", (e) => {
  const palette = document.getElementById("slash-palette");
  const value = e.target.value.trim();
  if (!value.startsWith("/")) { palette.classList.add("hidden"); return; }
  palette.innerHTML = "";
  // MCP prompt skills join the palette beside the static rows,
  // as in the REPL. Picking one inserts the command so its
  // arguments can be typed; Enter fetches and sends it.
  if (!mcpSlashRows.length && value.startsWith("/m")) loadMcp();
  SLASH.concat(mcpSlashRows)
    .filter(([name]) => name.startsWith(value))
    .forEach(([name, desc]) => {
    const b = el("button", name + "  " + desc);
    b.addEventListener("click", () => {
      palette.classList.add("hidden");
      if (name.startsWith("/mcp__")) {
        e.target.value = name + " ";
        e.target.focus();
        return;
      }
      e.target.value = "";
      runSlash(name);
    });
    palette.appendChild(b);
  });
  palette.classList.toggle("hidden", !palette.children.length);
});
loadLearning(); loadSkills(); loadOps(); loadProfiles(); loadProjects();
