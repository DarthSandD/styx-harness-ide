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

## Claude Code CLI capabilities

| Capability | Styx stage | Status |
|---|---|---|
| Interactive terminal session (REPL/TUI) | 0 basic run, 1 full REPL | done: styx repl, line-based, no full-screen TUI yet |
| Streaming output | 0 | done |
| Native tool use: read, edit exact-replace, write, glob, grep, bash | 0 | done |
| Parallel tool calls | 0 | done (read batches) |
| Permission modes and exact approval prompts | 0 ask/observe/trusted, 1 rules | done: observe, ask, trusted, plan, exact approvals |
| Permission rules deny over ask over allow, with specifiers | 1 | done, with shell decomposition |
| Sandbox separate from approvals | 1 | done: off, workspace-write, read-only; bubblewrap verified, sandbox-exec untested on macOS |
| Slash commands | 1 core set, grows per stage | done core set plus stage 2: context, skills, memory, compact |
| Sessions, resume, continue | 0 event log + replay, 1 resume UX | done: list, show, replay, resume |
| Headless/print mode, scriptable | 0 run, 3 schema-typed output | done: styx run text and JSON envelope, --output-schema with bounded repair, exit 0 finished, 1 stopped, 3 schema-invalid |
| Model selection and switching | 0 provider/model flags, 2 roles, 3 profile models | partial: provider/model flags and per-profile model for subagents (own provider instance, mock reuses parent); mid-session switching not built |
| Subagents (Markdown definitions, fresh context, summary return) | 3 | done: delegate envelope, explore/plan/general plus user and trusted project profiles, hidden system agents, permission intersection, depth and parallel caps, budget caps, cancellation |
| Skills (SKILL.md, progressive disclosure) | 2 load, 4 manage | done load: metadata index, body on invocation, trust-gated project skills; management stage 4 |
| Hooks (deterministic, can deny) | 1 | done: Pre/PostToolUse, UserPromptSubmit, SessionStart/End, Stop |
| Plan mode (permission state, plan file) | 1 | done |
| MCP client (deferred schemas, trust approval) | 2 deferred, 5 full | done deferred: stdio client, names-only index, tool_search loads schema, mcp_call needs exact approval; full scopes/limits stage 5 |
| Instruction hierarchy (project/user/local files) | 2 | done: capped chain, trust-gated project/local, just-in-time subdirectory files |
| Auto-memory | 2 bounded + inbox, 4 reflection | partial: bounded MEMORY.md/USER.md frozen snapshot and staged inbox approval done; autonomous reflection and curator stage 4 |
| Compaction with re-injection from disk | 2 | done: prune then extractive summarize, task/plan/files re-injected, event recorded |
| Checkpoints and rewind | 1 | done: shadow git, files-only restore |
| Settings scopes | 1 | done: user, project, local, trust gating, config explain |
| Background sessions | 3 | done: detached subprocess supervisor, durable state, heartbeat, stall detection, list/status/output/cancel, completion event |
| Worktree isolation | 3 | done: git worktree at HEAD or labelled copy fallback, diff summary, explicit merge-back with conflict refusal, cleanup when unchanged |
| Context inspector | 2 | done: styx context and /context, estimated tokens by category vs window |
| Web fetch/search tools | 2 | done: web_fetch readable text with SSRF guard, web_search API provider plus keyless HTML fallback with honest failure, WebFetch(domain)/WebSearch(pattern) rules, exact approval by default, sandbox network-off fails closed |
| Cost and usage reporting | 0 | done (unknown when provider hides cost) |
| Budgets and stuck detection | 0 | done |

## Hermes CLI capabilities

| Capability | Styx stage | Status |
|---|---|---|
| Interactive CLI session | 0 basic, 1 full | done: styx repl |
| Tool use with approvals, hardline deny floor | 0, 1 rules | done: rules plus hard floor, git push hard-blocked |
| Bounded curated memory (MEMORY.md, USER.md, frozen snapshot) | 2 files + inbox, 4 learning | partial: bounded files, frozen snapshot, staged approval done; reflection/curator stage 4 |
| Session search (SQLite FTS5) | 4 | pending |
| Autonomous skill creation and patching | 4, staged inbox approval | pending |
| Background reflection proposing memory/skill patches | 4 | pending |
| Curator aging, ledger, rollback | 4 | pending |
| /learn and /journey | 4 | pending |
| Messaging gateway (Telegram, WhatsApp, in-chat approvals) | 5 | pending |
| Isolated profiles | 5 | pending |
| Durable cron jobs | 5 | pending |
| Delegation to subagents | 3 | done: same delegate tool, envelope, caps, and permission intersection as the Claude Code row |
| Tool-RPC code execution | 3 | done: code tool, Python script with tools.read/grep/glob/edit/write/bash over JSON lines through the same gates, stdout and result only into context |
| Recipes and workflow DAG | 5 | pending |
| Plugins and hooks | 1 hooks, 5 code plugins | hooks done, code plugins pending stage 5 |
| Terminal backends (local, Docker, SSH) | 1 sandbox dial, later backends | sandbox dial done, Docker and SSH backends later |
| Model/provider routing | 0 Styx Router default + native providers | done |
| Trajectory recording for evaluation | 4 | pending |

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

Primary surface is the npm CLI. Route: Node wrapper bin spawning the
bundled stdlib-only Python core (python3 >= 3.10 check, clear error if
missing), package name styx-harness (free on npm at 2026-12-11 check;
styx and styx-cli are taken by an unrelated project). Frozen
per-platform binaries are the later zero-Python option. Publishing
needs Darren's NPM_TOKEN secret in this repo; nothing is published yet.

## Surface order and runner gate (Darren, 2026-12-11)

Order: CLI on npm first, then live desktop for macOS and Linux.
Browser surface only after the runner gate passes. Hard gate: GitHub
Actions on Linux and macOS runners must build and test Styx with the
parity checks for the delivered stages running there (unit suite,
clean-machine npx install and demo, headless run against a mock and a
recorded provider fixture, approval and replay checks, desktop build
smoke on both OSes) before any browser surface work starts.
