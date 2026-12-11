# Styx

Styx is a local-first desktop AI Harness IDE for supervising AI coding
agents. It is a real Electron desktop application, not a CLI-only
harness and not a browser dashboard. The desktop window talks to a
real Python runtime on localhost, which runs a bounded agent loop,
classifies commands, asks for exact approval, and keeps a complete
audit trail.

The desktop interface is the primary product. The CLI remains for
automation and testing, but it is not presented as the finished Styx
product.

## What Styx does

- Open and manage a project workspace, with a real file tree
- Start a natural-language agent task, with structured events
- Show proposed commands and ask for exact approval before execution
- Edit and save real files, with a Changes view and a real diff
- Run a separate user terminal, clearly labelled as user-controlled
- Review sessions, memory, audit logs, and settings in the app
- Configure mock or OpenAI-compatible providers, and test a provider
  endpoint, without storing a key in a normal config file
- Run in demo mode with no key and no network

## Architecture

```mermaid
flowchart LR
  Electron --> HTTP
  HTTP --> Runtime
  Runtime --> Provider
  Runtime --> Policy
  Policy --> Approvals
  Runtime --> Terminal
  Terminal --> Workspace
  Runtime --> Sessions
  Runtime --> Memory
  Runtime --> Audit
```

Electron main (desktop/main.js) spawns the Python runtime server
(src/styx_harness/desktop/server.py) on 127.0.0.1:18766 by default,
waits for /api/status, then loads desktop/index.html. The renderer
has no Node access and no shell access. Every path, command, and file
operation is re-validated by the runtime server, so a compromised
renderer cannot bypass policy.

The runtime itself is the renamed and extended agent harness:
bounded loop, tool registry, terminal tool, workspace manager, risk
classifier, policy engine, approval manager, session store, memory
store, audit logger, mock provider, and OpenAI-compatible provider.

## Installation

Python 3.10 or later, standard library only for the runtime.
Node 24 and npm for the desktop shell.

```
cd styx-harness-ide
./styx --version
cd desktop
npm install
```

The Electron version installed in this build is 45.2.1. Running as
root in this VM needs --no-sandbox, which the start script and
main.js already set. D-Bus errors in the Electron log are non-fatal
in a container without a system bus.

## Development mode

```
cd styx-harness-ide/desktop
npm start
```

This launches Electron, which spawns the runtime server with
workspace ./workspace and data ./data under styx-harness-ide, unless
STYX_WORKSPACE and STYX_DATA_DIR are set.

To run the runtime server alone, for API testing:

```
PYTHONPATH=src python3 src/styx_harness/desktop/server.py \
  --port 18766 --workspace ~/workspace/styx-demo-ws \
  --data-dir ~/workspace/styx-harness-ide/data
```

## Demo mode

In the app, click Run demo task, or via the API:

```
curl -X POST http://127.0.0.1:18766/api/task/start \
  -H 'Content-Type: application/json' \
  -d '{"task":"Create hello.txt, write '\''Hello from Styx'\'', list the workspace, verify the file contents, and explain the completed work.","provider":"mock","permission_mode":"ask"}'
```

Demo mode needs no key, no network, and no paid service. It creates
hello.txt, lists the workspace, verifies the file, and explains the
work, through the real runtime, policy, session store, and audit log.

## Provider setup

Settings, in the app or via /api/settings, include provider, model,
base URL, and permission mode. A key is never written to settings.json
or to a session file. For a real model, set STYX_API_KEY in the
environment that launches the runtime, and use provider
openai_compatible with a base URL such as
http://127.0.0.1:20128/v1 and a model such as darren1 or Claude111 on
that local router. Use /api/providers/test to check a base URL and
list models, without sending a key in that request.

## Permission modes

- Observe: read-only low-risk work only, no automatic file changes.
- Ask: safe reads run automatically, file changes and risky commands
  need approval, outside the workspace is always denied.
- Trusted workspace: low-risk and ordinary workspace file changes run
  automatically, medium and high still need approval, outside the
  workspace is always denied, always-prohibited operations stay
  prohibited in every mode.

There is no unrestricted mode and no disable-all-security mode.

## Testing

```
cd styx-harness-ide
python3 -m unittest discover -s tests -v
node --check desktop/main.js
node --check desktop/app.js
```

Backend tests at v2: 30 tests, all passing, including 3 new desktop
tests for events, changes and diff, user terminal, server demo, and
server approval. GUI click-through test: STYX_GUI_TEST=1 launches the
real Electron window under Xvfb, clicks Welcome then Run demo, opens
hello.txt in Monaco, creates an xterm terminal, sends echo xterm-works,
and checks hello.txt, Monaco value, and terminal output. That test
passed for both the development launch and the packaged Linux launch,
with screenshots in evidence/gui-*.png. Frontend component tests in a
test framework were not added; the GUI test is the component and
end-to-end coverage for the main flows.

## Project structure

- desktop/: Electron main, HTML, CSS, JS, package.json
- src/styx_harness/: runtime, policy, workspace, sessions, memory, audit
- src/styx_harness/desktop/: event protocol, app state, HTTP server
- tests/unit/: terminal, policy, redaction, runtime, desktop
- tests/integration/: CLI demo end to end
- config/example.yaml, examples/demo-task.md
- evidence/welcome.png: genuine screenshot from the Electron launch
- docs/protocol.md: desktop/runtime event protocol

## Troubleshooting

- Runtime unavailable in the window: the server did not start within
  the wait window. Check the Electron terminal output, then run the
  runtime server alone as above and confirm /api/status.
- Port 18766 in use: stop the previous server process, or set
  STYX_PORT to another localhost port before launching Electron.
- /tmp full: the VM /tmp is a 512 MB tmpfs. Do not copy Electron
  node_modules into /tmp, and keep demo workspaces under home.
- Electron as root: use --no-sandbox, already set in npm start and
  in main.js. D-Bus errors without a system bus do not stop the app.

## Hermes home look, v6

Corrected against a real Hermes Desktop home screenshot in the
source repo (apps/desktop/pr-assets/session-source-folders.png),
read with my own eyes. V5 had the shell structure but not the home
look: boxed sidebar sections, stacked selects, a form-like center,
and an always-visible right rail. V6 matches the home view: a
traffic-light titlebar with small text controls only, a plain left
sidebar with New session, Skills & Tools, Messaging, Artifacts,
a borderless search field, blue PINNED and SESSIONS labels with a
real count, session rows as a dot plus a truncated title, and
profile squares at the bottom; a centered large blue STYX hero
with an own subtitle, not the Hermes hero text, and no Hermes
background image; a single-line composer bar at the bottom center
with a plus button, a prompt input, and a black circular send
button; a thin statusbar with runtime state on the left and the
model select and version on the right; and a right rail hidden on
home, shown only when a file, preview, review, or terminal pane
opens. Permission mode moved to Settings, the model picker moved
to the statusbar, and runtime.ready is a status signal, not a
transcript row. Deliberately not copied: Hermes hero text,
subtitle wording, background image, brand mark, and UI copy
verbatim. No mic button, because Styx has no voice input and none
is faked. Transcript rows are still compact event rows, not
Hermes assistant-ui bubbles or markdown, which remains a deeper
difference. V6 packages verified 2026-11-03: Linux unpacked 299 MB, Windows
zip 152 MB, 280 entries, zip test clean, containing
win-unpacked/Styx.exe (383 MB unpacked) and the Python runtime
with tools/files.py. The zip's app code contains composer-bar,
STYX hero, status-left, and showRightPane, with no old
composer-provider, confirming v6 home code is inside. Windows
launch was NOT verified on Windows, because this VM has no
Windows and no Wine; only the zip structure was verified here.
A Windows NSIS installer was not built, because Wine is
unavailable. Both packages need Python 3 on the user machine.

## Hermes Desktop shell, v5

Rebuilt from a direct read of the Hermes Desktop source in the
sparse clone (apps/desktop, commit 25b5001), with evidence in
docs/rea/hermes-desktop-shell.md. Styx code is original, no Hermes
code, brand mark, copy, or assets were copied. What changed from v4,
and why v4 looked different: v4 used liquid glass cards, a left nav
that switched side panels, a right Preview | Terminal tabstrip, a
bottom terminal panel, and center Editor/Diff/Welcome tabs. Hermes
Desktop does none of those. Hermes is flat, not boxed, with tokens
not literals, chat as the home surface, pages as durable
destinations, overlays as short tasks, and panes as working context.

V5 shell, in Styx's own HTML/CSS/JS: titlebar band with left cluster
(Sidebar, Settings, Panes) and platform window controls (left on
macOS/Linux, right on Windows); left rail 237px with Sessions | Bots
tab strip, session search, Projects owning the workspace folder, and
Pages (Chat, Skills, Artifacts, Messaging) plus Overlays (Settings,
Cron, Profiles, Memory, Audit); center Chat with transcript, task
progress above the composer, model picker in the composer, and a
chat statusbar; right rail with Files, Preview, Review, Terminal
panes (Files and Review 237px, Preview and Terminal 420px), where
Files is the project tree, Preview hosts Monaco and the detail box,
Review hosts git status and diff, and Terminal hosts xterm and stays
alive while hidden. Settings, Cron, Profiles, Memory, and Audit are
overlay cards with shadow-nous and a hairline, returning to chat on
close, not side panels. Tokens follow Hermes light: foreground
#17171a, primary #0053fd, background seed #f8faff, sidebar seed
#f3f7ff, card white, neutral chrome #f3f3f3; dark: chrome #0d0d0e,
sidebar #0a0a0b, card #161618. No glass blur, no card-in-card, no
boxed panels. V4 desktop files are preserved in
desktop/v4-backup/.

Still not a full Hermes: voice, HUD, Quick Entry, bot-to-bot group
chats, memory graph map, messaging gateway, local model install,
VS Code theme import, full git commit/push/PR, profiles, gateway,
plugins, drag sash resizing, and 70 plus CLI subcommands are not in
Styx and are not faked. Messaging is an honest empty state. Window
launch on Windows is still unverified here, no NSIS installer.

## Claude-smart agent loop, master-detail, command palette, v4

The agent loop is no longer terminal-only. New file tools in
src/styx_harness/tools/files.py, workspace scoped, no shell:
read_file, write_file, list_files, search_files. Read, list, and
search are low risk and read only. Write is medium risk and goes
through the same approval manager as a terminal command, with an
approval key that includes the file path and the SHA-256 of the exact
content, so approving one content does not approve a different
content to the same path. The OpenAI-compatible provider prompt now
teaches the plan used by a careful coding agent: list, then read
before changing, then make the smallest safe change, then verify
with a read, a list, or a test, then finish with a plain summary,
and never claim success without a tool result that shows it.
File-tool loop is covered by tests in
tests/unit/test_file_tools.py and tests/unit/test_runtime_file_tools.py.

The right sidebar is now a real master-detail view: pick a file,
artifact, or session on the left, its detail shows in the right
Preview pane, in the Detail box, while the editor tab is where you
edit. The command palette (Ctrl/Cmd+K) is now 20 real actions,
filterable by typing, Enter runs the first match, including New
chat, Start demo, Open/Create workspace, Open settings, sessions,
artifacts, git review, memory, audit, search, explorer, agent chat,
Toggle terminal, Show preview, Mock or 9Router provider, and
Refresh files, changes, and sessions. A pre-existing bug was fixed
in v4: the artifact list called openFile, which did not exist, so
artifact clicks would have failed; openFile is now a real function
shared by the file tree and the artifact list.

Live model check, v4, honest result: the local 9Router at
http://127.0.0.1:20128/v1/models is live and lists darren1 and
Claude111, but a chat completion with no key returned HTTP 401
Unauthorized. Styx reads its key only from the STYX_API_KEY
environment variable, never from a checked-in file, so a live
Claude111 run needs that variable set; it was not guessed or
extracted here. Claude111 is a router model name, not a claim that
the reply comes from Anthropic Claude, and the router's own model
list is the evidence for that name.

This is still not a full 1:1 of Hermes. What is 1:1 is layout and
the core chat, sessions, projects, artifacts, git review
(Uncommitted only), terminal, and settings functions. Still NOT in
Styx, and not faked: voice, HUD mode, Quick Entry, bot-to-bot group
chats, memory graph map, messaging gateway, local model install,
VS Code theme import, Git commit, push, and PR, Hermes profiles,
gateway, plugins, and its 70 plus CLI subcommands. A full 1:1 of
every Hermes function would be a port of Hermes itself, not Styx's
own code, and is not claimed here.

## Hermes layout, Apple liquid glass style, v3

Layout follows the public Hermes Desktop docs, with own code and a
different style: chat-first center, left sidebar with Sessions | Bots
tab strip, Projects, Artifacts, Git review, Skills, Cron, Profiles,
and Settings, right sidebar with Preview and Terminal, composer with
a model picker, task progress above the composer, and a chat status
bar. Liquid glass is translucent sidebar, toolbar, tab strips, and
modals with blur 24, saturate 180, a specular top highlight, and
rounded glass cards. No Hermes branding, copy, assets, or code were
copied. Hermes functions that are NOT in Styx, and are not faked:
voice, HUD mode, Quick Entry, bot-to-bot group chats, memory graph
map, messaging gateway, local model install, VS Code theme import,
and Git commit, push, and PR. Git review in Styx is Uncommitted
status and diff only, via a new /api/git endpoint.

## Apple-like look, v2

The window is frameless with functional traffic-light controls on the
left (close, minimize, maximize, via Electron IPC, not decorative),
a translucent sidebar and title bar, a centered title, a segmented
Agent, Editor, Changes, Welcome control, system font, blue accent,
rounded controls, and spring-like transitions with a reduced-motion
fallback. The editor is Monaco 0.57, bundled offline in
desktop/vendor/monaco/vs, with a textarea fallback if Monaco fails.
The terminal is xterm.js 6.0, bundled offline in desktop/vendor/xterm,
with a plain output panel below it as a readable fallback. On Windows
the same left traffic lights are used, by design, because the brief
asked for a fully Apple-like look on Windows too.

## Production packages, v5 verified

Linux unpacked: desktop/dist/linux-unpacked/styx, 299 MB.
Windows zip: desktop/dist/Styx-0.1.0-win.zip, 152 MB, 280 entries,
testzip clean, containing win-unpacked/Styx.exe (383 MB unpacked)
and resources/src with the Python runtime, including tools/files.py.
The zip's resources/app/app.js contains showPage, showRightPane,
and the wide rightbar flag, and no old data-view explorer nav,
confirming v5 shell code is inside. Windows launch was NOT
verified on Windows, because this VM has no Windows and no Wine;
only the zip structure was verified here. A Windows NSIS installer
was not built, because Wine is unavailable. Both packages need
Python 3 on the user machine (python3 on Linux, python on Windows),
because the runtime server is Python, not a bundled binary.

## Production packages, v4

Linux unpacked: desktop/dist/linux-unpacked/styx, 299 MB.
Windows zip: desktop/dist/Styx-0.1.0-win.zip, 152 MB, 280 entries,
testzip clean, containing win-unpacked/Styx.exe (383 MB unpacked)
and resources/src with the Python runtime, including the new
tools/files.py. The zip's resources/app/app.js contains
STYX_COMMANDS and detail-box, confirming v4 app code is inside.
Windows launch was NOT verified on Windows, because this VM has no
Windows and no Wine; only the zip structure was verified here.
A Windows NSIS installer was not built, because Wine is unavailable.
Both packages need Python 3 on the user machine (python3 on Linux,
python on Windows), because the runtime server is Python, not a
bundled binary. A GUI-test-only screenshot tweak to desktop/main.js
came after this package build and does not change the shipped app.

## REA and Hermes, v2

REA 6.7.0 was run on the Hermes web bundle in the installed
hermes-venv (web_dist, 1.98 MB minified JS). The static parse was
interrupted by heap exhaustion in the REA worker, so REA returned an
inventory and Electron boundary evidence only, no component or route
reconstruction, and no Hermes UI copy was used. Observable Hermes
patterns that were used, at behavior level only, are: a desktop app
that launches a local runtime, a chat and sessions model, a
keyboard-navigable picker with search and dim secondary text, and a
numbered fallback when a rich UI is unavailable. No Hermes branding,
copy, assets, or code were copied.

## Known limitations

See the final report and SECURITY.md. In short: no container or VM
isolation, text-based risk classification, no Windows launch
verification, no NSIS installer, no Tauri build, and session resume
in the GUI is inspection only.

## Roadmap

1. Windows launch verification on a real Windows machine, then an
   NSIS installer if Wine or a Windows builder becomes available.
2. Native tool calling for OpenAI-compatible providers.
3. Session resume in the GUI, not just session inspection.
4. File patch tool behind the same policy engine.

## Migration note

Styx Harness IDE was built from the earlier Forge Harness backend,
renamed to Styx, with package styx_harness, CLI styx, and environment
prefix STYX_. The old Forge project was not overwritten. A separate
project named Styx, the skills router in ~/workspace/styx/, was not
touched, and this IDE lives in ~/workspace/styx-harness-ide/ to avoid
that clash. The name clash between the two Styx projects is a known
product naming issue to resolve before any public release.
