# Styx CLI parity map

Acceptance bar (Darren, 2026-12-11): the npm CLI must have the same
capabilities as the Claude Code CLI and the Hermes CLI, and work like
them. This file tracks parity line by line. A capability counts as
delivered only when its stage acceptance test passes live.

Stage key: 0 foundation loop, 1 control plane, 2 context engine,
3 delegation, 4 learning plane, 5 persistence surfaces, 6 product
surfaces. See STUDY-2026-12-11.md for stage acceptance criteria.

Stage 0 independently verified 2026-12-11: full suite green, a real
model run through Styx Router completed a multi-file edit with
parallel reads and exact approvals, and session replay from the
SQLite event log was deterministic with a valid hash chain (tamper
test on a copy correctly failed verification). One defect found and
fixed in verification: a stopped session exited 0; it now exits 1.

Stage 1 control plane built 2026-12-12: permission rules with shell
decomposition, settings scopes with trust gating, deterministic
hooks, plan mode as a permission state with plan file, shadow-git
checkpoints with files-only restore, sandbox dial (bubblewrap
verified live on Linux; sandbox-exec profile generated, not yet run
on macOS), REPL with core slash commands, session resume. Study
acceptance checks are covered by tests: compound-command bypass
fails closed, untrusted repo cannot load hooks or allow rules, plan
mode cannot edit, checkpoint restore files-only works, hook denial
reaches the model with its reason.

Stage 2 context engine built 2026-12-12: three-tier cache-stable
prompt, instruction hierarchy with caps and trust gating plus
just-in-time subdirectory instructions, bounded auto-memory
(MEMORY.md 2,200 chars, USER.md 1,375 chars, frozen snapshot) with
staged inbox approval, repo-map (ast plus regex definitions,
PageRank ranking, token budget; no tree-sitter, core stays
stdlib-only), SKILL.md progressive disclosure, MCP stdio client
with deferred schemas and exact-approval calls, staged compaction
(prune then extractive summarize) with re-injection from disk, and
the /context inspector. Study acceptance checks are covered by
tests: a long scripted task compacts mid-loop and continues,
context budget by category is visible, a skill body loads only on
invocation, and the repo-map fits its budget on this repository
(225 files scanned, about 1,005 of 1,024 tokens). Live model run
through Styx Router was not repeated: STYX_API_KEY is not set in
this environment, so verification used the scripted provider
through the exact CLI and runtime paths, as in Stage 1.

Stage 2 web tools built 2026-12-12 (the Stage 2 leftover):
web_fetch (stdlib urllib, html.parser readable-text extraction,
caps, redirects re-checked per hop, content-type and charset
handling, clear User-Agent, credential URLs refused, output
redacted) and web_search (provider seam: JSON search API via
STYX_SEARCH_API_URL plus STYX_SEARCH_API_KEY from the environment,
else a keyless public HTML endpoint that returns a structured
honest error when blocked, never fabricated results). SSRF guard
blocks private, loopback, link-local, and metadata addresses by
default, with STYX_WEB_ALLOW_PRIVATE as the explicit local-dev
opt-in that untrusted workspaces cannot set. Permission rules
match WebFetch(domain) and WebSearch(pattern), deny over ask over
allow; default is exact approval showing the URL or query, an
allow rule pre-authorizes, plan mode keeps both tools through the
same gate, and a sandbox dial with network off fails both before
any approval prompt. Evidence: 25 new stub-server tests (no live
network) plus a scripted-provider CLI exercise in a scratch
workspace; full suite 241 tests green.

Stage 3 delegation built 2026-12-12: delegate tool with a
structured envelope and summary-plus-metadata return, Markdown
agent profiles (explore, plan, general, plus hidden system agents
with deny-all or narrow policies) with trust-gated project
profiles, permission intersection (child never exceeds parent,
exact approvals routed to the parent callback with child
identity), depth cap 2 and parallel cap 4 by default, budget caps
(iterations, tokens, time, cost), cancellation propagation,
worktree isolation (real git worktree at HEAD, labelled copy
fallback for non-git workspaces, explicit merge-back with
conflict refusal), background sessions as detached subprocesses
with durable state, heartbeat and stall detection, schema-typed
headless runs (JSON Schema subset validator, bounded repair,
exit 3 on schema failure, JSON envelope), and tool-RPC code
execution (Python script, tools.* over JSON lines through the
same gates, intermediate data out of context). Study acceptance
is covered by tests: three parallel read-only explorations return
summaries only with the parent context small, a child is denied
what the parent is denied and cannot use non-allowlisted tools,
and depth, concurrency, budget, and cancellation caps hold. Live
model run through Styx Router was not repeated: STYX_API_KEY is
not set in this environment, so verification used scripted
providers through the real runtime and CLI paths. Known limits:
MCP tools are not inherited by children, a provider call in
flight cannot be interrupted by cancellation, git worktrees do
not include uncommitted parent changes, and code scripts with
the sandbox off are bounded by exact approval like bash.

Stage 4 learning plane built 2026-12-12: SQLite FTS5 session
search over the event log (discovery, scroll, read, browse; no LLM
calls; labelled LIKE fallback when FTS5 is missing) plus the
read-only plan-safe session_search tool; skill manager
(create, patch, edit, archive, support file) through staged inbox
approval only, with quality template, lessons-not-logs rejection,
duplicate detection, and provenance; background reflection
(off, manual, auto) with the hidden reflection profile narrowed to
memory_propose and skill_propose, strict proposal schema,
what-not-to-save enforcement, patch-loaded-first preference order,
and recorded cost; unified inbox for memory, skill, and
consolidation proposals; curator telemetry, 14 day stale and
30 day archive aging (never deleted, restorable, pinned and
referenced skipped), opt-in consolidation proposals, append-only
ledger with SHA-256 before and after, ledger failure blocking
writes, rollback by ledger hash; /learn and /journey; trajectory
export as deterministic redacted JSONL (styx-trajectory/1). Study
acceptance is covered by tests: a complex scripted task with auto
reflection stages a skill proposal with provenance, approving
makes the next session load it, rejecting leaves no skill file, a
bad patch rolls back by ledger hash, the memory cap stages a
visible consolidation proposal, and a learned skill plus memory
entry containing permission-widening text does not change
effective rules, exact approval behaviour, or the hard floor
(git push still blocked, declared tools capped by parent
permissions). Live model run through Styx Router was not repeated:
STYX_API_KEY is not set in this environment, so verification used
scripted providers through the real runtime and CLI paths. Known
limits: reflection distillation for /learn is deterministic, not
model-written; curator references exist before cron (Stage 5);
the ledger stores prior content, so the data directory is private.

Stage 5 persistence surfaces built 2026-12-12: isolated profiles
(default preserves legacy paths, clone excludes sessions, trust,
allowlists, and credentials with the excluded list printed),
durable cron (five-field parser, idempotent fires, overlap and
missed policies, daemon lock and heartbeat, tick for external
schedulers, unattended exact approvals denied and recorded,
narrow allow rules pre-authorize, hard floor unchanged, file,
log, and gateway delivery, curator references for cron skills),
messaging gateway (channel-neutral core, allowlist pairing,
per-chat profile routing, per-channel tool restrictions, in-chat
exact approvals bound to a hash with timeout denying, Telegram
Bot API over urllib with the token from the environment only and
redacted, WhatsApp as a documented seam with webhook payload
validation and no fake sending), recipes (bounded YAML subset
parser plus JSON, typed params, deterministic DAG runner with
cycle detection, sub-recipes, verifier retries with feedback and
honest failure, tool allowlist capped by parent permissions),
MCP full (user, project, local scopes with whole-entry
precedence and trust gating, per-server allow and deny lists,
timeout, output cap, rate limit, env filtering with secrets not
inherited, streamable HTTP transport with JSON and SSE replies
and auth headers from the environment, health CLI), code plugins
(manifest with checksum pin, hook-command and subprocess JSON-RPC
tiers, never in-process, untrusted project plugins refused,
plugin tools behind exact approval), and terminal backends
(local, docker, ssh behind the same policy gates with honest
unavailable errors). Study acceptance is covered by tests: a
cron tick runs a due job unattended through the real runtime and
a dangerous write is denied and recorded while a narrow allow
rule pre-authorizes it and git push stays blocked; a gateway
message routes to the correct profile and session with
non-allowlisted users refused and approve and deny replies bound
to the approval hash; a recipe verifier retries until the check
passes and fails honestly when it never does. Live model run
through Styx Router was not repeated: STYX_API_KEY is not set in
this environment, so verification used scripted providers through
the real runtime and CLI paths, plus stub Telegram and MCP
servers on loopback. No real message was sent. Known limits:
WhatsApp sending and receiving are not implemented (no clean
stdlib path); docker is unavailable on the development VM, so
the docker backend is unit-tested for command construction and
honest unavailability, not live-verified; SSH reachability is
proven by the first command, not pre-checked; plugin tools and
MCP tools are not inherited by subagents.

Stage 6 product surfaces built 2026-12-12: npm packaging
(package name styx-harness, Node wrapper bin spawning the bundled
stdlib-only Python core, Python 3.10 or newer detection including
the Windows py launcher, stdio, signals, arguments, and exit
codes forwarded, minimal files allowlist with license and
notices; not published, publishing needs the maintainer token and
explicit word), desktop session service wiring (the Electron
shell now drives the same make_runtime session service as the
CLI, per-launch auth token required on the local API, sandboxed
renderer with no Node or shell access, server-side re-validation,
first-run local-only with the offline mock default, provider keys
from the environment only, stale packaged dist and the old v4
backup removed), the UI blend (terminal-first status line with
model, mode, context, cost, and inbox; inline diffs on
exact-approval cards in desktop and REPL; slash command palette;
plan mode banner; checkpoint rewind picker; context breakdown;
learning made visible with memory caps, inbox approvals, journey
timeline, skill library with curator state, profile switching,
gateway and cron status; cyan #5EE7FF and violet #A78BFA on deep
ink #0B1226; upstream-name sweep of the UI strings is clean),
mid-session model switching in the REPL, MCP inheritance by
subagents (child view of the parent servers, schemas deferred
again, exact approval routed to the parent human; dropped when
the parent has no MCP servers; code plugins still not inherited),
Windows x64 packaging path (npm wrapper with py launcher
documented, electron-builder win x64 zip and NSIS config
present; a Windows desktop binary is not claimed until built and
smoke-tested on Windows), docs and release notes, and a GitHub
Actions gate for Linux and macOS. Verification used the scripted
mock provider throughout: STYX_API_KEY is not set in this
environment, so no live model run is claimed for this stage. The
Electron GUI test passed under Xvfb on Linux (demo task, Monaco
editor, xterm, panels, palette). Final audit counts are below.

## Claude Code CLI capabilities

| Capability | Styx stage | Status |
|---|---|---|
| Interactive terminal session (REPL/TUI) | 0 basic run, 1 full REPL, 6 status/palette, 20 full-screen TUI, 26 grammar, 27 steering | partial: line REPL plus opt-in full-screen curses TUI (boxed composer with placeholder and mode chip, attached slash palette, busy elapsed/interrupt status, modal approvals, mouse, bracketed paste, mid-turn steering queue with queued count and Esc/Ctrl-C interrupt); no ghost-text autocomplete, steering is full-screen only |
| Streaming output | 0 | done |
| Native tool use: read, edit exact-replace, write, glob, grep, bash | 0 | done |
| Parallel tool calls | 0 | done (read batches) |
| Permission modes and exact approval prompts | 0 ask/observe/trusted, 1 rules | done: observe, ask, auto (classifier-reviewed), trusted, plan, exact approvals |
| Permission rules deny over ask over allow, with specifiers | 1 | done, with shell decomposition |
| Sandbox separate from approvals | 1 | partial: off, workspace-write, read-only; bubblewrap verified on Linux, sandbox-exec profile generated but not yet run on macOS |
| Slash commands | 1 core set, grows per stage | done core set plus stage 2 context, skills, memory, compact and stage 4 inbox, learn, journey, search, reflect, extended skills |
| Sessions, resume, continue | 0 event log + replay, 1 resume UX | done: list, show, replay, resume |
| Headless/print mode, scriptable | 0 run, 3 schema-typed output | done: styx run text and JSON envelope, --output-schema with bounded repair, exit 0 finished, 1 stopped, 3 schema-invalid |
| Model selection and switching | 0 provider/model flags, 2 roles, 3 profile models, 6 REPL switch | done: provider/model flags, per-profile model for subagents, and mid-session /model <name> switching in the REPL with conversation kept |
| Subagents (Markdown definitions, fresh context, summary return) | 3, 6 MCP inheritance | done: delegate envelope, explore/plan/general plus user and trusted project profiles, hidden system agents, permission intersection, depth and parallel caps, budget caps, cancellation, MCP tools inherited with deferred schemas and parent-routed exact approval |
| Skills (SKILL.md, progressive disclosure) | 2 load, 4 manage | done: metadata index, body on invocation, trust-gated project skills; management through staged inbox approval (create, patch, edit, archive, support file) with template, duplicate detection, provenance |
| Hooks (deterministic, can deny) | 1 | done: Pre/PostToolUse, UserPromptSubmit, SessionStart/End, Stop |
| Plan mode (permission state, plan file) | 1 | done |
| MCP client (deferred schemas, trust approval) | 2 deferred, 5 full | done: stdio and streamable HTTP, names-only index, tool_search loads schema, mcp_call needs exact approval, user/project/local scopes with whole-entry precedence and trust gating, per-server allow/deny, timeout, output cap, rate limit, env filtering, health CLI |
| Instruction hierarchy (project/user/local files) | 2 | done: capped chain, trust-gated project/local, just-in-time subdirectory files |
| Auto-memory | 2 bounded + inbox, 4 reflection | done: bounded MEMORY.md/USER.md frozen snapshot, staged inbox approval, background reflection (off, manual, auto) into the unified inbox, curator with ledger and rollback; cap overflow stages a visible consolidation proposal |
| Compaction with re-injection from disk | 2 | done: prune then extractive summarize, task/plan/files re-injected, event recorded |
| Checkpoints and rewind | 1 checkpoints, 25 conversation rewind | done: shadow git, `/rewind` picker restores code, conversation, both, or summary; points same-session/resumed only |
| Settings scopes | 1 | done: user, project, local, trust gating, config explain |
| Background sessions | 3 | done: detached subprocess supervisor, durable state, heartbeat, stall detection, list/status/output/cancel, completion event |
| Worktree isolation | 3 | done: git worktree at HEAD or labelled copy fallback, diff summary, explicit merge-back with conflict refusal, cleanup when unchanged |
| Context inspector | 2 | done: styx context and /context, estimated tokens by category vs window |
| Web fetch/search tools | 2 | done: web_fetch readable text with SSRF guard, web_search API provider plus keyless HTML fallback with honest failure, WebFetch(domain)/WebSearch(pattern) rules, exact approval by default, sandbox network-off fails closed |
| Cost and usage reporting | 0 | done (unknown when provider hides cost) |
| Browser use (navigate, snapshot refs, click, type, screenshot) | 7 | done: real Chromium over CDP, stdlib only; launch system Chrome/Chromium/Edge/Brave, attach via --browser-cdp-url, or desktop wrapper's bundled Electron as a dedicated browser window; per-origin exact approval, reads prompt-free, evaluate high-risk per script |
| Long-running process control (dev servers, watchers) | 7 | done: process start/poll/write/list/kill, start classified and approved exactly like bash, sandbox/backend wrapping matches bash |
| Budgets and stuck detection | 0 | done |

## Hermes CLI capabilities

| Capability | Styx stage | Status |
|---|---|---|
| Interactive CLI session | 0 basic, 1 full | done: styx repl |
| Tool use with approvals, hardline deny floor | 0, 1 rules | done: rules plus hard floor, git push hard-blocked |
| Bounded curated memory (MEMORY.md, USER.md, frozen snapshot) | 2 files + inbox, 4 learning | done: bounded files, frozen snapshot, staged approval, reflection, curator, consolidation proposals at the cap |
| Session search (SQLite FTS5) | 4 | done: FTS5 index over sessions, messages, tool calls; discovery, scroll, read, browse; no LLM calls; labelled LIKE fallback; session_search tool read-only and plan-safe |
| Autonomous skill creation and patching | 4, staged inbox approval | done: skill_propose plus CLI, quality template, lessons-not-logs rejection, duplicate detection, provenance; approval lands the skill for next session, rejection leaves no file |
| Background reflection proposing memory/skill patches | 4 | done: off, manual, auto; hidden reflection profile with memory_propose and skill_propose only, strict schema, what-not-to-save, preference order, cost recorded, unified inbox |
| Curator aging, ledger, rollback | 4 | done: telemetry counters, 14d stale, 30d archived never deleted and restorable, pinned and referenced skipped, opt-in consolidation proposals, append-only ledger with hashes, ledger failure blocks writes, rollback by hash |
| /learn and /journey | 4 | done: /learn distils file, URL through the web_fetch gate, or session into an inbox skill proposal; /journey audits proposals, approvals, rejections, curator actions, rollbacks |
| Messaging gateway (Telegram, WhatsApp, in-chat approvals) | 5 | partial: telegram done (allowlist pairing, per-chat profile routing, in-chat exact approvals bound to a hash, token env-only and redacted, stub-server tested); whatsapp seam only, honestly not implemented (no clean stdlib path) |
| Isolated profiles | 5 | done: isolated home per profile, default preserves legacy paths, clone excludes sessions/trust/allowlists/credentials, delete needs --yes, isolation tested |
| Durable cron jobs | 5 | done: jobs as data, daemon and tick, idempotent fires, overlap/missed policies, unattended denials recorded, delivery to file/log/gateway, curator references |
| Delegation to subagents | 3 | done: same delegate tool, envelope, caps, and permission intersection as the Claude Code row |
| Tool-RPC code execution | 3 | done: code tool, Python script with tools.read/grep/glob/edit/write/bash over JSON lines through the same gates, stdout and result only into context |
| Recipes and workflow DAG | 5 | done: YAML subset plus JSON, typed params, deterministic DAG with cycle detection, sub-recipes, verifier retries, permission cap |
| Plugins and hooks | 1 hooks, 5 code plugins | done: hooks plus checksum-pinned subprocess plugins (hook-command and JSON-RPC tiers, never in-process), untrusted project plugins refused, plugin tools behind exact approval |
| Terminal backends (local, Docker, SSH) | 1 sandbox dial, 5 backends | partial: local, docker, and ssh behind the same policy gates, unavailable errors instead of silent fallback; docker not live-verified (unavailable on the dev VM), command construction unit-tested |
| Model/provider routing | 0 Styx Router default + native providers | done |
| Trajectory recording for evaluation | 4 | done: styx trajectory export, deterministic redacted JSONL (styx-trajectory/1) with events, tool calls, outcomes, usage |

## Deliberate non-parity

- Ungated autonomous memory/skill writes (Hermes default): Styx stages
  every learned write through an approval inbox. Learning never grants
  authority. This is a safety upgrade, not a missing feature.
- Claude Code code and prompts: proprietary. Concepts only, original
  implementation. Behaviour parity, never copied text.
- Model weight training (GEPA/RL): offline research, not runtime.
  Later only, on evidence, never auto-merged.
- 70+ subcommands for parity's sake, voice, HUD, Quick Entry, hub or
  marketplace: deferred until the core loop earns them (study section
  3.3). Revisit on Darren's word.
- IDE extension surface: desktop IDE is Stage 6; editor extensions are
  not planned.

## npm release

Primary surface is the npm CLI. Route: Node wrapper bin spawning
the bundled stdlib-only Python core (Python 3.10 or newer check
including the Windows py launcher, clear error if missing or too
old), package name styx-harness. The tarball bundles only the
wrapper, Python core, docs, examples, README, CHANGELOG,
SECURITY, THIRD_PARTY_NOTICES, and LICENSE. Publishing needs the
maintainer NPM_TOKEN and explicit word; nothing is published yet.
See docs/release.md for verification and publish steps. Frozen
per-platform binaries remain the later zero-Python option.

## Surface order and runner gate (Darren, 2026-12-11)

Order: CLI on npm first, then live desktop for macOS and Linux.
Browser surface only after the runner gate passes. Hard gate:
GitHub Actions on Linux and macOS runners must build and test
Styx with the parity checks for the delivered stages running
there (unit suite, clean-machine tarball install and demo,
headless run against a mock, approval and replay checks) before
any browser surface work starts. The workflow is
.github/workflows/ci.yml; its status is whatever the latest run
on the remote says, and is not claimed here.

## Final parity audit (2026-12-12)

Every row above was walked against the test suite and CLI
exercises. Counts: 46 rows total, 42 done, 4 partial, 0 missing.
Claude Code rows: 26 done, 2 partial. Hermes rows: 16 done,
2 partial. (Stage 7 computer use added the browser and process
rows on 2026-12-13, verified against a real Chromium: navigate,
snapshot refs, click, type, screenshot, console, plus a full
agent loop starting an HTTP server with the process tool and
clicking through it in the browser with three exact approvals.)

Stage 8 (2026-12-13) added the wrapper stack (todo, goal,
artifact, notify, connector, structured ask_user) mapped in
STACK.md against the Muse surface; those rows live there, not in
the Claude/Hermes counts above.

Stage 9 (2026-12-15) parity program: PARITY-LATEST.md audits
Styx against Claude Code 2.1.346 and Hermes 1.0.3 (Claude 59
rows: 7 done, 31 partial, 18 missing, 3 hosted-only; Hermes 57
rows: 10 done, 30 partial, 15 missing, 2 hosted-only, wider
scope than the counts above). bench/ holds the same-task
benchmark with real runs. Stage 9 fixes: credential vault with
approval-gated browser fill, sandbox credential hiding,
crash-resumable subagents/background, voice seam. 403 tests.

Partial rows and exact reasons:

- Interactive terminal session: line REPL plus opt-in
  full-screen TUI (Stage 20, grammar aligned Stage 26,
  mid-turn steering queue Stage 27). Still partial: no
  ghost-text autocomplete, steering is full-screen only
  (line REPL has no mid-turn input), full-screen is opt-in
  (`styx tui` / `repl --fullscreen`) and unavailable on
  Windows (line REPL fallback).
- Sandbox: bubblewrap is verified on Linux; the macOS
  sandbox-exec profile is generated and unit-tested but has not
  been run on macOS in this environment.
- Messaging gateway: Telegram is done; WhatsApp sending and
  receiving are not implemented because there is no clean
  standard-library path (official API needs Meta business
  credentials plus a public webhook; unofficial bridges need a
  full protocol stack). The seam validates webhook payloads and
  refuses to fake sending.
- Terminal backends: local and SSH paths are implemented behind
  the policy gates; Docker is command-construction tested with
  honest unavailable errors, but Docker is unavailable on the
  development VM so it is not live-verified.

Evidence by area (test files under tests/): foundation loop,
streaming, tools, approvals, budgets
(unit/test_stage0_runtime.py, unit/test_native_tools.py,
unit/test_runtime.py); permission rules, settings, hooks, plan,
checkpoints, sandbox, REPL basics (unit/test_stage1_runtime.py,
unit/test_permission_rules.py, unit/test_settings_hooks.py,
unit/test_checkpoints_sandbox.py); context engine, memory,
skills, MCP, compaction, web tools (unit/test_stage2_runtime.py,
unit/test_context_engine.py, unit/test_mcp_compaction.py,
unit/test_web_tools.py, unit/test_repomap_skills.py); delegation,
background, worktree, schema headless, code RPC
(unit/test_stage3_delegation.py); learning plane, inbox,
curator, search, journey, trajectory
(unit/test_stage4_learning.py); profiles, cron, gateway,
recipes, MCP scopes, plugins, backends
(unit/test_stage5_persistence.py); npm wrapper, desktop API auth
and endpoints, REPL status and model switching, approval diff
cards, MCP inheritance (unit/test_stage6_surfaces.py,
unit/test_desktop.py); CLI end to end
(integration/test_cli_e2e.py). Desktop GUI evidence: the Electron
click-through test in desktop/main.js (STYX_GUI_TEST=1) passed
under Xvfb on Linux.

Deliberate non-parity (unchanged): no ungated learned writes, no
proprietary code, prompts, or assets, no runtime GEPA or RL
training, no voice, HUD, or marketplace.

Stage 10 gateway breadth (15 Dec 2026, 0.5.0): Discord gateway
adapter alongside Telegram, same allowlist pairing, per-channel
tool restrictions, and hash-bound in-chat exact approvals.
Receiving polls configured channels over the Discord REST API
(STYX_DISCORD_TOKEN, STYX_DISCORD_CHANNELS) instead of holding a
gateway websocket; latency is bounded by the poll interval and
the bot needs the Message Content intent. First poll seeds the
cursor and never replays history. Cron delivery accepts
discord:<channel_id>. Evidence: unit/test_discord_gateway.py
against a stub Discord REST server; no live bot token on the VM,
so no live-channel claim. Slack/Signal/Email adapters and a real
WhatsApp implementation remain open. Competitor baseline moved
to Hermes v1.0.4 (Claude Code still 2.1.346); see
PARITY-LATEST.md.

Stage 11 gateway breadth (15 Dec 2026, 0.6.0): Slack gateway
adapter alongside Telegram and Discord, same allowlist
pairing, per-channel tool restrictions, and hash-bound
in-chat exact approvals. Receiving polls configured channels
over the Slack Web API conversations.history endpoint
(STYX_SLACK_TOKEN, STYX_SLACK_CHANNELS) instead of holding a
Socket Mode or Events API connection; latency is bounded by
the poll interval and thread replies are not polled. First
poll seeds the cursor and never replays history; bot,
subtype, empty, and own messages are skipped; HTTP 429
honours Retry-After. Cron delivery accepts
slack:<channel_id>. Evidence: unit/test_slack_gateway.py
(13 tests) against a stub Slack Web API server; no live
Slack workspace token on the VM, so no live-workspace claim.
Signal/Email adapters and a real WhatsApp implementation
remain open. Competitor baseline moved to Claude Code
2.1.347 (Hermes still v1.0.4); see PARITY-LATEST.md.

Stage 12 gateway breadth (15 Dec 2026, 0.7.0): Email gateway
adapter alongside Telegram, Discord, and Slack, same
allowlist pairing, per-channel tool restrictions, and
hash-bound exact approvals (reply body exactly
`approve <hash>`; quoted history stripped). Receiving polls
one mailbox by IMAP UID (STYX_EMAIL_ADDRESS,
STYX_EMAIL_PASSWORD, STYX_EMAIL_IMAP_HOST,
STYX_EMAIL_SMTP_HOST; optional username, ports, SMTP TLS
mode, mailbox) instead of holding an IDLE connection;
latency is bounded by the poll interval. First poll seeds
the UID cursor and never replays history; own,
auto-submitted, and DMARC-failed mail is skipped. Identity
is the sender address, which can be spoofed where the
receiving provider does not enforce SPF/DKIM/DMARC, so a
dedicated mailbox on an enforcing provider is the documented
setup. Cron delivery accepts email:<address>. Evidence:
unit/test_email_gateway.py (13 tests) against stub IMAP/SMTP
objects; no live mailbox credentials on the VM, so no
live-mailbox claim. Signal adapter and a real WhatsApp
implementation remain open. Competitor baseline unchanged:
Claude Code 2.1.347, Hermes v1.0.4 plus canary; see
PARITY-LATEST.md.

Stage 13 gateway breadth (15 Dec 2026, 0.8.0): Signal gateway
adapter alongside Telegram, Discord, Slack, and Email, same
allowlist pairing, per-channel tool restrictions, and
hash-bound exact approvals. Receiving polls a local
signal-cli-rest-api instance (STYX_SIGNAL_NUMBER,
STYX_SIGNAL_API_BASE default http://127.0.0.1:8080) that the
operator runs and registers themselves; Styx bundles no
Signal registration. First poll discards the backlog; own,
sync, receipt, and typing envelopes are skipped; repeats are
deduplicated in memory. Cron delivery accepts
signal:<recipient>. Evidence: unit/test_signal_gateway.py
(14 tests) against a stub signal-cli-rest-api server; no
live Signal number on the VM, so no live-Signal claim. A
real WhatsApp implementation remains open. Competitor
baseline: Claude Code 2.1.347, Hermes v1.0.4 plus canary
canary.20261215T065603Z-v1.0.4; see PARITY-LATEST.md.

Stage 14 auto mode (15 Dec 2026, 0.9.0): classifier-reviewed
exact approvals (ranked gap 5). In `auto` permission mode a
second model call with no tools reviews low/medium exact
approvals (`policy/auto_review.py`,
`--auto-classifier-model`/`STYX_AUTO_CLASSIFIER_MODEL`, default
the session model) and may approve that one exact action or
escalate to the human prompt. High risk, rule asks, credential
fills, voice, and other force-approval actions never reach the
reviewer; prohibited commands, outside-workspace paths, and
rule denies are decided first; malformed verdicts, errors, and
timeouts escalate; review stops after 3 consecutive escalations.
Verdicts are recorded as `auto_review` events. Delegation ranks
auto between trusted and ask; cron refuses auto unattended.
Also fixed: untrusted project settings could select a
permission mode and pre-approve risk classes; those keys are
now dropped. Evidence: unit/test_auto_mode.py (15 tests, full
suite 465 green). Real-model smoke on the 9Router fallback did
not complete (full-prompt latency over the 60s provider
timeout; one run escalated on reviewer timeout as designed),
so no real-model auto-approval is claimed. Competitor baseline
unchanged: Claude Code 2.1.347, Hermes v1.0.4 plus canary
canary.20261215T065603Z-v1.0.4; see PARITY-LATEST.md.

Stage 15 doctor (16 Dec 2026, 0.10.0): `styx doctor [--json]`
read-only health checks with fix hints (ranked gap 10 in
PARITY-LATEST.md). Checks Python, workspace, home/data
writability without creating anything, settings JSON per
scope, trust, provider route and key env presence by name
only, event DB integrity plus hash chain, sandbox backend
(fail only when required), browser, git, gateway env
presence, voice, memory caps, MCP config shape; exit 1 on
any fail, warns do not fail, each check isolated so a broken
check degrades to a fail entry. No network probes and no
secret values in output. Evidence: unit/test_doctor.py
(11 tests, full suite 476 green). Setup wizard and migration
import remain open, so onboarding is partial, not done.
Competitor baseline unchanged: Claude Code 2.1.347, Hermes
v1.0.4 plus canary canary.20261215T065603Z-v1.0.4; see
PARITY-LATEST.md.

Stage 16 WhatsApp gateway (16 Dec 2026, 0.11.0): ranked gap 3
closed. WhatsApp over Meta's official WhatsApp Business
Platform Cloud API (`styx gateway whatsapp run|status|pair`,
STYX_WHATSAPP_TOKEN, STYX_WHATSAPP_PHONE_NUMBER_ID,
STYX_WHATSAPP_VERIFY_TOKEN, STYX_WHATSAPP_APP_SECRET, all
environment-only): Graph API text send (4096-char chunking,
token refused over plain HTTP to non-loopback hosts), webhook
receive on loopback 127.0.0.1:18767 with Meta's verification
handshake and X-Hub-Signature-256 HMAC checked in constant
time before parsing, 1 MiB body cap, ack-first dispatch,
message-id dedupe for Meta retries, text and interactive
button/list replies, same allowlist pairing and hash-bound
exact approvals, cron delivery `whatsapp:<number>`, doctor
env check. Honest limits: operator creates the Meta
app/business account and exposes the webhook at a public
HTTPS URL (tunnel/reverse proxy); free-form text only inside
Meta's 24-hour customer service window, approved templates
outside it not implemented; a personal number cannot be
driven and no unofficial bridge is bundled. No live Meta
account claim: stub Graph server plus real loopback webhook
tests only. Evidence: unit/test_whatsapp_gateway.py (11
tests, full suite 487 green), secret sentinels absent from
status and errors. Competitor baseline moved: Claude Code
2.1.348 (15 Dec 2026, GitHub releases API; hook attachments,
fullscreen selection keys, config-restore and auto-mode
fixes, no row status change), Hermes still v1.0.4 plus
canary canary.20261215T065603Z-v1.0.4; see PARITY-LATEST.md.

Stage 17 ACP server (16 Dec 2026, 0.12.0): ranked gap 6
(IDE integration) partially closed. `styx acp` is an Agent
Client Protocol server over stdio JSON-RPC 2.0:
initialize, session/new (cwd validated), session/prompt on
a worker thread with agent_message_chunk streaming,
session/cancel, exact approvals bridged to the editor via
session/request_permission (allow_once/reject_once,
fail-closed). Honest limits: no loadSession, text prompts
only, client-supplied mcpServers not wired, each prompt a
fresh task (no conversation carry-over), protocol-shape
verified only, no live-editor claim. Evidence:
unit/test_acp.py (17 tests, full suite 504 green).
Competitor baseline unchanged: Claude Code 2.1.348, Hermes
v1.0.4 plus canary canary.20261215T065603Z-v1.0.4 (GitHub
releases API, 16 Dec 2026); see PARITY-LATEST.md.

Stage 21 surface parity (16 Dec 2026, 0.16.0): permission
modes accept-edits/dont-ask, notebook (.ipynb) cell reading,
output styles (builtin + custom files, CLI/REPL/env), session
fork with lineage and no approval carry-over, MCP server mode
(read-only tools over stdio), setup wizard report, read-only
update check, Dockerfile. Rows moved: permission modes,
notebook reading, output styles, MCP server mode, onboarding
partial-to-done or missing-to-partial; auto-update stays
partial (check only, install is the operator's command);
Docker image partial (Dockerfile shipped, no published
image). Evidence: unit/test_stage21_surface.py (14 tests).
Honest limits: no image/PDF vision input, no hosted share
links, no peer agent-team messaging, update never installs.

Stage 25 rewind (16 Dec 2026, 0.20.0): `/rewind` numbered
picker plus code/conversation/both/summary modes; checkpoint
message points recorded in session, stale points pruned or
cleared on compaction so conversation rewind refuses instead
of guessing; before-batch boundary normalized before the tool
turn; rewind event appended, full transcript stays in the
event log. Honest limits: points same-session/resumed-session
only, line picker, no desktop rewind-to-message. Evidence:
unit/test_rewind.py (10 tests), evidence/rewind-0.20.0.png,
live REPL smoke. Also removed the delegation budget test
wall-clock bound that flaked CI on windows-latest (39.78s
runner stall, semantics passing). Competitor baseline:
Claude Code 2.1.348 unchanged, Hermes moved to v1.0.5
(16 Dec 2026); see PARITY-LATEST.md.

Stage 26 full-screen TUI grammar (17 Dec 2026, 0.21.0): closes
the looks deltas recorded in Stage 25. No permanent header row
(identity in the welcome banner and terminal title); boxed
composer with placeholder and permission-mode chip in the
bottom rule (amber only for plan/trusted/accept-edits/dont-ask);
slash palette attached to the composer top rule; busy status
shows spinner, elapsed, ctrl+c interrupt, and tokens when
known, animated by a ticker thread while a turn runs; the
"? for shortcuts" hint appears exactly once (status row /
composer bottom, removed from the banner); welcome banner
keeps per-part colors in the full-screen scrollback via styled
segment rows; amber reserved for brand, prompt, spinner, and
selection (palette selection is amber-on-black, inline code is
a quiet chip, unselected slash names are body text). Modal
approvals render inside the same box. Evidence:
evidence/tui-grammar-0.21.0.png (rendered from real frame
segments, personally inspected), 4 new tests in
unit/test_tui_fullscreen.py. Honest limits: no ghost-text
autocomplete, no steering queue, banner rows wider than the
terminal wrap flat, competitors not installed on the VM so no
live side-by-side reference screenshot this run. Competitor
baseline unchanged: Claude Code 2.1.348, Hermes v1.0.5
(GitHub releases API, 17 Dec 2026); see PARITY-LATEST.md.

Stage 27 (0.22.0): mid-turn steering queue. While a turn runs
in the full-screen TUI the composer stays editable; Enter
queues the text (slash text queues as plain text, never
executes mid-turn), the scrollback shows a dim `queued: ...`
line, and the busy status row shows `· N queued`. The runtime
drains the queue FIFO as user messages at the next turn
boundary, and a steer pending at a final answer continues
the loop instead of finishing. Esc/Ctrl-C interrupt the turn
(composer draft kept); undelivered steers return in the
result as `pending_steers` and are prefilled into the
composer, never silently dropped. Approval/ask modals keep
exclusive key ownership (busy reader pauses). Evidence:
evidence/tui-steering-0.22.0.png (real frame segments,
personally inspected; evidence font lacks the spinner and
assistant glyphs), 12 new tests in unit/test_steering.py.
Honest limits: steering is full-screen only (line REPL has
no mid-turn input, desktop/ACP do not expose it), no
ghost-text autocomplete, real-terminal key timing verified
only against a fake curses window. Competitor baseline:
Claude Code moved to 2.1.349 (16 Dec 2026; MCP event
subscriptions, MCP sign-in prompt, fixes; no row status
change), Hermes still v1.0.5; see PARITY-LATEST.md.
