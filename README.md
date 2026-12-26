# Styx

Styx is a local-first AI coding harness. One runtime drives three
surfaces: a CLI for terminals and scripts, an interactive REPL, and
an Electron desktop IDE. Every surface shares the same session
service, policy engine, exact approvals, and append-only event log,
so behaviour cannot drift between them.

The core is standard-library-only Python (3.10 or newer). The npm
package is a thin Node wrapper that finds your Python and spawns
the bundled core. There are no Python dependencies to install.

![Styx architecture](docs/diagrams/styx-architecture.svg)

## Install

Requirements: Node 18 or newer and Python 3.10 or newer on PATH
(on Windows the `py` launcher is used when present; set
`STYX_PYTHON` to point at a specific interpreter).

Install from npm:

```
npm install -g styx-harness
styx --help
```


From source:

```
git clone <this repository>
cd styx-harness-ide
./styx demo --workspace ./workspace --data-dir ./data
```

The demo runs offline on a scripted mock provider. No key, no
network, no spend. `styx doctor --workspace .` diagnoses a setup
(settings, trust, provider key presence, event log, sandbox,
browser, gateway, voice) read-only, with a fix per problem and
`--json` for scripts; it exits 1 only when a check fails.

## Quickstart

```
# Interactive session with slash commands and a status line
styx repl --workspace .

# One task, with exact approval prompts before anything mutating
styx run --interactive --workspace . --task "Fix the failing test and verify"

# Headless, scriptable, JSON envelope
styx run --workspace . --task "Summarise this repo" --output-format json
```

Provider keys come from the environment only, never from a config
file: `STYX_API_KEY` for the default Styx Router route,
`ANTHROPIC_API_KEY` for `--provider anthropic`. Any
OpenAI-compatible endpoint works with
`--provider openai_compatible --base-url <url> --model <model>`.
First run is local-only: the desktop defaults to the offline mock.

## What it does

- Native tool calling: read, exact-replace edit, write, glob, grep,
  bash, web fetch and search, delegation, and a tool-RPC code tool.
  Read batches run in parallel; mutations run one at a time.
- Computer use: a `browser` tool drives a real Chromium browser
  (navigate, snapshot with element refs, click, type, screenshot,
  console, tabs) over the DevTools Protocol with no extra
  dependencies, and a `process` tool starts, polls, writes to, and
  kills long-running dev servers. Start a server, open it in the
  browser, click through it, and verify, in one session. The
  desktop wrapper lends its bundled Electron as the browser, so no
  separate Chrome install is needed there; the CLI uses a system
  Chrome/Chromium/Edge/Brave or attaches to a running browser with
  `--browser-cdp-url`. Check what is usable with
  `styx browser status`.
- Wrapper stack: `todo` checklists, durable `goal` tracking,
  `artifact` HTML/Markdown deliverables, a `notify` queue,
  operator-defined API `connector`s, and structured `ask_user`
  choices, on the same runtime as everything else.
- Credential vault with approval-gated browser fill, sandbox
  credential hiding, crash-resumable subagents, and a voice seam.
- Exact approvals. A bash approval covers the exact command in the
  exact directory. An edit approval shows the exact diff and binds
  the exact old and new content. `git push` is hard-blocked.
- Permission rules (deny over ask over allow, with specifiers and
  shell decomposition), permission modes (observe, ask, auto,
  trusted, plan), and a sandbox dial that is separate from
  approvals. Auto mode sends low/medium exact approvals to a
  classifier model first (`--auto-classifier-model`, default the
  session model); high risk, rule asks, and force-approval
  actions still ask the human, and reviewer errors escalate to
  the human prompt instead of approving.
- Plan mode as a permission state with a plan file, shadow-git
  checkpoints with code + conversation rewind (`/rewind` picker, summary mode), and a context inspector that
  shows estimated tokens by category.
- Subagents with fresh context, Markdown profiles, permission
  intersection (a child never exceeds its parent), depth and
  parallel caps, per-child budgets under one aggregate fan-out
  spend ceiling shared by every descendant, worktree isolation,
  and background sessions. MCP tools are inherited by children with schemas
  deferred again and exact approval routed to the human.
- Vision input: attach images to a turn with `styx run --image
  PATH`, `/image <path>` in the REPL/TUI, ACP image blocks, or
  the desktop composer. PNG/JPEG/GIF/WebP by magic bytes, 5 MiB
  and 8 per turn; Anthropic base64 blocks and OpenAI-compatible
  `image_url` data URLs from one canonical part. Image data is
  stripped before the session is saved (name/media type kept).
- Advisor consult: the root session can ask a second model for a
  second opinion before a consequential decision (`advisor` tool
  or `/advisor [question]`; `--advisor-model` /
  `STYX_ADVISOR_MODEL`, default the session model on the same
  route). The advisor sees a bounded, redacted digest, has no
  tools, and its reply is advisory only. Consults are capped per
  session (`STYX_ADVISOR_MAX_CALLS`, default 5; 0 disables),
  never offered to subagents, and gated by the same hooks and
  permission rules as delegation.
- Model-written compaction: stage B summarization asks the
  session model (or `--compaction-model` /
  `STYX_COMPACTION_MODEL` on the same route) for the summary of
  older turns from a bounded, redacted digest with no tools,
  validated for non-empty, bounded, actually-shrinking output.
  Any failure, and `--compaction-summarizer extractive`, falls
  back to the deterministic extractive summary; the compaction
  event and `/compact` output record the source and fallback
  reason. Scripted/mock providers are never called for a
  summary, so offline runs stay offline.
- Agent teams: sessions join a named team as named teammates,
  exchange peer messages (direct or broadcast, inbox with read
  marking), and coordinate on a shared task list with claiming,
  persisted across terminals, desktop, and gateway (`team` tool,
  `styx team`, `/team`). Peer messages are labelled data, never
  user instructions; names are bound to their session.
- Dynamic workflows: the root session writes a restricted
  Python script that orchestrates subagents deterministically
  (`agent()`, `parallel()`, `pipeline()`, `phase()`, `log()`,
  read-only `tool()`), AST-allowlisted and run in a scrubbed
  subprocess with no direct file, network, or secret access;
  every primitive passes the normal delegate/tool gates and the
  script needs exact approval bound to its hash. Runs persist
  with per-agent steps and resume reuses completed steps
  (`workflow` tool, `styx workflow`, `/workflows`).
- Skills with progressive disclosure, an MCP client (stdio and
  streamable HTTP, deferred schemas, scoped configuration, prompt
  skills on every surface: the desktop has an MCP page listing
  servers, deferred tools, and prompts, and its composer accepts
  `/mcp__<server>__<prompt>` like the REPL), hooks
  that can deny and inject labelled `additionalContext`, and an
  instruction hierarchy with workspace trust gating.
- Learning that stays visible and gated: bounded MEMORY.md and
  USER.md, background reflection, and skill proposals all stage in
  one approval inbox with provenance. Learning never grants
  authority. A curator ages unused skills (stale, then archived,
  never deleted) with an append-only ledger and rollback by hash.
- Isolated profiles, shared projects across profiles (`styx
  project add|list|show|share|unshare|remove`: a directory owned
  by one profile, shared with named profiles or all; visibility
  only, workspace trust and approvals still apply; the desktop
  sidebar lists visible projects and opens them as workspaces),
  durable cron jobs (five-field cron or
  natural language such as `every weekday at 9am`, canonicalized
  deterministically with no model call; `styx cron parse`
  previews the expression; optional per-job `--jitter-seconds`
  spreads fires sharing a minute by a deterministic delay; the
  agent itself can propose jobs through its `cron` tool when work
  recurs, and every create/enable/disable/remove is a forced exact
  approval showing the canonical schedule, next fire, and verbatim
  prompt, with policy, delivery, and budget pinned so a proposed
  job can never pre-authorize its own future actions),
  a desktop custom accent colour with live preview that tints
  the desktop backgrounds (persisted only on Save; closing
  Settings without saving reverts),
  a messaging gateway
  (Telegram, Discord, Slack, Email, Signal, and WhatsApp with
  allowlist pairing and in-chat exact approvals; Discord and
  Slack receive by polling configured channels, Email by
  polling a mailbox over IMAP, Signal by polling a local
  signal-cli-rest-api instance, WhatsApp over Meta's official
  Cloud API with a signed webhook behind the operator's
  public HTTPS URL; one run at a time per chat, with distinct
  messages arriving during a run queued into a single follow-up
  run and redelivered message ids dropped; chats continue
  their bound session across messages, and an async shell hook
  can wake an idle chat or desktop session when something it
  watches finishes),
  recipes with a deterministic DAG runner and verifier retries,
  checksum-pinned subprocess plugins, and local, Docker, and SSH
  terminal backends behind the same policy gates.
- Sessions you can audit: an append-only, hash-chained SQLite event
  log with deterministic replay, FTS5 session search, trajectory
  export, and cost reporting that says unknown instead of
  inventing a price. Resuming a session that is still open on
  another surface (desktop, another terminal, gateway, editor)
  warns that the two will not see each other's work; it never
  blocks the resume. `styx repl --continue` (or `-c`) resumes the
  most recent session in this workspace, `--resume [id]` (`-r`)
  resumes by id or picks from recent sessions, and the same flags
  work on `styx tui` and `styx run --task ...`.
- Reasoning effort dial: `--effort`, `STYX_EFFORT`, `/effort`, TUI
  Shift+Up/Down, and a desktop status-bar picker set
  low/medium/high/xhigh/max; auto (the default) omits effort from
  the provider payload. Untrusted workspace settings cannot set it.

## Desktop IDE

```
cd desktop
npm install
npm start
```

The renderer has no Node or shell access. It talks to the Python
session service on 127.0.0.1 with a per-launch auth token; every
request is re-validated server-side. The interface is
terminal-first: a status line (model, mode, context, cost, inbox),
inline diffs on exact-approval cards, a slash command palette, a
plan mode banner, a model picker fed by the route's own model
list, a checkpoint rewind picker, and a context
breakdown, alongside the learning surfaces: memory caps, the
approval inbox, the journey timeline, the skill library with
curator state, profile switching, and gateway and cron status.
Brand colours are cyan `#5EE7FF` and violet `#A78BFA` on deep ink
`#0B1226`.

Packaging: `npm run pack:linux`, `npm run pack:mac`, and
`npm run pack:win` (Windows x64 zip and NSIS installer config) in
`desktop/`. See docs/release.md for the full release path,
including the frozen-Python option for a zero-Python build.

## Safety model

- Approvals are exact and per action. No approval callback means a
  gated action is blocked, not executed.
- Untrusted workspaces cannot load project hooks, permission allow
  rules, skills, MCP servers, or plugins. Trust is explicit:
  `styx trust`.
- Secrets come from the environment only and are redacted from
  events, history, and tool results.
- Learned writes never apply themselves. Memory and skill changes
  wait in the inbox for a human decision.
- The desktop API listens on loopback only and requires the
  per-launch token. See SECURITY.md for the full threat model.

## Documentation

- docs/user-guide.md: CLI reference, configuration, profiles,
  cron, gateway, recipes, learning, and the desktop.
- docs/release.md: npm packaging, desktop builds, Windows path,
  and publish steps.
- CHANGELOG.md: release notes.

## Development

```
python3 -m unittest discover -s tests
node --check bin/styx.js
npm pack
```

The suite runs offline with scripted providers and stub servers.
No API key is needed.

## Support

Styx is maintained by Darren Labs. Use [GitHub Issues](https://github.com/DarthSandD/styx-harness-ide/issues) for bugs and feature requests. For Darren Labs projects and contact routes, see [darrenlabs.pages.dev](https://darrenlabs.pages.dev/).

## License

MIT. See LICENSE and THIRD_PARTY_NOTICES.md. Styx is an original
implementation; it studies public behaviour concepts from other
harnesses and copies no proprietary code, prompts, or assets.
