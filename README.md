# Styx

Styx is a local-first AI coding harness with two surfaces on one
runtime: a CLI (`./styx run`) and an Electron desktop app. Both drive
the same bounded native tool-calling loop, the same policy engine
with exact approvals, and the same append-only event log. The
desktop window talks to the Python runtime on localhost; the CLI
runs it directly in your terminal.

Stage 0 is the current foundation: a native tool-calling loop on an
event-sourced core, described below. The packaged builds under
desktop/dist predate Stage 0 and are stale. Do not use them as
evidence of current source behavior; they need a rebuild before any
release claim.

## What Styx does

- Open and manage a project workspace, with a real file tree
- Start a natural-language agent task, with structured events
- Show proposed commands and ask for exact approval before execution
- Edit and save real files, with a Changes view and a real diff
- Run a separate user terminal, clearly labelled as user-controlled
- Review sessions, memory, audit logs, and settings in the app
- Configure the Styx Router route (the default), native Anthropic,
  another OpenAI-compatible endpoint, or the offline mock, and test
  a provider endpoint, without storing a key in a config file
- Run in demo mode with no key and no network


## Stage 0: native tool loop and event log

The runtime asks the provider for one assistant turn at a time using
native tool calling. The model may return text, tool calls, or both.
Assistant text with no tool calls is the final answer. Tool results
go back as tool messages, in the order the model asked for them.
There is no one-JSON-action protocol anymore; legacy mock scripts are
converted to native turns by the mock provider.

Tools, all workspace scoped:

- `read`: read a file with line numbers; records a snapshot so edits
  can verify the file has not changed since it was read.
- `edit`: replace exact text in a file that was read first. Fails on
  zero or multiple matches unless replace_all is set.
- `write`: write exact text, creating parent folders. Overwriting an
  existing file requires a prior read.
- `glob`: find files by pattern, including `**` recursion.
- `grep`: search file contents by regular expression.
- `bash`: run one shell command, only after policy classification
  and any required exact approval.

Independent `read`, `glob`, and `grep` calls in one batch may run in
parallel. `edit`, `write`, `bash`, and unknown tools run one at a
time. An unknown tool, bad arguments, a blocked action, or a failed
command is returned to the model as an error observation and counted
as a failure. It never crashes the loop and is never reported as
success.

Approvals are exact. A bash approval covers the exact command string
in the exact working directory at the classified risk level. An edit
or write approval covers a key built from the path and hashes of the
exact old and new content, so approving one change does not approve
a different change to the same file. Read-only tools need no
approval. `git push` is hard-blocked by policy, even with approval.
With no approval callback, a gated action is blocked, not executed.

Every run appends to an append-only SQLite event log at
`<data-dir>/events.sqlite3`: session start, assistant messages, tool
calls, approval requests and resolutions, tool results, usage,
provider errors, and how the session ended. Each event hashes the
previous one for its session, and secrets are redacted before
storage. Replay is a pure projection of that log:

```
./styx sessions replay <session-id> --data-dir ./data
```

Replay reconstructs the canonical messages, final text, usage, cost,
status, event count, and last hash, and the hash chain can be
verified against the stored rows.

Budgets bound every run: iterations, consecutive failures, approvals,
session seconds, tool calls, total tokens, and cost. A budget of 0
for tool calls, tokens, or cost means unlimited. Usage is
accumulated every turn and reported at the end with the session id
and event log path. Cost is reported in USD only when the provider
reports a cost or when you configure local input and output rates
per million tokens. Otherwise cost is reported as unknown; Styx does
not invent a price. A stuck detector stops the run when the same
tool call with the same arguments produces the same result
`stuck_repeat_limit` times in a row.

Run a real model through the default Styx Router route:

```
export STYX_API_KEY=...        # only if your router needs a key
./styx run --interactive \
  --workspace ./workspace \
  --task "Read the README, fix the typo in the title, and verify"
```

`--interactive` shows each exact command or edit key with its risk
reasons before anything gated runs, and streams assistant text as it
arrives. The default base URL is http://127.0.0.1:20127/v1 and the
default router model is `darren1`; override it with `--model` or
`STYX_MODEL`. For native Anthropic use `--provider anthropic` with
`ANTHROPIC_API_KEY` set and an explicit `--model`. For any other
OpenAI-compatible endpoint use
`--provider openai_compatible --base-url <url> --model <model>`.

The demo stays offline and deterministic:

```
./styx demo --workspace ./workspace --data-dir ./data
```

See .env.example and config/example.yaml for every setting, and
THIRD_PARTY_NOTICES.md for what was studied versus what is original
Styx code.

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

The runtime itself is the Stage 0 harness: native tool-calling loop,
tool registry with read/edit/write/glob/grep/bash, terminal tool,
workspace manager, risk classifier, policy engine, approval manager,
session store, append-only event store, memory store, audit logger,
and mock, Styx Router / OpenAI-compatible, and Anthropic providers.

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

The default provider route is the local Styx Router at
http://127.0.0.1:20127/v1, using native tool calling. The default
model is empty; set `--model`, `STYX_MODEL`, or the desktop model
setting to a model your router serves. A key is never written to
settings.json, a config file, or a session file. Set `STYX_API_KEY`
in the environment that launches Styx if your router needs one.

Native Anthropic is available with provider `anthropic`, base URL
https://api.anthropic.com, and `ANTHROPIC_API_KEY` in the
environment. Any other OpenAI-compatible endpoint works with
provider `openai_compatible` and its base URL. The `mock` provider
needs no key and no network and powers the demo and the tests.

In the desktop app, Settings include provider, model, base URL, and
permission mode, and /api/providers/test lists the models a base URL
serves, without sending a key in that request.

## Stage 1: control plane

- Permission rules in settings, deny over ask over allow, with
  specifiers: `Bash(git status:*)`, `Edit(src/**)`, `Read(*.md)`.
  Compound shell commands are decomposed segment by segment, so an
  allow rule for one segment never authorizes a chained command.
  Rules never override the hard floor: prohibited commands such as
  `git push` and outside-workspace paths stay blocked.
- Settings scopes: user `~/.styx/settings.json`, project
  `<workspace>/.styx/settings.json`, local
  `<workspace>/.styx/settings.local.json`. `styx config explain`
  shows provenance. An untrusted workspace cannot load project
  hooks, grant itself allow rules, or load skills or MCP config;
  deny and ask rules still apply. Trust a workspace once with
  `styx trust --workspace <path>`.
- Deterministic hooks: PreToolUse, PostToolUse, UserPromptSubmit,
  SessionStart, SessionEnd, Stop. A PreToolUse hook can deny a tool
  call, and the model sees the hook reason as the tool error.
- Plan mode (`--permission-mode plan`) is a permission state, not a
  prompt trick: edits and mutating commands are blocked by the
  permission system, and the final plan is written to
  `<data-dir>/plans/<session>.md` for review.
- Checkpoints: shadow-git snapshots at session start, before
  mutating tool batches, and at session end. `styx checkpoints list`
  and `styx checkpoints restore <id>` rewind files only; restore
  deletes files present in the latest snapshot but absent in the
  target. Nested git repos are recorded as gitlinks only.
- Sandbox dial, separate from approvals: `--sandbox off`,
  `workspace-write`, or `read-only`, via bubblewrap on Linux and
  sandbox-exec on macOS. When no backend exists the label says so
  plainly and commands run unsandboxed unless `--sandbox-required`
  makes it fail closed.
- Interactive REPL with slash commands: `styx repl`, then `/help`,
  `/plan`, `/permissions`, `/config`, `/checkpoints`, `/rewind`,
  `/model`, `/exit`. Sessions continue with
  `styx sessions resume <id> --task "..."`.

## Stage 2: context engine

- Three-tier prompt: static system (tier 1, byte-identical every
  turn so providers can cache the prefix), frozen session context
  (tier 2: instructions, memory snapshot, skills index, MCP index,
  repo-map), and the per-turn conversation (tier 3).
- Instruction hierarchy: user `~/.styx/STYX.md`, project `STYX.md`
  or `AGENTS.md`, local `STYX.local.md`, lowest precedence first,
  capped per file and per chain. Project and local files load only
  for trusted workspaces. Subdirectory instruction files load just
  in time when a tool touches that directory, once per session.
- Bounded auto-memory: `~/.styx/memory/MEMORY.md` (2,200 chars) and
  `USER.md` (1,375 chars), frozen snapshot at session start. The
  model can only propose entries through the `memory_propose` tool;
  they stage in an inbox with provenance and take effect only when
  a human runs `styx memory approve <id>`. Approval fails visibly
  at the cap, forcing consolidation. Learning never grants
  authority.
- Repo-map: definitions and references across the workspace, files
  ranked by PageRank over the reference graph, rendered within a
  token budget (`--repomap-tokens`, default 1024; `styx repomap`
  prints it). Python definitions come from the ast module; other
  languages use conservative regexes. No tree-sitter dependency:
  the core stays stdlib-only.
- Skills: `SKILL.md` directories under `~/.styx/skills`, settings
  `skills` paths, and `<workspace>/.styx/skills` for trusted
  workspaces. Only name and description enter the prompt; the body
  loads when the model invokes the `skill` tool. `styx skills list`
  and `styx skills show <name>` inspect them.
- MCP client basics: stdio JSON-RPC servers from settings
  `mcpServers` (dropped for untrusted workspaces). Tool schemas are
  deferred: the prompt lists names only, `tool_search` loads a
  schema, and `mcp_call` runs only after that plus exact human
  approval. A rule allow is the only pre-authorization.
- Staged compaction: old tool results prune to stubs first, then
  older turns collapse into a deterministic extractive summary,
  with key state re-injected from disk (task, plan file, files
  changed, commands, failures, loaded skills). Thresholds are
  fractions of `--context-window-tokens` (default 200000).
  `/compact` forces it in the REPL.
- Context inspector: `styx context` and REPL `/context` show
  estimated tokens by category against the window. Estimates are
  labelled; provider usage is the truth.
- REPL slash commands added: `/context`, `/skills`, `/memory`,
  `/compact`.
- Web tools: `web_fetch` reads one http(s) URL as readable text
  (title, headings, body; scripts, navigation, and chrome stripped,
  links on request), and `web_search` returns result titles, URLs,
  and snippets. Both are external read tools: permission rules
  match `WebFetch(domain)`, `WebFetch(*.example.com)`,
  `WebFetch(https://example.com/docs/*)`, and
  `WebSearch(query pattern)` with deny over ask over allow. An
  allow rule pre-authorizes; anything else needs exact human
  approval showing the URL or query, in every mode including plan
  (read-only) and trusted. Auto-approve settings never wave a web
  call through. When the sandbox dial blocks network (sandbox on,
  network off), both tools fail before any approval prompt with a
  plain explanation.
- Web safety: URLs with embedded credentials are refused, only
  http and https are fetched, downloads and output are capped,
  binary content types are refused, output is secret-redacted, and
  every request identifies as StyxHarness. An SSRF guard resolves
  the host and blocks private, loopback, link-local, and cloud
  metadata addresses on the first request and every redirect hop.
  `--web-allow-private` (or `STYX_WEB_ALLOW_PRIVATE`) is the
  explicit opt-in for fetching localhost in local development; an
  untrusted workspace cannot set it or the search endpoints.
  robots.txt is not consulted: a fetch is one human-approved URL,
  not a crawl.
- Search providers: set `STYX_SEARCH_API_URL` (optionally with
  `{query}` and `{count}` placeholders) and `STYX_SEARCH_API_KEY`
  for a JSON search API; the key travels only in an Authorization
  header and only ever comes from the environment. Without an API,
  search falls back to a keyless public HTML endpoint
  (`STYX_SEARCH_URL_TEMPLATE` overrides it). If that endpoint
  blocks, challenges, or returns no parseable results, the tool
  returns a structured error. Results are never invented.

## Stage 3: delegation

- Subagent tool: `delegate` takes a structured envelope (objective,
  context, profile, allowed tools, allowed paths, budget of
  iterations/tokens/time/cost, isolation, optional output schema,
  verification requirement). The child runs with fresh context; only
  its final summary (capped) plus metadata (status, tokens, cost,
  duration, tools used, child session id) return to the parent. The
  child transcript never enters parent context, and child usage
  counts against the parent budget and report.
- Agent profiles are Markdown files with frontmatter (name,
  description, model, tools allowlist, permission mode, skills,
  isolation) in `~/.styx/agents/*.md`, plus
  `<workspace>/.styx/agents/*.md` only when the workspace is trusted.
  Built-ins: `explore` (read-only), `plan` (read-only plus a plan
  file), `general` (parent tools, intersected). Hidden system
  agents (`compaction`, `title`, `reflection`) carry deny-all or
  narrow tool policies and are never offered to the model.
  `styx agents list|show <name>` and REPL `/agents` inspect them;
  the parent prompt lists delegatable name plus description only.
- Permission inheritance is intersection, never union: child mode is
  the stricter of parent and profile, child tools are parent tools
  intersect profile allowlist intersect envelope allowlist, and
  `allowed_paths` additionally removes bash and code (a shell can
  read any path). Exact approvals inside a child route to the parent
  approval callback with the child identity shown; approvals are
  fresh, not inherited hashes. The hard floor (for example `git
  push` blocked, secret redaction) applies unchanged. Depth cap
  (default 2, `--max-delegation-depth`) and parallel cap (default
  4 per parent, `--max-parallel-children`) are enforced by the
  harness; several `delegate` calls in one turn run concurrently
  and results come back in call order. One child failing does not
  kill its siblings. Cancellation propagates to active children;
  a provider call already in flight cannot be interrupted, and a
  time-budget expiry cancels the child and reports honestly even
  if the provider ignores it. MCP tools are not inherited by
  children in Stage 3.
- Worktree isolation: `isolation: "worktree"` gives the child a
  real `git worktree` at HEAD when the workspace is a git root
  (uncommitted parent changes are not included, and the metadata
  says so), or a plain directory copy, labelled `copy`, otherwise.
  The parent gets a diff summary and the checkout path. Merge-back
  is explicit only: `styx worktree list|merge <id> [--force]|discard
  <id>`. A merge refuses when the parent changed the same file
  since the baseline, listing conflicts instead of overwriting.
  Checkouts with no changes are cleaned up automatically; changed
  ones are kept for merge.
- Background sessions: `styx background start --task "..."` spawns
  a detached subprocess running the same CLI, with durable state,
  an output log, and a heartbeat under `<data-dir>/background/`.
  It survives the starting CLI exiting. `styx background list`,
  `status <id>`, `output <id>`, and `cancel <id>` supervise it;
  status reports `stalled` when the process is alive but the
  heartbeat is stale, and completion is recorded in the state file
  and as an event-store event. REPL `/background` lists them.
  Approvals in a background session have no terminal: use allow
  rules or auto-approve flags, or the gated action is blocked and
  recorded, never waved through.
- Schema-typed headless runs: `styx run --output-format json`
  prints one envelope (status, result, summary, usage, cost,
  session id, tools used, failures) for scripting.
  `--output-schema schema.json` validates the final answer against
  a JSON Schema subset (type, properties, required, enum, const,
  items, additionalProperties, bounds, pattern) with bounded repair
  retries (`--schema-repair-retries`, default 2). Exit codes: 0
  finished and schema-valid, 1 stopped, 2 usage error, 3 schema
  invalid after repairs. The same schema validation and repair
  apply to a delegate envelope `output_schema`.
- Tool-RPC code execution: the `code` tool runs one Python script
  in a subprocess; `tools.read/grep/glob/edit/write/bash` inside
  the script call back over stdin/stdout JSON lines and pass the
  same rule, hook, and exact-approval gates as direct calls.
  Intermediate data stays in the script; only printed stdout and an
  optional JSON-serializable `result` variable enter context. The
  script itself needs exact approval bound to its hash (unless a
  `Code` rule allows it), is blocked in plan and observe modes,
  runs under the sandbox dial when configured, and does not
  receive provider API keys in its environment. With the sandbox
  off, direct file access from the script is bounded by that
  approval, exactly like an approved bash command.
- Switches: `--no-delegation`, `--no-code-tool`, or the matching
  `STYX_DELEGATION_ENABLED` / `STYX_CODE_TOOL_ENABLED` environment
  variables. An untrusted workspace cannot raise the delegation
  caps or switch these on through settings.

## Stage 4: learning plane

Learning never grants authority. Every learned write stages in one
unified inbox with provenance (author, source session, evidence
event ids, date, confidence) and takes effect only when a human
approves it. Reflection and the curator can propose; neither can
write a skill or memory file directly. A learned skill or memory
entry containing permission-widening text is inert: permission
rules, exact approvals, and the hard floor (for example `git push`
blocked) are computed from settings and policy code only. Skill
frontmatter may declare tools, but the effective set is capped by
parent permissions and the cap is shown when the skill loads. A
test proves all of this after approving a hostile skill and memory
entry.

- Session search: `styx search <query>` runs keyword search over
  sessions, messages, and tool calls in the event log with SQLite
  FTS5 and no LLM calls. Modes are discovery (ranked matches with
  session, timestamp, redacted snippet), scroll (events around a
  match, `--mode scroll --session <id> --around <seq>`), read (one
  whole session), and browse (recent sessions). The FTS5 index is
  derived and rebuildable from the append-only events. If the
  local SQLite build has no FTS5, search falls back to LIKE
  substring matching and labels itself as the fallback in every
  result. The model gets the same search as the read-only,
  plan-safe `session_search` tool.
- Skill manager: `skill_propose` (model tool) and
  `styx skills propose|inbox|approve|reject|list|show` create,
  patch, edit, archive skills, or add support files, always
  through the inbox. The quality template is enforced at proposal
  time: Trigger, Procedure, Pitfalls, Verification, and Rollback
  sections, all non-empty. Lessons-not-logs heuristics reject raw
  transcripts, timestamped logs, secrets, transient errors,
  missing-credential state, one-off narratives, and personal data
  beyond need. Duplicate detection compares name, description, and
  trigger against existing skills and tells the proposer to patch
  instead. Approved skills land in `~/.styx/skills/<name>/SKILL.md`
  and load next session through progressive disclosure. Rejecting
  leaves no skill file. A proposal whose target changed since it
  was staged fails visibly instead of applying stale content.
- Background reflection: `--reflection-mode off|manual|auto`
  (default manual; `STYX_REFLECTION_MODE`, or `reflection_mode` in
  settings, which an untrusted workspace cannot set). Manual runs
  through `styx reflect --session <id>` or REPL `/reflect`; auto
  runs after a finished root session with at least
  `reflection_min_tool_calls` tool calls. The hidden reflection
  profile gets exactly two tools, `memory_propose` and
  `skill_propose`, a strict proposal schema (rationale, evidence
  event ids, confidence), the what-not-to-save list, and the
  preference order patch loaded skill, then umbrella skill, then
  support file, then new skill. Proposals that break the rules
  are rejected, recorded, and fed back for correction. Usage and
  cost are recorded per run (cost stays unknown when the provider
  does not report it). `reflection_model` can point reflection at
  a cheaper model through the provider factory.
- Unified inbox: `styx inbox list|show|approve|reject` and REPL
  `/inbox` cover memory, skill, and consolidation proposals in
  one queue, with diffs and provenance on show. Stage 2 memory
  proposals from `memory_inbox.jsonl` merge into the same view,
  and `styx memory approve` still works. When approving a memory
  entry would exceed the MEMORY.md (2,200) or USER.md (1,375)
  cap, approval fails visibly and a consolidation proposal is
  staged next to it; approving the consolidation (deduplicated
  text, full diff, prior content kept in the ledger) makes room.
  `styx memory consolidate` stages one on demand.
- Curator and ledger: usage telemetry per skill (loaded, invoked,
  success, failure, last used) is recorded as sessions run.
  `styx curator run` marks skills unused for 14 days stale and
  archives skills unused for 30 days by moving them to
  `~/.styx/skills/.archive/` (never deleted;
  `styx skills restore <name>` brings one back). Pinned skills
  (`styx skills pin <name>`) and referenced skills (the reference
  list cron will use in Stage 5) are skipped with the reason
  shown. Consolidation is opt-in: `styx curator run --consolidate`
  proposes merges for similar skills into the inbox and never
  auto-applies them. Every skill and memory mutation appends to
  `<data-dir>/.curator_ledger.jsonl` first, with actor, evidence,
  and SHA-256 before and after plus the prior content; if the
  ledger cannot be written, the mutation does not happen.
  `styx skills rollback <ledger-hash>` and
  `styx memory rollback <ledger-hash>` restore prior content, and
  the rollback is itself a ledger entry. The ledger contains
  prior skill and memory content, so treat the data directory as
  private.
- `/learn` and `/journey`: `styx learn <file|url|session-id>` and
  REPL `/learn` distil a source into a skill proposal in the
  inbox with provenance. URL sources go through the web_fetch
  gate (exact approval showing the URL, SSRF guard, redaction);
  `--yes` records the human approval in the invocation itself.
  Distillation is deterministic (headings and list items become
  procedure steps, confidence 0.5) and labelled as a draft for
  review, not a verified procedure. `styx journey` and REPL
  `/journey` print the audit timeline of proposals, approvals,
  rejections, curator actions, reflection runs, and rollbacks
  from the inbox, ledger, and reflection records.
- Trajectory export: `styx trajectory export <session|all> --out
  traj.jsonl` writes format `styx-trajectory/1`, one JSON object
  per line with sorted keys and no export timestamp, so the same
  event log exports byte-identical output. Each session block is
  a `trajectory_header`, one `event` line per stored event
  (secret-redacted payload, event hash), and a
  `trajectory_summary` with status, usage, cost (null when
  unknown), tool call count, ok/error outcomes, and final text.
- REPL additions: `/inbox`, `/learn`, `/journey`, `/search`,
  `/reflect`, and `/skills` extended (`/skills <name>` shows a
  body, `/skills inbox` lists skill proposals).

## Stage 5: persistence surfaces

Profiles, durable cron, the messaging gateway, recipes, full MCP
scopes, code plugins, and terminal backends. The rules from
earlier stages do not move: exact approvals, the hard floor,
learning never grants authority, and secrets come from the
environment only.

- Isolated profiles: `styx profile list|create|show|use|clone|
  delete` (delete needs `--yes`). `--profile` and `STYX_PROFILE`
  work on every command; selection order is flag, environment,
  the `profile use` pointer, then default. The default profile
  keeps the legacy paths exactly (`~/.styx` home, `./data` data
  directory), so nothing migrates. A named profile lives at
  `~/.styx/profiles/<name>` with its own settings, STYX.md,
  memory, skills, agents, recipes, plugins, cron, gateway state,
  and `data/` (sessions, event store, inbox, ledger). Memory,
  skills, and sessions in one profile are invisible in another,
  and a test proves it. Clone copies identity, skills, memory,
  agents, recipes, and sanitized settings; sessions, cron jobs,
  gateway allowlists, workspace trust, and credentials never
  clone, and excluded secret keys and token files are listed by
  path. Every cron job, gateway message, background session, and
  subagent carries its profile explicitly. `STYX_HOME` moves the
  whole tree (tests use it).
- Durable cron: jobs are JSON data in the profile cron directory
  with schedule (five fields, steps, ranges, lists, local time),
  prompt or recipe or skill, profile, tool policy, budget,
  delivery target, overlap policy (skip or queue), missed-run
  policy (skip or run_once), and an idempotency key per fire so
  a repeated tick never runs the same fire twice. `styx cron
  add|list|show|remove|enable|disable|run-now|tick|daemon|
  history`, with `--dry-run`. The daemon is a foreground loop
  with a lock file and heartbeat; `tick` is the one-shot form
  for system cron or a systemd timer. Unattended policy is the
  point: there is no approval callback, so anything needing
  exact approval is denied and recorded in history and delivery.
  Narrow allow rules on the job pre-authorize specific actions;
  deny rules and the hard floor (git push) still win, and
  trusted mode is not available unattended. Delivery goes to a
  file, a log, or the gateway when configured, with a file copy
  kept either way. Cron-referenced skills register in the
  curator reference list so aging skips them.
- Messaging gateway: a channel-neutral core maps platform users
  to principals with a profile, permission mode, and tool list;
  per-chat sessions bind to that profile. Telegram runs over the
  Bot API with stdlib urllib long polling; the token comes from
  `STYX_TELEGRAM_TOKEN` only, never a config file, and is
  redacted everywhere. `styx gateway telegram pair` creates a
  one-use pairing code; non-allowlisted users are refused.
  In-chat approvals are exact: the prompt shows the exact
  command and a hash bound to it, and only `approve <hash>` or
  `deny <hash>` from the allowlisted user in that chat resolves
  it. Timeout denies. WhatsApp is an honest seam, not a fake:
  the official API needs Meta business credentials and a public
  webhook endpoint, and unofficial bridges need a linked-device
  protocol stack, so Styx ships the adapter interface and
  webhook payload validation and says not implemented in
  `styx gateway whatsapp status`. No real message is sent by
  tests; the Telegram tests use a stub Bot API server.
- Recipes and DAG: YAML (bounded subset parser: maps, lists,
  scalars, block strings, clear errors outside the subset) or
  JSON recipes in the profile recipes directory, with typed
  params, instructions, a tool allowlist capped by parent
  permissions, steps with dependencies, sub-recipes, verifier
  shell checks with retry and feedback, and an optional JSON
  response schema. The runner is deterministic topological
  order with optional parallel independent steps; cycles are a
  validation error. A verifier that never passes fails the run
  honestly with the check output. Run records persist under
  `recipes/runs/`. See `examples/recipe-fix-build.yaml`.
- MCP full scopes: user, project, and local `mcpServers` with
  whole-entry precedence (local over project over user, never
  field-merged) and trust approval for project and local
  servers. Per-server allow and deny tool lists, timeout, output
  cap, and rate limit. Stdio environment filtering passes only
  declared names; provider keys are never inherited by default,
  and `env_from` and `headers_env` read secrets from the
  environment instead of settings files. Streamable HTTP
  transport over urllib parses JSON and SSE replies and carries
  the session id header. Deferred schemas and exact approval
  from Stage 2 are unchanged. `styx mcp list|health|tools`.
- Code plugins: manifests in the profile plugins directory with
  name, version, capabilities, and a SHA-256 checksum pin on the
  entrypoint. Hook-command plugins run like settings hooks; RPC
  plugins run in a subprocess speaking JSON lines and register
  hooks and tools. Plugin code never runs in-process, gets a
  minimal environment, and its tools still need exact approval
  through `plugin_tool`. A checksum mismatch refuses the plugin.
  Project plugins require a trusted workspace. `styx plugins
  list|show`.
- Terminal backends: `--terminal-backend local|docker|ssh` with
  `--docker-image` and `--ssh-target`. Policy gates run before
  any backend; the backend only decides where an approved
  command executes, and results carry the backend label. Docker
  runs with no network and the workspace mounted; SSH uses
  BatchMode key auth. A missing CLI, daemon, image, or target is
  an honest unavailable error, never a silent local fallback.
  Docker is not available on the development VM, so its command
  construction is unit-tested and its live run is unverified;
  the docs say so rather than claiming parity.
- REPL additions: `/profile`, `/cron`, `/recipes`, `/gateway`,
  `/plugins`, `/mcp`.

## Permission modes

- Observe: read, glob, and grep run; edit, write, and mutating bash
  commands are blocked outright. Plainly read-only bash commands may
  still run after policy classification. Web tools run only through
  their approval gate or an allow rule.
- Ask: read-only tools run automatically; edit, write, and medium or
  high risk bash commands need exact approval; outside the workspace
  is always denied.
- Trusted workspace: medium risk actions are auto-approved, including
  ordinary workspace file changes. High risk still asks, outside the
  workspace is always denied, and hard-blocked operations such as
  `git push` stay blocked in every mode.
- Plan: read, glob, and grep run; edit, write, and mutating bash are
  blocked; the run ends with a plan file instead of changes. Web
  fetch and search are read-only, so they stay available in plan
  mode through the same exact-approval gate.

There is no unrestricted mode and no disable-all-security mode.

## Testing

```
cd styx-harness-ide
python3 -m unittest discover -s tests -v
node --check desktop/main.js
node --check desktop/app.js
```

Backend tests cover the native loop, tools, providers, event store
and replay, policy, approvals, desktop server, and the CLI demo end
to end. Stage 0 runtime tests live in
tests/unit/test_stage0_runtime.py. GUI click-through test: STYX_GUI_TEST=1 launches the
real Electron window under Xvfb, clicks Welcome then Run demo, opens
hello.txt in Monaco, creates an xterm terminal, sends echo xterm-works,
and checks hello.txt, Monaco value, and terminal output. That test
passed for both the development launch and the packaged Linux launch,
with screenshots in evidence/gui-*.png. Frontend component tests in a
test framework were not added; the GUI test is the component and
end-to-end coverage for the main flows.

## Project structure

- desktop/: Electron main, HTML, CSS, JS, package.json
- src/styx_harness/: runtime, tools, models, events, policy, workspace, sessions, memory, audit
- src/styx_harness/desktop/: event protocol, app state, HTTP server
- tests/unit/: terminal, policy, redaction, runtime, Stage 0 loop, tools, providers, event store, desktop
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
2. Session resume in the GUI, not just session inspection.
3. Rebuild the desktop packages from current source; the dist builds
   predate Stage 0 and are stale.

## Migration note

Styx Harness IDE was built from the earlier Forge Harness backend,
renamed to Styx, with package styx_harness, CLI styx, and environment
prefix STYX_. The old Forge project was not overwritten. A separate
project named Styx, the skills router in ~/workspace/styx/, was not
touched, and this IDE lives in ~/workspace/styx-harness-ide/ to avoid
that clash. The name clash between the two Styx projects is a known
product naming issue to resolve before any public release.
