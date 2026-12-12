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
| Slash commands | 1 core set, grows per stage | done core set plus stage 2 context, skills, memory, compact and stage 4 inbox, learn, journey, search, reflect, extended skills |
| Sessions, resume, continue | 0 event log + replay, 1 resume UX | done: list, show, replay, resume |
| Headless/print mode, scriptable | 0 run, 3 schema-typed output | done: styx run text and JSON envelope, --output-schema with bounded repair, exit 0 finished, 1 stopped, 3 schema-invalid |
| Model selection and switching | 0 provider/model flags, 2 roles, 3 profile models | partial: provider/model flags and per-profile model for subagents (own provider instance, mock reuses parent); mid-session switching not built |
| Subagents (Markdown definitions, fresh context, summary return) | 3 | done: delegate envelope, explore/plan/general plus user and trusted project profiles, hidden system agents, permission intersection, depth and parallel caps, budget caps, cancellation |
| Skills (SKILL.md, progressive disclosure) | 2 load, 4 manage | done: metadata index, body on invocation, trust-gated project skills; management through staged inbox approval (create, patch, edit, archive, support file) with template, duplicate detection, provenance |
| Hooks (deterministic, can deny) | 1 | done: Pre/PostToolUse, UserPromptSubmit, SessionStart/End, Stop |
| Plan mode (permission state, plan file) | 1 | done |
| MCP client (deferred schemas, trust approval) | 2 deferred, 5 full | done: stdio and streamable HTTP, names-only index, tool_search loads schema, mcp_call needs exact approval, user/project/local scopes with whole-entry precedence and trust gating, per-server allow/deny, timeout, output cap, rate limit, env filtering, health CLI |
| Instruction hierarchy (project/user/local files) | 2 | done: capped chain, trust-gated project/local, just-in-time subdirectory files |
| Auto-memory | 2 bounded + inbox, 4 reflection | done: bounded MEMORY.md/USER.md frozen snapshot, staged inbox approval, background reflection (off, manual, auto) into the unified inbox, curator with ledger and rollback; cap overflow stages a visible consolidation proposal |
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
| Bounded curated memory (MEMORY.md, USER.md, frozen snapshot) | 2 files + inbox, 4 learning | done: bounded files, frozen snapshot, staged approval, reflection, curator, consolidation proposals at the cap |
| Session search (SQLite FTS5) | 4 | done: FTS5 index over sessions, messages, tool calls; discovery, scroll, read, browse; no LLM calls; labelled LIKE fallback; session_search tool read-only and plan-safe |
| Autonomous skill creation and patching | 4, staged inbox approval | done: skill_propose plus CLI, quality template, lessons-not-logs rejection, duplicate detection, provenance; approval lands the skill for next session, rejection leaves no file |
| Background reflection proposing memory/skill patches | 4 | done: off, manual, auto; hidden reflection profile with memory_propose and skill_propose only, strict schema, what-not-to-save, preference order, cost recorded, unified inbox |
| Curator aging, ledger, rollback | 4 | done: telemetry counters, 14d stale, 30d archived never deleted and restorable, pinned and referenced skipped, opt-in consolidation proposals, append-only ledger with hashes, ledger failure blocks writes, rollback by hash |
| /learn and /journey | 4 | done: /learn distils file, URL through the web_fetch gate, or session into an inbox skill proposal; /journey audits proposals, approvals, rejections, curator actions, rollbacks |
| Messaging gateway (Telegram, WhatsApp, in-chat approvals) | 5 | telegram done: allowlist pairing, per-chat profile routing, in-chat exact approvals bound to a hash, token env-only and redacted, stub-server tested; whatsapp seam only, honestly not implemented (no clean stdlib path) |
| Isolated profiles | 5 | done: isolated home per profile, default preserves legacy paths, clone excludes sessions/trust/allowlists/credentials, delete needs --yes, isolation tested |
| Durable cron jobs | 5 | done: jobs as data, daemon and tick, idempotent fires, overlap/missed policies, unattended denials recorded, delivery to file/log/gateway, curator references |
| Delegation to subagents | 3 | done: same delegate tool, envelope, caps, and permission intersection as the Claude Code row |
| Tool-RPC code execution | 3 | done: code tool, Python script with tools.read/grep/glob/edit/write/bash over JSON lines through the same gates, stdout and result only into context |
| Recipes and workflow DAG | 5 | done: YAML subset plus JSON, typed params, deterministic DAG with cycle detection, sub-recipes, verifier retries, permission cap |
| Plugins and hooks | 1 hooks, 5 code plugins | done: hooks plus checksum-pinned subprocess plugins (hook-command and JSON-RPC tiers, never in-process), untrusted project plugins refused, plugin tools behind exact approval |
| Terminal backends (local, Docker, SSH) | 1 sandbox dial, 5 backends | done with honest limits: local, docker, and ssh behind the same policy gates, unavailable errors instead of silent fallback; docker not live-verified (unavailable on the dev VM), command construction unit-tested |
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
