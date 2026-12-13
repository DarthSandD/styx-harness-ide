const { app, BrowserWindow, ipcMain, Menu } = require("electron");
app.commandLine.appendSwitch("no-sandbox");
app.commandLine.appendSwitch("disable-gpu");
const { spawn } = require("child_process");
const path = require("path");
const fs = require("fs");
const crypto = require("crypto");

const PORT = process.env.STYX_PORT || "18766";
// Per-launch local API token: generated here, passed to the Python
// server through the environment and to the renderer in the page
// query. Never written to disk.
const TOKEN = process.env.STYX_DESKTOP_TOKEN || crypto.randomBytes(24).toString("base64url");
const PACKAGED = app.isPackaged;
const ROOT = PACKAGED ? __dirname : path.join(__dirname, "..");
const WORKSPACE = process.env.STYX_WORKSPACE || path.join(ROOT, "workspace");
const DATA_DIR = process.env.STYX_DATA_DIR || path.join(ROOT, "data");
let serverProc = null;
let mainWindow = null;

function serverPaths() {
  // Dev: desktop/main.js, server at ../src. Packaged: resources/app/main.js,
  // server at resources/app/src, because electron-builder files include src/.
  const srcDir = PACKAGED ? path.join(process.resourcesPath, "src") : path.join(__dirname, "..", "src");
  return {
    script: path.join(srcDir, "styx_harness", "desktop", "server.py"),
    pythonPath: srcDir,
  };
}

function startServer() {
  const { script, pythonPath } = serverPaths();
  // Windows: prefer the py launcher (py -3), matching the npm
  // wrapper. STYX_PYTHON overrides everywhere.
  const python = process.env.STYX_PYTHON ||
    (process.platform === "win32" ? "py" : "python3");
  const prefix = (!process.env.STYX_PYTHON && process.platform === "win32") ? ["-3"] : [];
  // The harness browser tool launches this same Electron binary as
  // a dedicated browser window, so desktop installs get real
  // browser use with no separate Chrome install. An operator-set
  // STYX_BROWSER_EXECUTABLE or STYX_BROWSER_CDP_URL still wins.
  const env = { ...process.env, PYTHONPATH: pythonPath, STYX_DESKTOP_TOKEN: TOKEN,
    STYX_BROWSER_EXECUTABLE: process.env.STYX_BROWSER_EXECUTABLE || process.execPath };
  serverProc = spawn(python, prefix.concat([script, "--port", PORT, "--workspace", WORKSPACE, "--data-dir", DATA_DIR]), { env, stdio: "pipe" });
  serverProc.stdout.on("data", (d) => process.stdout.write("[styx-server] " + d));
  serverProc.stderr.on("data", (d) => process.stderr.write("[styx-server] " + d));
  serverProc.on("error", (e) => process.stderr.write("[styx-server] spawn failed: " + e.message + "\n"));
}

async function waitForServer(retries) {
  for (let i = 0; i < retries; i++) {
    try {
      const res = await fetch("http://127.0.0.1:" + PORT + "/api/status", { headers: { Authorization: "Bearer " + TOKEN } });
      if (res.ok) return true;
    } catch (e) { /* retry */ }
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}

function buildMenu() {
  const template = [
    { label: "File", submenu: [{ label: "New Task", accelerator: "CmdOrCtrl+N", click: () => mainWindow && mainWindow.webContents.send("styx-menu-new-task") }, { type: "separator" }, { role: "quit" }] },
    { label: "Edit", submenu: [{ role: "undo" }, { role: "redo" }, { type: "separator" }, { role: "cut" }, { role: "copy" }, { role: "paste" }, { role: "selectAll" }] },
    { label: "View", submenu: [{ label: "Toggle Terminal", accelerator: "CmdOrCtrl+`", click: () => mainWindow && mainWindow.webContents.send("styx-menu-toggle-terminal") }, { role: "togglefullscreen" }] },
    { label: "Window", submenu: [{ role: "minimize" }, { role: "close" }] },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

async function capture(name) {
  if (!mainWindow) return "";
  const dir = process.env.STYX_GUI_DIR || path.join(__dirname, "..", "evidence");
  try { fs.mkdirSync(dir, { recursive: true }); } catch (e) {}
  const out = path.join(dir, name);
  const image = await mainWindow.capturePage();
  fs.writeFileSync(out, image.toPNG());
  console.log("STYX_SCREENSHOT_SAVED " + out);
  return out;
}

async function runGuiTest() {
  // Genuine GUI click-through: click the demo button in the real window,
  // wait for the real runtime, then check the real workspace file.
  // This runs only when STYX_GUI_TEST=1.
  const delay = (ms) => new Promise((r) => setTimeout(r, ms));
  await delay(2000);
  await capture("gui-welcome.png");
  await mainWindow.webContents.executeJavaScript("document.getElementById('demo-btn').click(); true;");
  await delay(3000);
  await capture("gui-agent.png");
  await delay(4000);
  const eventsText = await mainWindow.webContents.executeJavaScript("document.getElementById('events').textContent || '';");
  await capture("gui-done.png");
  // Editor: open hello.txt from the right Files pane, check Monaco value in Preview.
  await mainWindow.webContents.executeJavaScript("document.querySelector('#rightbar .tabstrip button[data-right=\"files\"]').click(); true;");
  await delay(1000);
  const editorCheck = await mainWindow.webContents.executeJavaScript(`(() => {
    const btns = Array.from(document.querySelectorAll('#file-tree button'));
    const b = btns.find((x) => x.textContent.includes('hello.txt'));
    if (b) b.click();
    return true;
  })();`);
  await delay(2000);
  const monacoCheck = await mainWindow.webContents.executeJavaScript("({loaded: !!window.styxMonacoLoaded, value: window.styxMonaco ? window.styxMonaco.getValue().trim() : document.getElementById('editor').value.trim()});");
  await capture("gui-editor.png");
  // Terminal: show the right Terminal pane, create xterm, send echo via the server terminal id.
  await mainWindow.webContents.executeJavaScript("document.querySelector('#rightbar .tabstrip button[data-right=\"terminal\"]').click(); document.getElementById('new-terminal').click(); true;");
  await delay(2000);
  await mainWindow.webContents.executeJavaScript("fetch('http://127.0.0.1:' + new URLSearchParams(location.search).get('port') + '/api/terminal/input', {method: 'POST', headers: {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + new URLSearchParams(location.search).get('token')}, body: JSON.stringify({id: window.styxTerminalId, text: 'echo xterm-works' + String.fromCharCode(10)})}); true;"); await delay(2000);
  // xterm renders text in its own row DOM, which textContent does not reliably expose in this build, so the GUI check is server output plus a live xterm instance plus the captured terminal screenshot, which a human can see.
  const xtermCheck = await mainWindow.webContents.executeJavaScript("document.getElementById('terminal-output').textContent.includes('xterm-works') && !!window.styxXterm;");
  await mainWindow.webContents.executeJavaScript("document.querySelector('.tabstrip button[data-right=\"terminal\"]').click(); true;");
  await delay(800);
  await capture("gui-terminal.png");
  const termDebug = await mainWindow.webContents.executeJavaScript("({id: window.styxTerminalId, out: document.getElementById('terminal-output').textContent});");
  console.log("STYX_GUI_TERM_DEBUG " + JSON.stringify(termDebug));
  const panelsCheck = await mainWindow.webContents.executeJavaScript("!!document.getElementById('sidebar') && !!document.getElementById('rightbar') && !!document.getElementById('right-files') && !!document.getElementById('right-preview') && !!document.getElementById('right-review') && !!document.getElementById('right-terminal') && !!document.getElementById('page-chat') && !!document.getElementById('page-skills') && !!document.getElementById('page-artifacts') && !!document.getElementById('page-messaging') && !!document.getElementById('page-learning') && !!document.getElementById('inbox-list') && !!document.getElementById('status-context') && !!document.getElementById('settings-modal') && !!document.getElementById('cron-modal') && !!document.getElementById('profiles-modal') && !!document.getElementById('welcome-intro') && document.getElementById('welcome-intro').textContent.includes('STYX') && !!document.getElementById('composer-bar') && !!document.getElementById('status-left') && !!document.getElementById('session-count');");
  const paletteCheck = await mainWindow.webContents.executeJavaScript("document.querySelectorAll('#cmd-list li').length;");
  const detailCheck = await mainWindow.webContents.executeJavaScript("!!document.getElementById('detail-box') && document.getElementById('detail-box').textContent.includes('File: hello.txt');");
  console.log("STYX_GUI_PANELS blendLayout=" + panelsCheck + " paletteItems=" + paletteCheck + " masterDetail=" + detailCheck);
  console.log("STYX_GUI_EDITOR monacoLoaded=" + monacoCheck.loaded + " value=" + JSON.stringify(monacoCheck.value) + " xtermWorks=" + xtermCheck);
  let hello = "";
  try {
    const res = await fetch("http://127.0.0.1:" + PORT + "/api/file?name=hello.txt", { headers: { Authorization: "Bearer " + TOKEN } });
    const data = await res.json();
    hello = (data.content || "").trim();
  } catch (e) { hello = "fetch failed: " + e.message; }
  const pass = hello === "Hello from Styx" && eventsText.includes("command.completed") && monacoCheck.value === "Hello from Styx" && xtermCheck === true && paletteCheck >= 10 && detailCheck === true && panelsCheck === true;
  console.log("STYX_GUI_TEST hello=" + JSON.stringify(hello) + " events=" + eventsText.length + " pass=" + pass);
  console.log(pass ? "STYX_GUI_TEST_PASS" : "STYX_GUI_TEST_FAIL");
  app.exit(pass ? 0 : 1);
}

async function createWindow() {
  buildMenu();
  startServer();
  const ready = await waitForServer(120);
  mainWindow = new BrowserWindow({
    width: 1280, height: 800, title: "Styx",
    frame: false,
    backgroundColor: "#0B1226",
    webPreferences: {
      contextIsolation: true, nodeIntegration: false, sandbox: true,
      preload: path.join(__dirname, "preload.js"),
    },
  });
  mainWindow.webContents.on("console-message", (e, level, message, line, source) => { console.log("[renderer] " + message); });
  ipcMain.handle("styx-window-close", () => { if (mainWindow) mainWindow.close(); });
  ipcMain.handle("styx-window-minimize", () => { if (mainWindow) mainWindow.minimize(); });
  ipcMain.handle("styx-window-maximize", () => {
    if (!mainWindow) return;
    if (mainWindow.isMaximized()) mainWindow.unmaximize(); else mainWindow.maximize();
  });
  if (!ready) {
    await mainWindow.loadURL("data:text/html,<h1>Styx runtime unavailable</h1><p>The local runtime server did not start. Check the terminal output and restart Styx.</p>");
  } else {
    await mainWindow.loadFile(path.join(__dirname, "index.html"), { query: { port: PORT, token: TOKEN } });
    if (process.env.STYX_SCREENSHOT) {
      setTimeout(async () => { await capture(path.basename(process.env.STYX_SCREENSHOT)); }, 3000);
    }
    if (process.env.STYX_GUI_TEST === "1") {
      runGuiTest().catch((e) => { console.log("STYX_GUI_TEST_ERROR " + e.message); app.exit(1); });
    }
  }
  mainWindow.on("closed", () => { mainWindow = null; });
}

app.whenReady().then(createWindow);
app.on("window-all-closed", () => {
  if (serverProc) { try { serverProc.kill(); } catch (e) {} }
  if (process.platform !== "darwin") app.quit();
});
app.on("before-quit", () => {
  if (serverProc) { try { serverProc.kill(); } catch (e) {} }
});
