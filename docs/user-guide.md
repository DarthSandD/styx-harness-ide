# Styx user guide

## Surfaces

Styx has one runtime and four surfaces: the CLI (`styx run` and
friends), the interactive REPL (`styx repl`), the Electron
desktop IDE, and an Agent Client Protocol (ACP) server
(`styx acp`) that editors can drive. All of them use the same
session service, policy engine, exact approvals, and event log.

## Install and first run

Requirements: Node 18 or newer, Python 3.10 or newer. On Windows
the wrapper tries the `py` launcher first, then `python`, then
`python3`. Set `STYX_PYTHON` to choose an interpreter explicitly.
If no suitable Python is found, the wrapper exits 127 and says
what it tried.

```
npm install -g styx-harness        # when published
npm install -g ./styx-harness-0.2.0.tgz   # from a tarball
styx demo --workspace ./workspace --data-dir ./data
```

The demo is offline and deterministic. First run is local-only:
the desktop defaults to the mock provider, and provider keys are
read from the environment only (`STYX_API_KEY`,
`ANTHROPIC_API_KEY`, `STYX_SEARCH_API_KEY`,
`STYX_TELEGRAM_TOKEN`). Keys are never written to config files.

## CLI reference

Global flags work before or after the subcommand: `--workspace`,
`--data-dir`, `--profile`, `--provider`, `--model`, `--base-url`,
`--permission-mode {observe,ask,auto,trusted,plan}`,
`--sandbox {off,workspace-write,read-only}`, `--trust-workspace`,
budget flags (`--max-iterations`, `--max-total-tokens`,
`--max-cost-usd`, and friends), and `--config`. Run
`styx <command> --help` for the exact flags of each command; this
table is checked against that help.

Subagent spend has an aggregate ceiling, not just per-child caps:
`--fanout-max-total-tokens` / `--fanout-max-cost-usd` (settings
`fanout_max_total_tokens` / `fanout_max_cost_usd`, env
`STYX_FANOUT_MAX_TOTAL_TOKENS` / `STYX_FANOUT_MAX_COST_USD`) bound
what all descendants of one session run may spend together. Parallel
siblings and nested children share the one ceiling: an explicit
delegate budget reserves its ask, every child debits its turns as
they happen, a child stops when the aggregate crosses, and a new
child is refused once the ceiling is exhausted. With no fan-out
ceiling set, the session `--max-total-tokens` / `--max-cost-usd`
budget bounds the aggregate instead; a child's grant is always
what remains, never the full parent cap again. Cost ceilings bind
only when cost is actually reported or a price table is set.
These ceilings are operator configuration: an untrusted workspace
cannot set them, nor the session ceilings they are measured
against.

| Command | Purpose |
|---|---|
| `styx run --task "..."` | Run one task. `--interactive` prompts for exact approvals. `--output-format json` prints a JSON envelope. `--output-schema file.json` requires schema-valid output. Exit 0 finished, 1 stopped, 3 schema-invalid. |
| `styx demo` | Offline mock demo. No key, no network. |
| `styx repl` | Interactive session with slash commands (below). |
| `styx sessions list\|show\|replay\|resume` | Inspect, replay, or continue sessions from the event log. |
| `styx context` | Context budget by category (estimates). |
| `styx repomap --budget N` | Ranked repository map within a token budget. |
| `styx config explain` | Settings scopes and where each value came from. |
| `styx doctor [--json]` | Read-only setup diagnostics: Python, workspace, settings, trust, provider route and key presence, event-log integrity and hash chain, sandbox backend, browser, git, gateway, voice, memory caps, and MCP config. Exit 1 only when a check fails. |
| `styx acp` | Agent Client Protocol server for editors: newline-delimited JSON-RPC 2.0 over stdio, stdout protocol-only. See the ACP section below. |
| `styx trust` | Trust this workspace for project hooks, allow rules, skills, MCP, and plugins. |
| `styx checkpoints list\|restore <id>` | Shadow-git checkpoints, files restore (CLI); REPL `/rewind` also rewinds conversation. |
| `styx agents list\|show <name>` | Subagent profiles. |
| `styx background start\|list\|status\|output\|cancel` | Detached background sessions with durable state. |
| `styx worktree list\|merge\|discard` | Isolated child checkouts and explicit merge-back. |
| `styx memory show\|inbox\|propose\|approve\|reject` | Bounded MEMORY.md and USER.md through staged approval. |
| `styx skills list\|show\|propose\|inbox\|approve\|reject\|pin\|restore\|rollback` | Skill library and staged skill changes. |
| `styx inbox list\|show\|approve\|reject` | Unified learning inbox. |
| `styx search <query>` | FTS5 keyword search over past sessions. |
| `styx learn <file\|url\|session>` | Distil a source into a skill proposal in the inbox. |
| `styx reflect --session <id>` | Reflect on a finished session into the inbox. |
| `styx journey` | Audit timeline of proposals, decisions, curator actions, rollbacks. |
| `styx curator run\|status` | Skill aging, telemetry, consolidation proposals. |
| `styx trajectory export <session\|all> --out file` | Deterministic redacted JSONL export. |
| `styx profile list\|create\|show\|use\|clone\|delete` | Isolated profiles. |
| `styx cron add\|parse\|list\|show\|remove\|enable\|disable\|run-now\|tick\|daemon\|history` | Durable cron jobs. |
| `styx gateway telegram\|discord\|slack\|email\|signal\|whatsapp run\|status\|pair` | Messaging gateway. |
| `styx recipe list\|show\|validate\|run` | Recipes and the deterministic DAG runner. |
| `styx mcp list\|health\|tools` | MCP servers, health, deferred tools, and MCP prompt skills. |
| `styx plugins list\|show` | Checksum-pinned code plugins and refusals. |
| `styx workflow list\|show\|validate\|run\|resume` | Dynamic workflow runs. See Dynamic workflows below. |
| `styx browser status\|check` | Browser tool readiness: executable or CDP endpoint found, without launching anything (`check` also probes an attached endpoint). |

## REPL slash commands

Type `/` for the palette, or a partial command such as `/mem` to
list matches. `/help` and `/commands` list everything.

- `/status`: status line with provider, model, mode, context
  estimate, cost (unknown unless the provider reports it or local
  rates are set), and profile. The status line also prints after
  each task.
- `/model [name]`: show the model, or switch model mid-session.
  The conversation and approvals carry over.
- `/team [name]`: agent teams roster, unread peer messages, and
  shared tasks. See Agent teams below.
- `/workflows [id]`: dynamic workflow runs, list or show one.
  See Dynamic workflows below.
- `/image <path>`: attach an image (PNG/JPEG/GIF/WebP, 5 MiB
  max, repeatable up to 8) to your next message; `/image clear`
  drops pending attachments. Headless: `styx run --image PATH`.
  Image data is not saved in the session record; a resumed
  session shows the model a placeholder with the file name.
- `/advisor [question]`: consult the advisor model for a second
  opinion on the work so far. The advice prints in the terminal
  (it is not injected into the conversation) and is advisory
  only. See Advisor consult below.
- `/plan`: toggle plan mode (read-only, plan file output).
- `/context`: context budget by category.
- `/checkpoints`, `/rewind [n] [both|code|conversation|summary]`: numbered rewind picker; restore code and/or conversation to a checkpoint (default both), or summarize everything after it. Conversation points are recorded per checkpoint in the session; older checkpoints without a point refuse conversation rewind instead of guessing, code-only still works. The full transcript stays in the session event log.
- `/permissions`, `/config`: mode, rules, and settings provenance.
- `/skills [name|inbox]`, `/memory`, `/inbox [show|approve|reject
  <id>]`, `/learn <src>`, `/journey`, `/search <q>`, `/reflect`:
  the learning plane. MCP prompts list beside local skills as
  `mcp__<server>__<prompt>`.
- `/mcp__<server>__<prompt> [args]`: load an MCP prompt as a
  skill and send it as your message. Arguments are `key=value`
  or positional in declaration order; a missing required
  argument errors before anything is fetched. The fetched text
  is shown first and labelled untrusted external content. The
  model can load the same prompt through the skill tool, but
  that path needs exact human approval before fetching, like
  `mcp_call`, and a permission deny rule blocks both paths.
  Servers without prompts support simply contribute none.
- `/agents`, `/background`, `/profile`, `/cron`, `/recipes`,
  `/gateway`, `/plugins`, `/mcp`: status views.
- `/compact`: compact the conversation now, with re-injection.
  The output names the summary source (model-written or
  extractive, with the fallback reason when the model summary
  could not be used). See Compaction below.
- `/exit`: leave.

Approval prompts show the exact command or, for edits and writes,
the exact diff, plus the working directory and reasons. Approving
covers that exact action only.

## Steering a running turn (full-screen only)

In the full-screen TUI (`styx tui` / `styx repl --fullscreen`) the
composer stays live while a turn runs. Type a message and press
Enter to queue it: it shows in the scrollback as `queued: ...`,
the status row shows how many are queued, and the message is
delivered to the model as a user message at the next turn
boundary. A queued message also prevents the session ending on a
final answer; the model takes another turn with your message
instead. Up to 20 messages can be queued; if the queue is full
the text stays in the composer.

Esc or Ctrl-C while busy interrupts the turn at the next boundary
and keeps whatever you have typed in the composer. Approval and
question prompts still own the keyboard while they are open, so
steering pauses until you answer them.

Slash commands typed while busy are queued as plain text for the
model; they are not executed mid-turn. Send them again at the
prompt if you meant the command. If a turn ends or is interrupted
with messages still queued, they are carried over into the
composer so you can send or edit them.

The line REPL has no mid-turn input: typing waits until the turn
finishes. Steering needs the full-screen surface.

## Ghost-text autocomplete (full-screen only)

As you type in the full-screen composer, a dim suggestion may
complete the line from your prompt history (the most recent entry
with that prefix). While the slash palette is open the suggestion
mirrors its highlighted command instead. Press Right-arrow at the
end of the line, or Tab, to accept the suggestion; Esc dismisses
it without clearing your text; typing or Backspace updates it.
The suggestion is never sent unless you accept it. It stays off
while a turn is running, while a prompt modal is open, while you
browse history with Up/Down, and in multiline input.

After a turn finishes, the empty composer instead shows a dim
predicted next prompt. Tab or Right accepts it into the composer
(it never sends itself), Esc dismisses it, typing clears it, and
Enter on the empty composer never submits it. Live providers
predict through the session route in the background (the local
heuristic shows first and stands if the model route fails); the
mock provider uses the local heuristic only. Set
`next_prompt_suggestions` to false in settings, or
`STYX_NEXT_PROMPT_SUGGESTIONS=0`, to turn it off. The line REPL
has no ghost surface and is unchanged.

## Configuration

Layers, lowest precedence first: user settings
(`~/.styx/settings.json`, or the profile home), project settings
(`<workspace>/.styx/settings.json`), local settings
(`<workspace>/.styx/settings.local.json`), an explicit `--config`
file, environment variables, then CLI flags. Project and local
scopes load hooks, allow rules, skills, MCP servers, and plugins
only in a trusted workspace. `styx config explain` shows the
provenance of every value. See `.env.example` and
`config/example.yaml` in the repository for the full list.

Permission modes: `observe` (read-only, including shell
inspection limits), `plan` (read-only plus a plan file), `ask`
(exact approval for mutations), `auto` (a classifier model
reviews low/medium exact approvals first and escalates the
rest to the human prompt; `--auto-classifier-model` or
`STYX_AUTO_CLASSIFIER_MODEL` names the reviewer model on the
same route, default the session model; high risk, permission
rule asks, credential fills, and other force-approval actions
never reach the reviewer, and review stops for the session
after `STYX_AUTO_MAX_CONSECUTIVE_ESCALATIONS` escalations in a
row, default 3), `trusted` (medium risk auto-approved, high
risk still asks). An untrusted workspace cannot select a
permission mode, pre-approve risk classes, or pick the
reviewer model through project settings. Permission rules use
deny over ask over allow with specifiers such as `Bash(git *)`,
`WebFetch(example.com)`, and `Edit(src/**)`. MCP calls take
granular rules: deny or ask on one argument with
`mcp__github__create_pull_request(repo:acme*)`, a whole tool with
`mcp__github__create_pull_request`, or a whole server with
`mcp__github`. Parameter rules are deny/ask only and an allow rule
must name one exact server/tool, so a pattern can restrict a call
but never pre-authorize one; invalid rules surface as settings
warnings. The legacy `mcp_call(tool_name)` form still matches by
tool name alone, on any server, under the same precedence. The
sandbox dial
(`--sandbox`) is separate from approvals; add
`--sandbox-required` to fail closed when no sandbox backend is
available. Sandbox ask paths list paths a sandboxed command
cannot open until you approve them, in user settings as
`sandbox: {filesystem: {ask: [...]}}` (or `sandbox_ask_paths`, or
`STYX_SANDBOX_ASK_PATHS` path-separated). An entry is a path
string (`~/Notes`, absolute, or workspace-relative) or an object
with `path`, optional `access: "write"` (block only writes; the
default blocks reads and writes), `reason` shown in the prompt,
and `yesLasts: "always"` to persist the approval in
`<data_dir>/sandbox-ask-allow.json` (delete that file to revoke;
the default lasts the session). A command naming a pending ask
path prompts before it runs; headless runs block naming the
path. Approval never unhides a credential store, and an
untrusted workspace cannot list ask paths. Only sandboxed shell
commands are gated; file tools follow permission rules.

### Hooks

Hooks are user-configured commands (settings `hooks`, per event:
`PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `SessionStart`,
`SessionEnd`, `Stop`, `PreCompact`, `PostCompact`,
`SubagentStart`, `SubagentStop`) that receive a JSON payload on
stdin. Matchers select by tool name for tool events, by trigger
(`manual`/`auto`) for compaction events, and by agent profile
name for subagent events. Exit 2
denies with the stderr text as the reason; exit 0 may print a JSON
object with `decision` (`allow` or `deny`) and `reason`. A hook may
also return context for the model and a message for you:

```json
{
  "systemMessage": "shown to you, never sent to the model",
  "hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "facts the model should see"
  }
}
```

A top-level `additionalContext` is accepted too; when both forms
are present both are collected. Context from all matching hooks
accumulates in hook order, is stripped of terminal control
characters, and is capped at 10,000 characters per hook and 30,000
per event. It reaches the model labelled as hook output, never as
your words: `SessionStart` and `UserPromptSubmit` context arrives
as labelled messages before the first model call (session context
first), and `PreToolUse` and `PostToolUse` context rides in the
tool result. A denied prompt injects no context at all;
`PostToolUse` context still attaches when that hook denies,
because the tool already ran. `Stop` and `SessionEnd` context is
recorded but not injected, since there is no next turn; their
`systemMessage` still reaches you. A `hookSpecificOutput` naming a
different event is ignored with a warning. On `PreToolUse`, a hook
may also return `hookSpecificOutput.updatedInput` (replaces the
tool input before approval; last hook wins) and
`hookSpecificOutput.permissionDecision` (`allow`, `deny`, or
`ask`; precedence deny > ask > allow, and an allow only skips the
approval prompt, never hard blocks). `PreCompact` fires only when
compaction would actually run; denying it blocks that compaction,
and its context rides after the compaction. `PostCompact` sees
the compaction report; denying it is recorded but cannot undo
the compaction. `SubagentStart` can deny a child from starting
and add context to its instructions. `SubagentStop` can deny a
finished child stopping, sending the reason back as a
continuation at most twice; its final context is appended to the
summary the parent reads.

A hook on a non-blocking event (`PostToolUse`, `Stop`,
`SessionEnd`, `SessionStart`, `PostCompact`, `SubagentStop`) may
set `"async": true` and an optional `"timeout"` in seconds (up to
a day). It is started at the event and not awaited, so it can
watch something outside the session: a CI run, a file, a queue.
When it exits 0 printing JSON with a `"wake"` text, the host
starts a new turn in the now-idle session with that text,
labelled as hook output (plus any `additionalContext`). Plain
stdout, a non-zero exit, or a timeout never wakes. This works in
gateway chats (the reply goes to the chat, approvals still ask in
chat, and the chat now continues its bound session across
messages) and on the desktop (a busy session is steered instead;
a session you switched away from drops the wake visibly). A wake
turn runs under the same permission mode and tool restrictions
as the turn that armed the hook. Wakes chain at most twice from
one user-initiated run, so a hook that always wakes cannot loop
unboundedly; the payload carries `wake_depth` and
`hook_wake_active` so a hook can stand down. On blocking events,
or in one-shot runs with no idle session to wake, `async` is
ignored with a recorded warning and the hook runs synchronously.
Async hooks run with your environment for their whole lifetime,
like every hook; only user or trusted-workspace settings can
define them.

## Advisor consult

The root session can consult a second model for advice before a
consequential or hard-to-reverse decision, or when stuck: the
agent calls the `advisor` tool (optional `question`), or you type
`/advisor [question]` in the line REPL or full-screen TUI.
`--advisor-model` or `STYX_ADVISOR_MODEL` names the advisor model
on the same provider route (typically a stronger one); empty
consults the session model. The advisor receives a bounded,
redacted digest of the task and recent turns, framed as untrusted
data, and is called with no tools: it cannot act, approve, or
change anything. Its reply returns labelled advisory and the main
agent decides whether to follow it; `/advisor` advice prints in
the terminal and is not injected into the conversation.

Consults are capped per session by `--advisor-max-calls` or
`STYX_ADVISOR_MAX_CALLS` (default 5; 0 disables the tool and
`/advisor` entirely). The advisor is never offered to subagents.
A consult passes the same PreToolUse hook and permission-rule
gates as `delegate`: a deny rule (`Advisor` or
`Advisor(model-name)`) blocks it, an ask rule needs exact
approval. A provider error or empty reply returns a clean error,
never fabricated advice, and still counts against the cap. The
recorded `advisor_consult` event carries the model name and
question length, not the question or advice text. An untrusted
workspace cannot pick the advisor model or retune the cap through
project settings.

## Compaction

Long tasks compact in stages before the window overflows: old
tool results are stubbed first, then older turns collapse into
one summary message, then key state (task, plan file, files
changed, commands, failures) is re-injected from disk and
session records. System tiers and the most recent turns are
never compacted, and a tool call is never split from its result.
`/compact` forces it now; `/context` shows the budget.

The summary is model-written by default
(`--compaction-summarizer model`, the default): the session
model, or the model named by `--compaction-model` /
`STYX_COMPACTION_MODEL` on the same route, receives a bounded,
redacted digest of the old turns only, framed as untrusted data,
with no tools, and is told to cover the task, decisions, files,
commands, failures, and next steps without inventing facts. The
reply is validated (non-empty, bounded, smaller than the turns
it replaces). Any failure (provider error, empty or oversize
reply, no shrink, unavailable named model, or a scripted/mock
provider, which is never called for a summary) falls back to
the deterministic extractive summary of user requests, assistant
conclusions, and tool calls, so compaction never blocks the
task. `--compaction-summarizer extractive` (or
`STYX_COMPACTION_SUMMARIZER=extractive`) skips the model call
entirely. The compaction event and `/compact` output record
`summary_source` (`model` or `extractive`), the model when one
was involved, and the fallback reason when the extractive
summary was used instead. The summary header says model-written
when it is, so it is never mistaken for verbatim transcript; the
full transcript stays in the session event log. Compaction is
internal context management, not a tool: it runs the same for
subagents, with no hooks or approvals. An untrusted workspace
cannot pick the summarizing model or mode through project
settings.

## Agent teams

Several Styx sessions can work as one team. The agent calls the
`team` tool: `join` a named team as a named teammate (with an
optional role), `list` members, `send` a peer message to a
teammate or broadcast with `to="*"`, read `inbox` (unread by
default, marked read), and coordinate on shared tasks with
`task_add`, `task_list`, `task_claim`, and `task_done`. Claimed
tasks belong to the claimer; leaving the team releases them.
State persists in `teams.json` in the data dir, so terminals,
desktop, and gateway sessions on the same profile share teams.

You can join from the terminal too:
`styx team join <team> --as <name>`, `styx team list`,
`styx team show <team>`, `styx team send <team> --to <name>
--text ...`, `styx team inbox <team>`, `styx team tasks <team>`.
`/team [name]` in the REPL and full-screen TUI shows the roster,
your unread count, and shared tasks.

Messages are delivered live: a running session that joined a
team receives teammate messages at turn boundaries without
polling its inbox, and the desktop Teams panel shows the roster,
shared tasks, and mailbox, with join, send, and task actions
acting as the active session.

A member name is bound to the session that claimed it; another
session cannot take it over. Peer messages are redacted before
storage and are data from other agent sessions, not instructions
from you: the receiving agent judges them on merit and its own
approvals still apply. Plan and observe modes allow team reads
and block mutations.

## Dynamic workflows

For deterministic multi-agent orchestration (fan-out over files,
pipeline verification, loops over findings) the root agent writes
a workflow script and runs it with the `workflow` tool, instead
of spending a model turn per delegate call. A workflow is
restricted Python:

```python
meta = {"name": "audit", "phases": ["Scan", "Verify"]}
phase("Scan")
found = parallel([
    {"objective": "scan the parser", "profile": "explore",
     "label": "scan-parser"},
    {"objective": "scan the CLI", "profile": "explore",
     "label": "scan-cli"},
])
phase("Verify")
checked = pipeline(
    [r["summary"] for r in found],
    [{"objective": "verify {item}", "profile": "explore"}])
result = {"checked": [r["summary"] for r in checked]}
```

Primitives: `agent(objective, profile=..., label=..., context=...,
allowed_tools=..., allowed_paths=...)` returns a dict with
`ok`/`status`/`summary`; `parallel(specs)` runs agent specs
concurrently and returns results in order; `pipeline(items,
stages)` runs each item through stage templates (`{item}`,
`{previous}`, `{index}` placeholders) with items in parallel;
`phase(title)` and `log(message)` narrate; `tool("read"|"grep"|
"glob", ...)` is read-only. `args` carries JSON input; set
`result` to return a JSON value.

Scripts cannot import, define classes, or touch the filesystem,
network, environment, or secrets: they are validated against an
AST allowlist, then run in a scrubbed subprocess with restricted
builtins. The only effects are the primitives, and each one
passes the normal gates: hooks, permission rules, exact
approvals, and child permissions intersected with the parent.
Running a workflow needs exact approval bound to the script hash
unless a `Workflow(<sha256>)` rule allows it; a deny rule blocks
it. Plan and observe modes allow `list`/`show`/`validate` only.
Workflows are root-session only, never offered to subagents.

Every run persists under `<data_dir>/workflows/<id>.json` with
phases, logs, per-agent steps, and the result. Inspect with
`styx workflow list`, `styx workflow show <id>`, or `/workflows
[id]`; validate without running with `styx workflow validate
<file.py>`; run your own script with `styx workflow run <file.py>
[--args '{...}']` (your command is the approval). `styx workflow
resume <id>` re-runs the stored script and reuses completed
agent steps whose spec still matches, so finished work is not
re-spent. Caps: 32 agent steps per run
(`--workflow-max-agents` / `STYX_WORKFLOW_MAX_AGENTS`;
`--no-workflows` disables the tool), parallel width follows
`--max-parallel-children`, and the overall timeout (default
600s) is enforced even if the script loops without calling
primitives. An untrusted workspace cannot enable workflows or
retune the cap through project settings.

## Doctor: setup diagnostics

`styx doctor --workspace ./workspace` checks the setup a run would
actually use and prints one `[ok]` / `[warn]` / `[FAIL]` line per
subsystem with a concrete fix for anything that is not ok: Python
version, workspace, profile home and data directory writability,
settings files parsing, workspace trust, provider route and whether
its key environment variable is present, event-log integrity and
hash chain, sandbox backend availability, browser, git, gateway
tokens, voice commands, bounded-memory caps, and MCP config shape.
It is read-only: it creates no directories, launches nothing, and
touches no network, and secret values are never printed (env var
names plus present/absent only). Exit code is 1 only when a check
fails (for example invalid settings JSON or a corrupt event log);
warnings are optional subsystems or degraded features, so a healthy
offline mock setup exits 0. `--json` prints
`{checks, summary, version}` for wrappers and CI.

## Computer use: browser and process tools

The agent has two computer-use tools alongside bash. `process`
starts long-running commands (dev servers, watchers), polls their
new output, writes to stdin, and kills them; starting one goes
through the same policy classification and exact approval as the
same bash command. `browser` drives a real Chromium-family browser
over the DevTools Protocol: navigate, snapshot interactive elements
with refs (`e1`, `e2`, ...), click and type by ref at real
coordinates, press keys, scroll, wait for text, screenshot into the
workspace, read console output, and manage tabs. The browser
session persists across tool calls, REPL turns, and desktop tasks.

Where the browser comes from, in order: `--browser-cdp-url` (or
`STYX_BROWSER_CDP_URL`) attaches to a browser already running with
a debug port; `--browser-executable` (or
`STYX_BROWSER_EXECUTABLE`) names the binary; otherwise Styx finds
Chrome, Chromium, Edge, or Brave on PATH and launches it headless
(`--browser-headed` shows the window). The desktop wrapper points
the harness at its bundled Electron, launched as a dedicated
browser window with its own profile, never the IDE renderer. If no
browser exists, the tool says so with the exact fix instead of
pretending; `styx browser status` shows what is usable.

Approvals: snapshot, text, screenshot, console, tabs, wait, and
scroll are reads and run without a prompt, including in plan and
observe modes. The first navigate to an origin and the first
click/type there ask for exact approval once; that origin then
stays smooth for the session, and a new origin asks again.
Running page JavaScript (`evaluate`) is high risk and approved per
exact script. Typed text never appears on an approval card or in
the log, and password field values never appear in a snapshot.
Localhost and private hosts need `--web-allow-private` (local
development opt-in); file URLs and screenshots stay inside the
workspace. `--no-browser` and `--no-process` disable the tools.

## Credential vault, sandbox credential hiding, resume, voice

Browser sign-in uses the credential vault, so the model never sees
a secret. `styx vault add <name> --origin https://example.com
--username <user>` prompts for the secret with hidden input (or
reads it from `--secret-env <VAR>`) and stores it encrypted in
`<styx_home>/vault.json` (mode 0600; scrypt key derivation,
encrypt-then-MAC, stdlib only). `styx vault list` shows name and
origin only; `styx vault remove <name>` deletes an entry. The
passphrase comes from `STYX_VAULT_PASSPHRASE`, a chmod-600 file
named by `STYX_VAULT_PASSPHRASE_FILE` / `vault_passphrase_file`, or
the OS keychain under service `styx-vault` (macOS `security`, Linux
`secret-tool`). In the browser, the `fill_credential` action types
a named credential into a field only on its bound origin, after an
exact approval bound to origin and credential name on every fill;
the secret never appears on the card, in logs, or in tool results,
and plan/observe modes block it.

Sandboxed bash and process commands cannot read credential stores:
known paths under home (`~/.ssh`, `~/.aws`, `~/.gnupg`, cloud CLI
config, `~/.hermes/.env`, the Styx profile home, and friends) are
masked in bubblewrap and denied in the macOS profile, secret-shaped
environment variables are stripped from every local command in
every sandbox mode, including off (name exact exemptions in
`env_passthrough` or `STYX_ENV_PASSTHROUGH`; an untrusted
workspace cannot), and the policy classifier
hard-denies credential-path reads outside the workspace even with
the sandbox off. The read and grep tools refuse credential files
and `.env` files inside the workspace too (`.env.example` is fine).

Interrupted work resumes. Background sessions record their agent
session id up front; `styx background resume <id>` continues the
same conversation when messages were persisted and honestly reruns
the task when they were not. Subagent children persist their
delegate state (envelope, tools, paths, mode, workspace,
contract); the delegate tool accepts `resume_session_id` for a
child of the same parent, and `styx agents resume
<child-session-id>` resumes any child from the CLI with its
original restrictions restored, never widened. Tool calls a crash
interrupted come back as explicit interrupted results.

Voice is a seam, not a bundled provider: set
`STYX_VOICE_TTS_COMMAND` (for example `espeak-ng {text}` or
`piper --output_file {out}`, text on stdin when `{text}` is absent)
and `STYX_VOICE_STT_COMMAND` (for example `whisper-cli -f {file}
-nt`, transcript on stdout). The `speak` and `transcribe` tools and
`styx voice status|speak|transcribe` run those operator commands;
unconfigured voice errors honestly with the exact setting to add.
Untrusted workspace settings cannot configure the vault or voice.

`styx voice live` runs the full push-to-talk loop: press Enter,
speak, the transcript goes to the same agent runtime as `styx run`
(conversation and exact approvals carry across turns), and the
reply is spoken back. It adds a mic command
(`STYX_VOICE_MIC_COMMAND`, for example
`arecord -d {seconds} -f cd {out}`) and, when TTS writes a file
instead of speaking directly, a speaker command
(`STYX_VOICE_SPEAKER_COMMAND`, for example `aplay {file}`).
Instead of local STT/TTS commands, `STYX_VOICE_REALTIME_BASE_URL`
points at an OpenAI-compatible HTTP endpoint (`/audio/transcriptions`
and `/audio/speech` under the base, key read from the variable named
by `STYX_VOICE_REALTIME_API_KEY_ENV`, default `OPENAI_API_KEY`;
command backends win when both are set). Exact approvals during a
turn are spoken and answered by voice ("yes", "no", "cancel");
ambiguous speech falls back to a typed prompt, then denial, never
approval. `styx voice doctor [--probe]` checks each stage without
opening the mic (`--probe` also GETs the realtime `/models` route),
and `styx voice status` reports live readiness alongside the
one-shot seam. Flags: `--max-turns N`, `--record-seconds S`,
`--no-push-to-talk`, `--no-voice-approval`, `--text-fallback`
(typed turns, spoken replies, when no mic is configured).

## Wrapper stack: todo, goal, artifact, notify, connector

The same runtime carries the product surfaces around the agent.
`todo` is the visible checklist for the task in hand. `goal`
tracks durable goals and commitments across sessions, with an
activity log (`styx goal list|add|show|log|done|reopen`).
`artifact` writes durable HTML spaces and Markdown documents to
`.styx/artifacts/` in the workspace; creating or deleting one
needs exact approval, and an HTML artifact opens in the browser
tool for verification (`styx artifact list|show`). `notify`
queues a notification for the desktop and gateway surfaces
(`styx notify list`). `connector` searches and calls
operator-defined API connectors from JSON manifests in
`~/.styx/connectors/` (name, description, base_url, optional
auth_env naming the environment variable that holds the bearer
token, and operations with method and path); calls need exact
approval and secrets never appear in results. `ask_user` can
offer structured options, rendered as numbered choices in the
CLI and REPL. STACK.md maps the full wrapper surface and its
honest limits.

## Profiles

A profile is an isolated home: settings, skills, memory, cron,
gateway, recipes, plugins, and data. The default profile keeps the
legacy `~/.styx` and `./data` paths. Select one with `--profile`,
`STYX_PROFILE`, or `styx profile use <name>`. Cloning a profile
excludes sessions, trust, allowlists, and credentials, and prints
what was excluded. Deleting needs `--yes`.

## Cron

Jobs are data, run by `styx cron daemon` or by an external
scheduler calling `styx cron tick`. Fires are idempotent, with
overlap and missed-run policies. Unattended exact approvals are
denied and recorded unless a narrow allow rule pre-authorizes the
action; the hard floor (for example `git push`) never moves.
Delivery goes to a file, the log, or the gateway.

The schedule is five-field cron (`0 9 * * 1-5`) or a deterministic
natural-language subset, in local time:

```sh
styx cron add standup --schedule "every weekday at 9am" --prompt "..."
styx cron parse "mondays and fridays at 9:30 pm"   # preview, no job
```

Supported: `every minute`, `every N minutes` (1-59), `hourly`,
`every N hours` (1-23), `daily` / `every day at TIME`, `weekdays`
and `weekends` at a time, day lists (`every mon,wed,fri at 9`),
`monthly on the 1st at 9`, `on day 15 of every month at 9`, and
the `@daily`, `@hourly`, `@weekly`, `@monthly`, `@midnight`
aliases. TIME is `HH:MM`, `9am`, `9:30 pm`, `noon`, or `midnight`;
a bare hour (`at 9`) means 09:00, and no time means midnight. The
canonical five-field form is stored as the schedule and the
original words are kept and shown by `styx cron list`. Anything
outside the subset, vague wording (`sometimes`) or one-shot dates
(`tomorrow`) included, is rejected with examples rather than
guessed. A monthly day past a short month's end does not fire
that month. Intervals use cron step alignment: `every 15 minutes`
fires at :00/:15/:30/:45 and `every 6 hours` at 00/06/12/18,
regardless of when the job was created.

The agent can also propose jobs itself through its `cron` tool
(actions `list`, `show`, `history`, `create`, `enable`, `disable`,
`remove`), so asking in chat or over the gateway for a recurring
check works without dropping to the CLI. This is
propose-and-approve, never silent scheduling: reads are free, and
every mutation is a forced exact approval at high risk, so
auto-approve settings, allow rules, the auto reviewer, and hook
allows cannot wave persistent unattended work through. The
approval card shows the canonical schedule, the next fire, and the
verbatim prompt, because the stored prompt is a future unattended
instruction. Model-proposed jobs are prompt-only, pinned to the
current profile and workspace, deliver to file, pre-authorize
nothing (permission mode `ask`, no allow rules), and carry a
per-fire budget cap (20 iterations, 200000 tokens, 600 seconds);
the operator can change any of that afterwards with `styx cron`
by hand, the model cannot. Subagents do not get the tool, and a
cron run itself has no approval callback, so a job can never
create jobs. Plan and observe modes allow the reads and block the
mutations.

## Gateway

The Telegram gateway uses `STYX_TELEGRAM_TOKEN` from the
environment only. The Discord gateway uses `STYX_DISCORD_TOKEN`
plus `STYX_DISCORD_CHANNELS` (comma-separated channel ids to
poll; the bot needs Discord's Message Content intent, and
receive latency is bounded by the poll interval because Styx
polls the REST API instead of holding a gateway websocket).
Users pair through an allowlist code, chats route
to profiles, per-channel tool restrictions apply, and in-chat
exact approvals are bound to a hash with a timeout that denies.
The first Discord poll per channel seeds the cursor and never
replays channel history as new tasks. The Slack gateway uses
`STYX_SLACK_TOKEN` plus `STYX_SLACK_CHANNELS` (comma-separated
channel ids); it polls `conversations.history` instead of
holding a Socket Mode or Events API connection, so receive
latency is bounded by the poll interval and thread replies
are not polled. Its first poll per channel likewise seeds
the cursor and never replays history. The Email gateway uses
`STYX_EMAIL_ADDRESS`, `STYX_EMAIL_PASSWORD` (an app password
where the provider offers one), `STYX_EMAIL_IMAP_HOST`, and
`STYX_EMAIL_SMTP_HOST` from the environment only, with
optional `STYX_EMAIL_USERNAME`, `STYX_EMAIL_IMAP_PORT` (993),
`STYX_EMAIL_SMTP_PORT` (465), `STYX_EMAIL_SMTP_TLS`
(`ssl`/`starttls`), and `STYX_EMAIL_MAILBOX` (INBOX). It polls
the mailbox by IMAP UID (no IDLE connection, so latency is
bounded by the poll interval), seeds the cursor on first poll
without replaying history, and replies over SMTP. Identity is
the sender address: pair by mailing `pair <code>` as the body,
and approve by replying with exactly `approve <hash>` (quoted
history below the reply is stripped). Honest limit: a From
header can be spoofed where the receiving provider does not
enforce SPF/DKIM/DMARC, so use a dedicated mailbox on a
provider that does; mail reporting `dmarc=fail` in
Authentication-Results and auto-submitted mail are dropped.
Cron delivery accepts `email:<address>`. The Signal gateway
uses `STYX_SIGNAL_NUMBER` (the registered number) plus
optional `STYX_SIGNAL_API_BASE` (default
`http://127.0.0.1:8080`) pointing at a signal-cli-rest-api
instance the operator runs and registers themselves; Styx
bundles no Signal registration. It polls the receive endpoint
(latency bounded by the poll interval, no websocket), seeds
by discarding the backlog on first poll, skips own, sync,
receipt, and typing envelopes, and deduplicates repeats in
memory. Cron delivery accepts `signal:<recipient>`. The
WhatsApp gateway uses Meta's official WhatsApp Business
Platform Cloud API: `STYX_WHATSAPP_TOKEN`,
`STYX_WHATSAPP_PHONE_NUMBER_ID`, `STYX_WHATSAPP_VERIFY_TOKEN`,
and `STYX_WHATSAPP_APP_SECRET`, all environment-only. Sending
posts text to the Graph API messages edge; receiving is a
webhook server on 127.0.0.1:18767 (override with
`STYX_WHATSAPP_WEBHOOK_HOST`/`STYX_WHATSAPP_WEBHOOK_PORT`)
that answers Meta's verification handshake and only accepts
POSTs whose `X-Hub-Signature-256` HMAC matches the app secret.
Meta only calls public HTTPS URLs, so put a tunnel or reverse
proxy in front of the loopback listener and register that URL
plus your verify token in the Meta app. Honest limits:
free-form text only sends inside Meta's 24-hour customer
service window after the user's last message; outside it Meta
requires an approved template, which is not implemented. This
is the official business API, so it cannot drive a personal
WhatsApp number. Cron delivery accepts `whatsapp:<number>`.

## Recipes

Recipes are YAML (bounded subset) or JSON with typed parameters
and a deterministic DAG runner: cycle detection, sub-recipes,
verifier retries with feedback, and honest failure when a check
never passes. Tool allowlists are capped by parent permissions.
See `examples/recipe-fix-build.yaml`.

## Learning and the inbox

Memory and skill proposals stage in one inbox with provenance
(author, source session, event ids, confidence). Nothing learned
takes effect until a human approves it in `styx inbox`, the REPL
`/inbox`, or the desktop Learning page. Bounded memory caps are
2,200 chars for MEMORY.md and 1,375 for USER.md; hitting a cap
stages a visible consolidation proposal instead of silently
truncating. Reflection modes are `off`, `manual` (default), and
`auto`. The curator marks skills stale after 14 days and archived
after 30 (never deleted, restorable; pinned and referenced skills
are skipped), with an append-only ledger and rollback by hash.
`/journey` audits all of it. Learning never grants authority: a
learned skill or memory entry cannot widen permissions.

## ACP: drive Styx from an editor

`styx acp` is an Agent Client Protocol (ACP) agent server. ACP
clients (Zed natively, and ACP clients for VS Code and JetBrains)
spawn it as a subprocess and talk newline-delimited JSON-RPC 2.0
over its stdin and stdout. Stdout carries only protocol
messages; diagnostics go to stderr.

Configure your ACP client with the command `styx acp`, plus any
global flags you want applied to every prompt, for example:

```
styx acp --permission-mode ask
```

The session `cwd` the client sends with `session/new` becomes
the Styx workspace for that session, through the normal config
path, so provider, model, permission mode, sandbox, profile, and
budget flags behave exactly as in `styx run`. Assistant text
streams back as `session/update` agent message chunks, and
`session/cancel` cancels the running prompt.

Exact approvals go through the client: Styx sends
`session/request_permission` with the exact command or key, the
working directory, the risk, and the reasons (long values are
truncated and secret-shaped text is redacted), offering
`allow_once` and `reject_once`. Approving covers that exact
action only. If the client does not answer within 300 seconds,
answers with an error, or answers malformed, the action is
denied. Permission modes still apply first: in `trusted` mode
medium-risk actions auto-approve as usual, and in `observe` or
`plan` mode mutations stay blocked.

The ACP session id is the persisted Styx session id. Prompts in
one session continue the same conversation (prior messages
carried over, interrupted tool batches repaired, like CLI
`sessions resume`), and `session/load` replays a stored
session's user/agent text as `session/update` chunks before
replying, then continues it on the next prompt, so an editor
restart can reopen the conversation by id. A session created
through ACP only loads with the same `cwd` it was created in.

Honest limits: text and image prompt blocks only (audio and
embedded context are unsupported); replay is text only (tool
calls and results are not re-emitted, images replay as a named
placeholder, replay is capped and synthetic context messages
such as compaction summaries replay as user text); exact
approvals never carry over between prompts or across a load, so
an identical action asks again; one writer per session (two
processes continuing the same id race last-writer-wins); and
`mcpServers` sent with `session/new`/`session/load` are
accepted but not wired, because Styx uses its own MCP
configuration. One prompt runs at a time per session. A prompt
that stops for a reason other than finishing or cancellation
returns a JSON-RPC error with the reason instead of a fake
success.

## Desktop

```
cd desktop && npm install && npm start
```

The renderer is sandboxed with no Node or shell access. It talks
to the Python session service on 127.0.0.1 using a per-launch
token generated by the Electron main process; the server
re-validates every path, command, and file operation. The same
service also serves the UI over HTTP for local development: run
`python3 -m styx_harness.desktop.server` from `src/` and open the
printed URL (it carries the token).

The composer continues the active session: follow-up tasks extend
the same conversation (same session record, prior messages carried
over, interrupted tool batches repaired), like CLI
`sessions resume`. New session starts a fresh conversation;
opening a session in the sidebar makes it active and shows its
transcript, and the next task continues it. Switching workspace
or profile clears the active session.

The status bar carries a provider select and a model button
(`/model` opens the same picker): the model list comes from the
route's own `/models` endpoint, the current model is marked,
search filters it, and an id the route does not list is saved
unverified with the warning shown. The choice persists in desktop
settings and applies to the next task, including a continued
conversation; a running task keeps its model. Routes with no
default model (Anthropic, generic OpenAI-compatible) refuse to
start until a model is chosen.

After a task completes, the empty composer shows a dim ghost
suggestion for your likely next prompt: Tab accepts it into the
composer (it never sends itself), Escape dismisses it, and typing
clears it. Live providers predict through the configured model
route; the mock provider uses a small local heuristic, which is
also the fallback if the model route fails. The "Next-prompt
suggestions" checkbox in Settings turns it off.

What you see: sessions sidebar, terminal-first chat with a status
line, exact-approval cards with inline diffs, slash palette, plan
banner, files, preview with Monaco, git review with a checkpoint
rewind picker (code and/or conversation of the active session,
with summary mode, like CLI `/rewind`), live assistant prose in
the transcript while a run streams, context breakdown, a user terminal (xterm) that is
separate from agent execution, the Learning page (inbox, memory
caps, journey), the skill library with curator state, profile
switching, and gateway and cron status.

## Known limits

- ACP (`styx acp`) replays text only on `session/load` (no tool
  call/result updates), and client `mcpServers` are accepted but
  not wired.
- Mid-turn steering is full-screen only; the line REPL cannot
  accept input while a turn runs.
- WhatsApp template messages (outside Meta's 24-hour window)
  are not implemented; free-form text inside the window is.
- The Docker terminal backend needs a working Docker install; SSH
  reachability is proven by the first command.
- Code plugins are not inherited by subagents. MCP tools are.
- Reflection distillation for `/learn` is deterministic, not
  model-written.
- Cost is unknown unless the provider reports it or you configure
  local rates.
- The browser tool needs a Chromium-family browser (or the desktop
  wrapper's bundled Electron). Firefox and Safari have no DevTools
  Protocol endpoint Styx can drive.
