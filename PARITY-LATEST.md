# Styx parity audit: latest competitor baseline

Date: 16 December 2026 (Asia/Jakarta)
Styx: v0.12.0 (Stage 17, this run; audit rows below were tagged
against v0.3.0 and re-tagged only where a later addendum says so)
Claude Code baseline: 2.1.348, released 15 December 2026
(moved from 2.1.347; re-checked 16 Dec 2026 via the GitHub
releases API: latest stable; hook attachments, fullscreen
selection keys, config-restore env, auto-mode and gateway
fixes, no row status change)
Hermes Agent baseline: v1.0.4, released 14 December 2026, plus
canary `canary.20261215T065603Z-v1.0.4`, 15 December 2026 [H1]
(moved from v1.0.3; re-checked 15 Dec 2026 via the GitHub
releases API)

## Method

Primary sources only for competitor claims: Anthropic's Claude Code
GitHub release and official docs [C1][C2][C3][C4]; Nous Research's
hermes-agent GitHub releases and README [H1][H2]. No competitor code,
prompts, or assets were copied; concepts only. Styx status is evidenced
from this repo: `PARITY.md`, `STACK.md`, `README.md`,
`docs/user-guide.md`, a skim of `src/styx_harness/`, and the test tree
(377 `def test` functions counted across `tests/unit/` and
`tests/integration/` on 15 Dec 2026; the suite was not re-run for this
audit, so "done" means implemented and covered by a named test file,
not re-verified live in this pass).

Status key, from Styx's point of view against that competitor feature:
`done` = equivalent capability present and tested; `partial` = present
with a named limit; `missing` = no equivalent; `hosted-only` = the
competitor feature is a hosted service Styx deliberately does not
replicate (open equivalent named where one exists). Rows are tagged
`[C]` Claude Code, `[H]` Hermes, `[C+H]` both. Scorecard counts are
tallied from the tagged rows below, per competitor.

Baseline note: the original audit was pinned to Hermes v1.0.3
while v1.0.4 (~146 PRs since v1.0.3) had already shipped. The
15 Dec 2026 run moved the baseline to v1.0.4; nothing in the
v1.0.4 notes changes a row status. Claude Code remains at
2.1.346, confirmed latest stable on 15 Dec 2026.

## Scorecard (counts from the tables below)

| Competitor | Rows | Done | Partial | Missing | Hosted-only |
|---|---|---|---|---|---|
| Claude Code 2.1.348 | 59 | 7 | 31 | 18 | 3 |
| Hermes v1.0.4 + canary 14 Dec | 57 | 10 | 30 | 15 | 2 |

Reading: Styx's core loop, approvals, context engine, delegation, and
learning plane are at or near parity. The gap mass is concentrated in
surfaces and distribution (published installers, IDE extensions,
gateway breadth, voice, marketplace/catalog, auto-update), not in the
agent core. Several "missing" rows are deliberate non-parity from
`PARITY.md` (ungated learned writes, marketplace, voice) and are
counted as gaps anyway so the score stays honest.

## 1. Core loop and tools

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] Interactive terminal session | C: full TUI, fullscreen mode, `/` menu [C1][C4]. H: full TUI, multiline, slash autocomplete, interrupt-and-redirect [H2] | partial: line-based REPL, status line, slash palette, approval diff cards; no full-screen TUI, no multiline editor | `PARITY.md` partial row; `docs/user-guide.md` Known limits; `src/styx_harness/cli.py` |
| [C+H] Streaming output, interrupt and steer mid-turn | C: streaming, Esc interrupt, queued steering [C4]. H: token streaming, interrupt-and-redirect [H2] | partial: streaming done; mid-turn steering/queueing not evidenced | `src/styx_harness/agent/runtime.py`; `tests/unit/test_stage0_runtime.py` |
| [C+H] Native tools: read, edit, write, glob, grep, bash | C: built-in file/search/exec/web tools [C2]. H: terminal and file tools [H2] | done: exact-replace edit, parallel read batches, mutations serial | `src/styx_harness/tools/files.py`, `tools/terminal.py`; `tests/unit/test_native_tools.py` |
| [C+H] Parallel tool calls | C: parallel calls and subagents [C2]. H: parallel subagents, tool-RPC [H2] | done for read batches; mutations one at a time by design | `src/styx_harness/agent/runtime.py`; `PARITY.md` Stage 0 |
| [C+H] Headless / print mode, structured output | C: `claude -p` text/JSON, exit codes, Agent SDK [C1][C3]. H: CLI plus API server (see surfaces) [H2] | partial: `styx run` JSON envelope and `--output-schema` with bounded repair, exit 0/1/3; no embeddable SDK | `src/styx_harness/schema_output.py`; `tests/unit/test_stage3_delegation.py` |
| [C+H] Model and provider routing, mid-session switch | C: Claude models, third-party providers in CLI/IDE, effort levels [C3][C4]. H: many providers, `hermes model` switch, Nous Portal [H2] | partial: Anthropic, OpenAI-compatible, Styx Router route, REPL `/model` switch; far fewer first-class providers, no subscription OAuth sign-in | `src/styx_harness/models/`; `tests/unit/test_providers.py` |
| [C+H] Todo checklist and durable goals | C: `/goal`, bundled skills such as `/loop` [C1][C4]. H: goals with blocker re-check and self-resume in v1.0.3 window [H1] | partial: `todo` and `goal` tools with activity log; goals do not re-check blockers or self-resume | `src/styx_harness/stack.py`; `tests/unit/test_stage8_stack.py` |
| [C] Code intelligence (LSP symbol navigation, live diagnostics) | C: language-server navigation and type errors after edits [C2] | missing: repo-map is ast/regex + PageRank, no LSP client, no post-edit diagnostics | `src/styx_harness/repomap.py`; `PARITY.md` Stage 2 (no tree-sitter, stdlib only) |
| [C+H] Tool-RPC code execution (many calls, one context turn) | C: experimental Code Mode, JavaScript tool calls [C4]. H: Python scripts calling tools via RPC [H2] | done: `code` tool, `tools.*` over JSON lines through the same gates | `src/styx_harness/tools/rpc_code.py`; `tests/unit/test_stage3_delegation.py` |
| [C+H] Notebook and rich file reading | C: partial Jupyter notebook reading fixed in 2.1.346 [C1]. H: media attachments in gateway [H2] | missing: no notebook-aware read, no image/PDF input path evidenced | `src/styx_harness/tools/files.py` (text tools only) |

## 2. Approvals, safety, sandbox

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] Permission modes and exact approval prompts | C: Manual, acceptEdits, plan, auto, dontAsk, bypassPermissions [C4]. H: dangerous-command approval, allowlists, DM pairing [H2] | partial: observe, ask, trusted, plan with exact per-action approvals; no acceptEdits/dontAsk equivalents as named modes | `src/styx_harness/policy/`; `docs/user-guide.md` Configuration |
| [C] Auto mode: classifier model reviews actions instead of the human | C: separate classifier, default starting mode since v2.1.283; 2.1.346 checks edits to hook scripts [C1][C4] | missing: trusted mode auto-approves by risk class only, no classifier review | `src/styx_harness/policy/classifier.py` (rule classifier, not a model) |
| [C+H] Permission rules, deny over ask over allow, specifiers | C: rule engine, first match wins [C4]. H: approval and allowlist layers [H2] | done, with shell decomposition; compound-command bypass fails closed | `src/styx_harness/policy/rules.py`; `tests/unit/test_permission_rules.py` |
| [C+H] OS sandbox separate from approvals | C: Seatbelt/bubblewrap Bash sandbox; 2.1.346 adds `sandbox.allowNewRepositories`, system bwrap/socat, read-only own program [C1]. H: container isolation, six terminal backends [H2] | partial: off/workspace-write/read-only dial; bubblewrap verified on Linux, macOS sandbox-exec profile generated but not run on macOS; no network-domain proxy evidenced | `src/styx_harness/sandbox.py`; `tests/unit/test_checkpoints_sandbox.py`; `PARITY.md` partial row |
| [C+H] Checkpoints and rewind (files and conversation) | C: per-prompt checkpoint, `/rewind` restores code, conversation, or summary [C1][C4]. H: checkpoints and rollback of working directory [H2] | partial: shadow-git checkpoints, files-only restore; conversation rewind/summarize-from-here missing | `src/styx_harness/checkpoints.py`; `tests/unit/test_checkpoints_sandbox.py` |
| [C+H] Deterministic hooks that can deny | C: shell, HTTP, MCP, prompt, or subagent handlers on many lifecycle events [C2][C4]. H: plugin hooks and lifecycle behavior [H1][H2] | partial: Pre/PostToolUse, UserPromptSubmit, SessionStart/End, Stop, command handlers only; no HTTP/prompt/agent hook types, narrower event set | `src/styx_harness/hooks.py`; `tests/unit/test_settings_hooks.py` |
| [C] Managed/org settings and policy enforcement | C: server-managed settings IT can enforce fleet-wide [C4] | missing: user/project/local scopes with trust gating only | `src/styx_harness/settings.py` |
| [C] OpenTelemetry traces and usage observability | C: OTEL spans; 2.1.346 adds `OTEL_LOG_SYSTEM_PROMPTS`, error.type, tool names [C1] | missing: hash-chained SQLite event log and cost reporting exist, no OTEL export | `src/styx_harness/events/store.py`; `tests/unit/test_event_store.py` |
| [H] Terminal backends: local, Docker, SSH, serverless | H: six built-in backends incl. Modal, Daytona, Vercel Sandbox with hibernation [H2] | partial: local, Docker, SSH behind policy gates; Docker not live-verified; no serverless backends | `src/styx_harness/terminal_backends.py`; `PARITY.md` partial row |

## 3. Context, memory, skills

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] Instruction hierarchy (project/user/local files) | C: CLAUDE.md and AGENTS.md (v2.1.277+), nested discovery, imports [C2][C4]. H: SOUL.md identity plus workspace instructions [H2] | done: capped chain, trust-gated project/local, just-in-time subdirectory files | `src/styx_harness/instructions.py`; `tests/unit/test_context_engine.py` |
| [C+H] Auto-memory across sessions | C: per-repo auto memory, MEMORY.md index loads at start [C4]. H: bounded MEMORY.md/USER.md, nudges, Honcho user modeling [H2] | partial: bounded MEMORY.md 2,200 / USER.md 1,375 chars, frozen snapshot, inbox-gated; no external user-modeling provider | `src/styx_harness/memory/`; `tests/unit/test_stage4_learning.py` |
| [C+H] Compaction with re-injection | C: auto/manual compaction, instructions re-read from disk [C4]. H: prepared summary reused by `/compress` in v1.0.3 window [H1] | partial: prune then extractive summarize with re-injection; extractive, not model-written, no prepared-summary splice | `src/styx_harness/compaction.py`; `tests/unit/test_mcp_compaction.py` |
| [C+H] Context inspector | C: `/context` breakdown [C4]. H: context compression controls [H2] | done: `styx context` and `/context`, estimated tokens by category | `src/styx_harness/context_engine.py` |
| [C+H] Skills, progressive disclosure | C: SKILL.md, description at start, body on invocation, fork context [C2]. H: agentskills.io-compatible skills, bundled catalog [H2] | partial: metadata index, body on invocation, trust-gated project skills; no bundled skill catalog shipped | `src/styx_harness/skills.py`; `tests/unit/test_repomap_skills.py` |
| [C+H] Autonomous skill creation and self-improvement | C: skills are user/plugin authored; bundled skills orchestrate [C4]. H: creates skills after complex tasks, patches them in use [H2] | partial: reflection proposes skills through staged inbox approval only (deliberate non-parity); `/learn` distillation is deterministic, not model-written | `src/styx_harness/learning.py`; `PARITY.md` deliberate non-parity |
| [H] Curator aging, ledger, rollback for learned skills | H: skill self-improvement loop [H2] | done: 14d stale, 30d archived never deleted, append-only ledger, rollback by hash | `src/styx_harness/learning.py`; `tests/unit/test_stage4_learning.py` |
| [C+H] Session search and recall | C: session search incl. CJK fixes in 2.1.346 [C1]. H: FTS5 session search with LLM summarization [H2] | partial: FTS5 discovery/scroll/read/browse, no LLM summarization layer | `src/styx_harness/session_search.py` |
| [C+H] Output styles / personality | C: output styles set role, tone, format [C2]. H: `/personality` per profile [H2] | missing: instruction files can carry tone, no style/personality switcher evidenced | `STACK.md` avatar/identity partial row |


## 4. Subagents and workflows

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] Subagents: fresh context, profiles, summary return | C: Markdown subagents, preload skills, fork [C2][C4]. H: isolated subagents, Desktop provider/model/limits routing [H2] | done: delegate envelope, explore/plan/general plus profiles, permission intersection, depth/parallel/budget caps, cancellation, MCP inheritance | `src/styx_harness/delegation.py`; `tests/unit/test_stage3_delegation.py` |
| [C+H] Background sessions with supervisor view | C: agent view (`claude agents`, research preview), background sessions, respawn [C1][C4]. H: gateway-owned sessions, desktop subagent panels [H1] | partial: detached background sessions with heartbeat/stall detection and list/status/output/cancel; no peek/reply/attach supervisor UI | `src/styx_harness/background.py` |
| [C+H] Worktree isolation and merge-back | C: worktrees per session; 2.1.346 fixes shared-worktree deletion [C1]. H: worktrees, disk-full refusal in canary [H1] | done: git worktree at HEAD or labelled copy fallback, explicit merge-back with conflict refusal | `src/styx_harness/worktree.py` |
| [C+H] Scripted multi-agent workflows | C: dynamic workflows, script runs many subagents in background [C2][C4]. H: delegation plus cron and kanban-style orchestration [H2] | partial: recipes with deterministic DAG, sub-recipes, verifier retries; model does not author workflow scripts at runtime | `src/styx_harness/recipes.py`; `examples/recipe-fix-build.yaml` |
| [C] Agent teams and cross-session messaging | C: teammates message each other (experimental); cross-session messaging [C2][C4] | missing: children return summaries to parent only; no peer messaging between sessions | `src/styx_harness/delegation.py` (envelope return only) |
| [C+H] Session resume, fork, replay | C: resume, fork, teleport from cloud [C3][C4]. H: resume with replay decoders, session lineage [H1][H2] | partial: list/show/replay/resume from hash-chained event log; no fork, no cloud teleport | `src/styx_harness/sessions/manager.py`; `tests/unit/test_event_store.py` |
| [C] Advisor: stronger model consulted at key moments | C: experimental `/advisor` [C4] | missing: per-profile subagent models exist, no advisor consult pattern | `src/styx_harness/delegation.py` |
| [H] Trajectory export for evaluation/training | H: batch trajectory generation and compression [H2] | done: deterministic redacted JSONL export (`styx-trajectory/1`) | `src/styx_harness/learning.py`; `docs/user-guide.md` trajectory |

## 5. Surfaces: CLI, desktop, gateway

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] CLI as full-feature surface | C: CLI is most complete, Agent SDK CLI-only [C3]. H: CLI/TUI plus setup wizard and doctor [H2] | partial: broad CLI (run, repl, cron, gateway, recipes, profiles); no setup wizard, no doctor command | `src/styx_harness/cli.py`, `persistence_cli.py`; `docs/user-guide.md` CLI table |
| [C+H] Desktop app | C: Desktop with diff viewer, parallel sessions, app preview, computer use [C3]. H: Desktop for macOS/Windows/Linux, self-updating, Store app [H1] | partial: Electron IDE on same runtime, Monaco, xterm, approval cards; installer not built, no auto-update, no app preview pane evidenced | `desktop/`; `STACK.md` wrappers; `tests/unit/test_desktop.py` |
| [C+H] IDE extensions | C: VS Code and JetBrains extensions, inline diffs, selection context [C3]. H: ACP integration for VS Code/Zed/JetBrains [H2] | missing: desktop IDE only; editor extensions explicitly not planned | `PARITY.md` deliberate non-parity |
| [C+H] Web/cloud sessions that run while laptop is off | C: claude.ai/code cloud sessions, self-hosted runners [C1][C3]. H: Hermes Cloud, Docker image [H1] | hosted-only: no hosted runner; open equivalent is self-hosting the CLI/gateway on a VPS over SSH backend | `STACK.md` hosted rows; `src/styx_harness/terminal_backends.py` |
| [C] Mobile app and Remote Control of local sessions | C: iOS/Android app, Remote Control, Channels from Telegram/Discord [C3] | missing: Telegram gateway can drive sessions, but no mobile app or remote-control pairing for a running local session | `src/styx_harness/gateway.py` |
| [C+H] Messaging gateway breadth | C: Channels push events from Telegram/Discord/iMessage (research preview) [C3][C4]. H: Telegram, Discord, Slack, WhatsApp, Signal, Email and more from one gateway [H2] | partial: Telegram, Discord (Stage 10), Slack (Stage 11), Email (Stage 12), and Signal (Stage 13) done with allowlist pairing and in-chat exact approvals (Discord/Slack receive by REST polling, Email by IMAP UID polling, Signal by polling a local signal-cli-rest-api); WhatsApp seam only | `src/styx_harness/gateway.py`; `PARITY.md` partial row |
| [H] Isolated profiles | H: isolated profile homes, per-profile skills/memory/cron [H2] | done: isolated homes, clone excludes sessions/trust/allowlists/credentials | `src/styx_harness/profiles.py`; `tests/unit/test_stage5_persistence.py` |
| [H] OpenAI-compatible API server | H: API server plus REST cron management (README/docs) [H2] | missing: desktop session service is loopback-only with per-launch token, not a public API server | `src/styx_harness/desktop/server.py` |
| [C+H] Artifacts / shareable output pages | C: publish session output to private interactive URL [C2][C4]. H: desktop and gateway delivery of results [H1][H2] | partial: local HTML/Markdown artifacts in `.styx/artifacts`, browser-verifiable; no hosted share link | `src/styx_harness/stack.py`; `STACK.md` file hosting partial |

## 6. Browser and computer use

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] Browser automation with logged-in sessions | C: Chrome integration controls your browser with logged-in sessions [C3]. H: browser tools, cloud browser via Portal Tool Gateway [H2] | partial: real Chromium over CDP, snapshot refs, click/type/screenshot/console/tabs, per-origin approval; persistent profile but no credential vault | `src/styx_harness/tools/browser.py`; `tests/unit/test_stage7_computer_use.py`; `STACK.md` |
| [C+H] OS-level computer use beyond the browser | C: computer use on macOS with supported plan, CLI and Desktop [C3]. H: computer-use tooling and Bot Screen in desktop line [H1] | missing: browser only, no OS mouse/keyboard control | `STACK.md` planned row |
| [C+H] Long-running process control | C: background tasks, Monitor, commands over 10 minutes in print/SDK [C1]. H: terminal backends and gateway processes [H2] | done: process start/poll/write/list/kill, approved like bash | `src/styx_harness/tools/process_tool.py` |
| [C+H] Credential vault / saved-login fill | C: keychain-backed sign-in, MCP secret redaction in 2.1.346 [C1]. H: provider sign-in from Desktop, account management [H1] | missing: secrets from environment only, redacted in logs; no vault, no approval-gated fill | `STACK.md` next work item 1; `SECURITY.md` |

## 7. Voice and media

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] Voice dictation / speech-to-text | C: voice dictation incl. VS Code fixes in 2.1.346 [C1]. H: Gemini Transcribe 1 built in, mic/speaker selection, voice memo transcription [H1][H2] | missing: no STT; mic button deliberately not faked | `STACK.md` planned; `docs/rea/hermes-vs-styx-visual-delta.md` |
| [H] Live voice conversation and TTS replies | H: ElevenLabs Realtime, Grok, GPT-Live engines, voice-answered approvals, Gemini Live full-answer reading in canary [H1] | missing: no TTS, no live voice | `STACK.md` planned row |
| [C+H] Image generation | C: via connectors/MCP [C3]. H: FAL image generation through Portal Tool Gateway [H2] | missing: connector/MCP route only, no bundled generator | `STACK.md` planned row |
| [C+H] Vision input (screenshots, images in chat) | C: image context in sessions and artifacts [C2]. H: image/file attachments across gateway platforms [H2] | partial: browser screenshots saved to workspace; model vision input path not evidenced | `src/styx_harness/tools/browser.py` |

## 8. Connectors, MCP, plugins

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] MCP client, deferred schemas | C: MCP with tool search, names at start, schemas on demand [C2][C4]. H: MCP client, catalog install, OAuth login for servers [H2] | partial: stdio and streamable HTTP, deferred schemas, scopes, trust gating, health CLI; no catalog, no MCP OAuth flow | `src/styx_harness/mcp.py`; `tests/unit/test_mcp_compaction.py` |
| [H] MCP server mode (expose agent to other clients) | H: `hermes mcp serve` style exposure of messaging side [H2] | missing: client only | `src/styx_harness/mcp.py` |
| [C+H] Plugins bundling skills/hooks/agents/MCP | C: plugins bundle skills, hooks, subagents, MCP; namespaced skills [C2]. H: plugin catalog, auto-update, hot-reload of platform adapters in v1.0.3 window [H1] | partial: checksum-pinned subprocess plugins, hook-command and JSON-RPC tiers, exact approval; no bundle format for skills/agents, no auto-update or hot-reload | `src/styx_harness/plugins.py` |
| [C+H] Marketplace / catalog distribution | C: plugin marketplaces, official marketplace [C1][C2]. H: Skills Hub and plugin catalog with security scan [H2] | missing: deliberate deferral; no hub, no catalog, no install-by-slug | `PARITY.md` deliberate non-parity |
| [C+H] First-party connectors with OAuth | C: claude.ai connectors appear in `/mcp`, org provisioning [C3][C4]. H: Portal Tool Gateway bundles search, image, TTS, cloud browser [H2] | partial: operator-defined connector manifests with env secrets and exact approval; no bundled accounts or OAuth | `src/styx_harness/stack.py`; `STACK.md` connectors |
| [C] Channels: external events pushed into a running session | C: MCP channel servers, Telegram/Discord/iMessage preview [C3][C4] | partial: gateway starts sessions from messages; no push-into-running-session channel | `src/styx_harness/gateway.py` |

## 9. Automation and cron

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] Durable scheduled jobs | C: scheduled tasks in CLI, Desktop, or cloud [C3][C4]. H: built-in cron, natural language, delivery to any platform [H2] | partial: durable cron with daemon/tick, idempotent fires, unattended denials recorded, file/log/gateway delivery; cron expressions only, no natural-language creation | `src/styx_harness/cronjobs.py`; `tests/unit/test_stage5_persistence.py` |
| [C] Cloud routines that run with computer off | C: cloud scheduled tasks / routines [C3][C4] | hosted-only: local daemon or external tick only | `docs/user-guide.md` Cron |
| [C+H] Loop / monitor: self-paced recurring checks in session | C: `/loop` self-paced, Monitor for subagents [C1][C4]. H: goals re-check blockers and resume [H1] | missing: cron covers schedules; no in-session loop/monitor primitive evidenced | `src/styx_harness/cronjobs.py` |
| [C] CI/CD integrations and automated PR review | C: GitHub Actions, GitLab CI, Code Review on every PR [C3] | partial: headless `styx run` is scriptable in CI; no shipped Actions/GitLab integration or PR review product | `docs/user-guide.md` headless run; `.github/workflows/ci.yml` is Styx's own CI |

## 10. Distribution and install

| Feature | Competitor status + evidence | Styx | Evidence pointer |
|---|---|---|---|
| [C+H] One-command install, published package | C: native installer and npm, install-script error guidance in 2.1.346 [C1]. H: curl/PowerShell one-liners, native Windows, Termux APT repo [H2] | partial: npm tarball works (Node wrapper plus Python 3.10+), but `styx-harness` is not published; no one-liner installer | `bin/styx.js`; `docs/release.md`; `PARITY.md` npm release |
| [C+H] Auto-update | C: self-updating CLI/Desktop channels [C3]. H: `hermes update`, desktop self-update, Store updates, gateway drain on update [H1] | missing: no update command or in-app updater | `docs/release.md` (manual publish steps only) |
| [C+H] Signed desktop installers for macOS/Windows/Linux | C: Desktop for macOS and Windows [C3]. H: DMG/ZIP, Windows installers x64/arm64, Linux AppImages, Microsoft Store [H1] | partial: electron-builder pack scripts and NSIS config exist; installer not built, Windows binary not claimed until built and smoke-tested | `desktop/package.json`; `PARITY.md` Stage 6 |
| [H] Docker image | H: `nousresearch/hermes-agent:stable` and `:latest` [H1] | missing: Docker is a terminal backend target, no published Styx image | `src/styx_harness/terminal_backends.py` |
| [C+H] Onboarding: setup wizard, doctor, migration import | C: login flows, `/config`, managed setup in Desktop [C1][C3]. H: `hermes setup`, `hermes doctor`, migration from other agents [H2] | missing: offline demo and docs exist; no wizard, doctor, or import-from-Claude/Hermes path | `README.md` demo; `docs/user-guide.md` |
| [C+H] Provider subscription sign-in (no API key collection) | C: claude.ai subscription login across surfaces [C3]. H: Nous Portal OAuth bundles models and Tool Gateway [H2] | hosted-only: Styx reads keys from environment; no subscription account system | `README.md` provider keys; `STACK.md` OAuth partial |


Why this differs from `PARITY.md` (46 rows, 42 done, 4 partial): that
map counted core CLI capabilities. This audit counts the full product
surface both competitors ship in December 2026, including voice,
marketplaces, IDE extensions, installers, and hosted services, and it
splits several former "done" rows where the competitor has since moved
(auto mode, LSP, dynamic workflows, gateway breadth). Both counts are
true at their stated scope; do not merge them.

## Ranked gaps by user impact

Feasibility assumes the current architecture: stdlib-only Python core,
Node npm wrapper, Electron desktop, exact-approval policy engine.
"High" means buildable inside that frame; "low" means it needs a
hosted service, a signing/distribution pipeline, or a policy decision
from Darren first.

1. **Not published, no one-command install, no auto-update.**
   Both competitors install in one command and self-update [C1][H1][H2];
   Styx is an unpublished tarball requiring Node plus Python 3.10+.
   Every other gap is moot for a user who cannot install it.
   Feasibility: high for npm publish (tarball and release steps exist
   in `docs/release.md`, blocked on maintainer token and explicit
   word); medium for signed desktop installers and auto-update.
2. **No full-screen TUI.** Both competitors lead with a real terminal
   interface: multiline editing, autocomplete, interrupt-and-redirect
   [C4][H2]. Styx's line REPL is the daily-driver surface and the most
   visible parity break. Feasibility: medium; a TUI in stdlib Python
   (curses) is doable but is the largest single UI build on this list.
3. **Gateway breadth: Telegram + Discord, WhatsApp seam.** Hermes
   lives on Telegram/Discord/Slack/WhatsApp/Signal/Email from one
   process [H2]; Claude Channels push Telegram/Discord events into
   sessions [C3]. Discord landed in Stage 10 (REST polling, not a
   gateway websocket); Styx users on Slack/WhatsApp/Signal/Email
   still get nothing. Feasibility: medium per adapter (Slack is
   HTTP-friendly; WhatsApp needs Meta business credentials or a
   protocol stack, per `PARITY.md`).
4. **No voice at all.** Hermes v1.0.3 ships built-in STT, live voice
   engines, and voice-answered approvals [H1]; Claude has dictation
   [C1]. Styx has no STT/TTS. Feasibility: medium; pluggable provider
   design already listed in `STACK.md`, needs provider keys and audio
   plumbing per surface.
5. **No auto mode (classifier-reviewed approvals).** Claude's default
   starting mode since v2.1.283 removes routine prompts while a
   classifier blocks escalation [C4]. Styx trusted mode is coarser:
   risk-class auto-approve or exact prompt, nothing between.
   Feasibility: medium-high; a second-model review call inside the
   existing policy engine, with exact approvals as fallback. Safety
   design needs care so the classifier cannot widen the hard floor.
6. **No IDE extension (VS Code/JetBrains/ACP).** Both competitors meet
   users inside their editor [C3][H2]; Styx asks them to switch to its
   desktop IDE. Feasibility: medium; ACP or a thin VS Code extension
   over the existing session service is the cheapest route.
7. **No marketplace/catalog for skills and plugins.** Claude
   marketplaces and Hermes Skills Hub/plugin catalog make extension a
   one-command install with scanning [C2][H2]. Styx plugins are
   checksum-pinned but hand-installed. Feasibility: medium; catalog
   format plus install command is easy, curation and trust policy are
   the real work. Deliberately deferred in `PARITY.md`; revisit only
   after publish (gap 1).
8. **No code intelligence (LSP).** Claude gets symbol navigation and
   live type errors [C2]; Styx grep/repo-map is slower and noisier on
   large typed codebases. Feasibility: medium; an LSP client over
   stdio fits the stdlib frame, per-language server management is the
   cost.
9. **No OS-level computer use, no credential vault.** Claude controls
   macOS apps [C3]; Hermes desktop manages provider sign-ins [H1].
   Styx browser use stops at the browser and cannot fill saved logins.
   Feasibility: vault medium (OS keychain, approval-gated fill,
   already `STACK.md` next item 1); OS control low-medium per platform.
10. **Thinner observability and org controls.** Claude ships OTEL
    traces and managed settings [C1][C4]; Hermes ships doctor/setup
    and migration import [H2]. Styx has an excellent local event log
    but no OTEL export, no managed policy, no doctor/wizard.
    Feasibility: high for OTEL export from the event log and a
    `styx doctor`; low priority until there are fleet users.

Just below the cut: dynamic workflow scripts authored by the model,
agent teams/cross-session messaging, conversation rewind, model-written
compaction and `/learn`, notebook/vision input, MCP server mode and
MCP OAuth, natural-language cron creation, Docker image, output
styles/personality. Hosted-only rows (cloud sessions, cloud routines,
subscription sign-in, Hermes Cloud/Portal) are not ranked: closing
them means running a service, which is a business decision, not an
engineering gap.

## Measured vs inferred

Measured (directly observed in primary sources or this repo):
competitor versions and dates [C1][H1]; the v1.0.4-already-shipped
discrepancy [H1]; Claude 2.1.346 sandbox/OTEL/plugin changes [C1];
Hermes v1.0.3 window contents (voice engines, prepared compaction,
goal self-resume, plugin hot-reload) [H1]; Styx version, commit, tool
list, test-file inventory, and every Styx status pointer above.

Inferred (judgment, not measurement): row granularity and therefore
the scorecard counts; that "partial" rows would feel partial to a
daily user (no competitor product was run hands-on for this audit);
feasibility ratings; and the impact ranking, which weights a
single-user local-first harness over team/fleet use. Where a
competitor feature is documented but plan-gated or in research
preview (Claude agent view, Channels, agent teams, computer use),
the row says so; those rows may overstate what a typical user gets.

Not verified: competitor behavior beyond official docs/releases;
Styx test suite re-run; macOS/Windows behavior of Styx sandbox and
desktop packaging; any Hermes change after the 13 Dec canary or
Claude Code change after 2.1.346.

## Sources

- [C1] Claude Code v2.1.346 release, Anthropic GitHub:
  https://github.com/anthropics/claude-code/releases/tag/v2.1.346
- [C2] Extend Claude Code, official docs (updated 11 Dec 2026):
  https://code.claude.com/docs/en/features-overview
- [C3] Platforms and integrations, official docs (updated 10 Dec 2026):
  https://code.claude.com/docs/en/platforms
- [C4] Glossary, official docs:
  https://code.claude.com/docs/en/glossary
- [H1] Hermes Agent releases, NousResearch GitHub (v1.0.3, 12 Dec 2026;
  canary 13 Dec 2026; v1.0.4 noted):
  https://github.com/NousResearch/hermes-agent/releases
- [H2] Hermes Agent README, NousResearch GitHub:
  https://github.com/nousresearch/hermes-agent/
  Full docs: https://hermes-agent.nousresearch.com/docs/

## Addendum 2026-12-15: Stage 9 fixes and benchmark

Landed after this audit, in the same program run (0.4.0):
credential vault with approval-gated browser fill (gap 9 half
closed), sandbox credential hiding, crash-resumable subagents
and background tasks, and a voice seam (gap 4 now partial: no
live voice, operator-configured TTS/STT commands only). Rows
above describe the pre-Stage-9 state; counts are unchanged
until the next audit pass re-tags them.

Benchmark reality check (bench/RESULTS.md, one run per cell,
model cbai/deepseek-v4.1-flash via local 9Router; Codex OAuth
route dead with upstream 401): Styx passed 11 of 12 cells
(browser cell failed: no Chromium on the VM), Claude Code
2.1.346 passed 12 of 12 and was fastest in most, Hermes 1.0.3
passed 6, timed out on 5 after doing the work, and has no plan
mode. Styx is competitive on core tasks and token overhead
(4,022 trivial-prompt tokens vs Claude 4,405, Hermes 9,592)
but slower than Claude Code on dev-server and delegation
cells, and its streaming mode stalls on this route. Same level
is not yet proven; the ranked gaps above are the path.

## Addendum 2026-12-15: Stage 10 Discord gateway

Landed in the 15 Dec 2026 parity run (0.5.0): Discord gateway
adapter (ranked gap 3, first half). `styx gateway discord
run|status|pair`, token from `STYX_DISCORD_TOKEN`, polled
channels from `STYX_DISCORD_CHANNELS`, same allowlist pairing
and hash-bound in-chat exact approvals as Telegram, cron
delivery to `discord:<channel_id>`. Honest limits: receiving
polls the REST API instead of holding a gateway websocket, so
latency is bounded by the poll interval and the bot needs
Discord's Message Content intent; first poll per channel seeds
the cursor and never replays history. Verified against a stub
Discord REST server (7 new tests); no live Discord bot token
was available on the VM, so no live-channel claim is made.
Gateway row stays partial (Slack/Signal/Email missing, WhatsApp
seam only); scorecard counts unchanged.

Version watch this run: Claude Code 2.1.346 still latest stable
(GitHub releases API, 15 Dec 2026); Hermes moved to v1.0.4
(14 Dec 2026) plus canary.20261214T150348Z-v1.0.4, baseline
updated above.

## Addendum 2026-12-15: Stage 11 Slack gateway

Landed in the 15 Dec 2026 parity run (0.6.0): Slack gateway
adapter (ranked gap 3, continued). `styx gateway slack
run|status|pair`, token from `STYX_SLACK_TOKEN`, polled
channels from `STYX_SLACK_CHANNELS`, same allowlist pairing
and hash-bound in-chat exact approvals as Telegram and
Discord, cron delivery to `slack:<channel_id>`. Honest
limits: receiving polls `conversations.history` instead of
holding a Socket Mode or Events API connection, so latency
is bounded by the poll interval and thread replies are not
polled; first poll per channel seeds the cursor and never
replays history. Verified against a stub Slack Web API
server (13 new tests, full suite 423 tests green locally);
no live Slack workspace token was available on the VM, so
no live-workspace claim is made. Gateway row stays partial
(Signal/Email missing, WhatsApp seam only); scorecard
counts unchanged.

Version watch this run: Claude Code moved to 2.1.347
(14 Dec 2026, GitHub releases API; notes add /eval-builder
beta, auto-mode blocked-action prompt, rm home/disk refusal,
MCP skills/tasks beta surfaces — no row status changes,
auto mode and MCP rows already partial); Hermes still
v1.0.4 plus canary.20261214T150348Z-v1.0.4. Baseline updated
above.

Benchmark this run (bench/RESULTS.md Stage 11 rerun): local
cells only. Route probes against local 9Router: Codex OAuth
model `cx/gpt-6-luna` still 503 (dead), combos 503/timeout,
and fallback `cbai/deepseek-v4.1-flash` timed out at 75s on
both OpenAI and Anthropic shapes, so model cells were not
rerun and no model movement is claimed.

## Addendum 2026-12-15: Stage 12 Email gateway

Landed in the 15 Dec 2026 parity run (0.7.0): Email gateway
adapter (ranked gap 3, continued). `styx gateway email
run|status|pair`, credentials from `STYX_EMAIL_ADDRESS`,
`STYX_EMAIL_PASSWORD`, `STYX_EMAIL_IMAP_HOST`,
`STYX_EMAIL_SMTP_HOST`, same allowlist pairing and
hash-bound exact approvals as Telegram, Discord, and Slack,
cron delivery to `email:<address>`. Honest limits: receiving
polls one mailbox by IMAP UID instead of holding an IDLE
connection, so latency is bounded by the poll interval;
identity is the sender address, which can be spoofed where
the receiving provider does not enforce SPF/DKIM/DMARC
(dedicated mailbox on an enforcing provider is the
documented setup; DMARC-failed and auto-submitted mail is
dropped). Verified against stub IMAP/SMTP objects (13 new
tests); no live mailbox credentials were available on the
VM, so no live-mailbox claim is made. Gateway row stays
partial (Signal missing, WhatsApp seam only); scorecard
counts unchanged.

Version watch this run: Claude Code still 2.1.347
(14 Dec 2026, latest stable) and Hermes still v1.0.4 plus
canary.20261214T150348Z-v1.0.4; no baseline movement.

Benchmark this run (bench/RESULTS.md Stage 12 rerun): local
cells only. Route probes against local 9Router: Codex OAuth
model `cx/gpt-6-luna` still 503 (dead, upstream 401),
combos 503/timeout, and fallback
`cbai/deepseek-v4.1-flash` answered again (200, 47.18s
OpenAI shape, 2.15s Anthropic shape) after timing out in
Stage 11. Model cells were not rerun: the gateway change
does not touch the model loop.

## Addendum 2026-12-15: Stage 13 Signal gateway

Landed in the 15 Dec 2026 parity run (0.8.0): Signal gateway
adapter (ranked gap 3, last named adapter). `styx gateway
signal run|status|pair`, number from `STYX_SIGNAL_NUMBER`,
API base from `STYX_SIGNAL_API_BASE` (default
http://127.0.0.1:8080), same allowlist pairing and
hash-bound exact approvals as Telegram, Discord, Slack, and
Email, cron delivery to `signal:<recipient>`. Honest
limits: receiving polls a signal-cli-rest-api instance the
operator runs and registers themselves (Styx bundles no
Signal registration and holds no Signal credentials),
latency is bounded by the poll interval, text only (no
attachments or reactions), dedup is in-memory. Verified
against a stub signal-cli-rest-api server (14 new tests,
full suite 450 tests green locally); no live Signal number
was available on the VM, so no live-Signal claim is made.
Gateway row stays partial (WhatsApp seam only); scorecard
counts unchanged.

Version watch this run: Claude Code still 2.1.347 latest
stable (GitHub releases API, 15 Dec 2026); Hermes stable
still v1.0.4, canary moved to
canary.20261215T065603Z-v1.0.4 (15 Dec 2026; provider
failure-class naming, catalog companion, composer voice
fixes; no row status changes). Baseline canary updated
above.

Benchmark this run (bench/RESULTS.md Stage 13 rerun): local
cells only. Route probes against local 9Router: Codex OAuth
model `cx/gpt-6-luna` still 503 (dead), combos 503/timeout,
fallback `cbai/deepseek-v4.1-flash` timed out at 75s on
both shapes, so model cells were not rerun and no model
movement is claimed.

## Addendum 2026-12-15: Stage 14 auto mode

Landed in the 15 Dec 2026 parity run (0.9.0): auto mode
(ranked gap 5). `--permission-mode auto` sends low/medium exact
approvals to a classifier model (`policy/auto_review.py`,
`--auto-classifier-model` on the same route, default the
session model) that may approve that one exact action or
escalate to the human prompt. The hard floor is unchanged:
prohibited commands, outside-workspace paths, and rule denies
are decided before review; high risk, rule asks, credential
fills, voice, and other force-approval actions never reach the
reviewer; malformed verdicts, errors, and timeouts escalate;
review stops after 3 consecutive escalations. The auto-mode
row above moves from missing to partial (Styx auto is opt-in,
not the default starting mode, and high risk always asks);
scorecard counts unchanged until the next audit re-tags rows.
Also fixed: untrusted project settings could select a
permission mode and pre-approve risk classes; those keys are
now dropped from untrusted scopes. Verified by 15 new tests
(full suite 465 green locally).

Version watch this run: Claude Code still 2.1.347 latest
stable and Hermes still v1.0.4 plus
canary.20261215T065603Z-v1.0.4 (GitHub releases API, 15 Dec
2026); no baseline movement.

Benchmark this run (bench/RESULTS.md Stage 14 rerun): local
cells plus route probes and an auto-mode smoke. Codex OAuth
model `cx/gpt-6-luna` still 503 (dead); fallback
`cbai/deepseek-v4.1-flash` answered tiny probes (200, 47.11s
OpenAI shape, 1.9s Anthropic shape) but full-prompt latency
exceeded the 60s provider timeout in three auto-mode smokes,
so no real-model auto-approval is claimed; one smoke reached
review and escalated on reviewer timeout as designed.

## Addendum 2026-12-16: Stage 15 doctor

Landed in the 16 Dec 2026 parity run (0.10.0): `styx doctor
[--json]` (ranked gap 10, doctor half; onboarding row moves
from missing to partial — doctor exists, setup wizard and
migration import still do not). Read-only health checks with
fix hints and exit 1 on any fail: Python version, workspace,
styx home/data writability (creates nothing), settings JSON
validity per scope, workspace trust, provider route and key
env presence (names only, never values), event DB integrity
and hash-chain verification, sandbox backend availability
(fail only when sandbox is required), browser, git, gateway
env presence per platform, voice configuration, memory caps,
MCP config shape. Each check is isolated; an exception
becomes a fail entry, never a crash. Honest limits: no
network probes (browser CDP reachability stays with `styx
browser check`), sandbox presence is a PATH lookup, not a
probe run. Verified by 11 new tests (full suite 476 green
locally), including a sentinel-secret absence check over
human and JSON output.

Version watch this run: Claude Code still 2.1.347 latest
stable and Hermes still v1.0.4 plus
canary.20261215T065603Z-v1.0.4 (GitHub releases API, 16 Dec
2026); no baseline movement.

Benchmark this run (bench/RESULTS.md Stage 15 rerun): local
cells only. Codex OAuth model `cx/gpt-6-luna` still 503
(dead); fallback `cbai/deepseek-v4.1-flash` timed out on the
OpenAI shape (75s) and answered the Anthropic shape (200,
47.21s). Model cells not rerun; doctor does not touch the
model loop. Startup cell passed but was VM-load-inflated
and is recorded as not comparable.

## Addendum 2026-12-16: Stage 16 WhatsApp gateway

Landed in the 16 Dec 2026 parity run (0.11.0): WhatsApp
gateway adapter (ranked gap 3, last adapter; gateway breadth
now Telegram, Discord, Slack, Email, Signal, WhatsApp).
Official Meta Cloud API only: `styx gateway whatsapp
run|status|pair`, four STYX_WHATSAPP_* environment values,
Graph text send with 4096-char chunking and a plain-HTTP
token refusal off loopback, signed webhook receive
(verification handshake, X-Hub-Signature-256 HMAC in
constant time, ack-first, message-id dedupe), same pairing
and hash-bound exact approvals, cron `whatsapp:<number>`
delivery, doctor env names. Honest limits: operator's Meta
app/business account and public HTTPS webhook URL (tunnel or
reverse proxy in front of loopback 127.0.0.1:18767);
free-form text only inside Meta's 24-hour customer service
window, templates not implemented; personal numbers cannot
be driven. Gateway row stays partial (Discord/Slack polling,
no WhatsApp templates); scorecard counts unchanged until the
next audit re-tags rows. Verified by 11 new tests (full
suite 487 green locally), stub Graph server and real
loopback webhook, secret sentinels absent from status and
errors. No live Meta account claim.

Version watch this run: Claude Code moved to 2.1.348
(released 15 Dec 2026, GitHub releases API; no row status
change); Hermes still v1.0.4 plus
canary.20261215T065603Z-v1.0.4.

Benchmark this run (bench/RESULTS.md Stage 16 rerun): local
cells only, startup pass 0.202s median and capability_probes
pass now reporting gateway_whatsapp: true. The 9Router
tunnel was down (connection refused on 127.0.0.1:20128, all
route probes instant None including cx/gpt-6-luna), so model
cells were unrunnable and no model movement is claimed; the
WhatsApp change does not touch the model loop.

## Addendum 2026-12-16: Stage 17 ACP server

Landed in the 16 Dec 2026 parity run (0.12.0): ACP (Agent
Client Protocol) server (ranked gap 6, IDE integration).
`styx acp` speaks newline-delimited JSON-RPC 2.0 over stdio
for ACP clients (Zed, VS Code, JetBrains): initialize,
session/new with cwd validation, session/prompt on a worker
thread with agent_message_chunk streaming updates,
session/cancel, and exact approvals bridged to the client
via session/request_permission (allow_once/reject_once,
fail-closed on timeout/error/malformed). Honest limits: no
loadSession, text prompts only (no image/audio/embedded
context), client-supplied mcpServers accepted but not wired,
each prompt is a fresh task (no conversation carry-over
between prompts yet), protocol-shape verified only — no
live-editor claim. IDE-extensions row moves from missing to
partial; scorecard counts unchanged until the next audit
re-tags rows. Verified by 17 new tests (full suite 504
green locally), including allow/reject/cancelled permission
outcomes against a real write in ask mode and a subprocess
smoke asserting stdout is pure JSON-RPC.

Version watch this run: Claude Code still 2.1.348 latest
stable and Hermes still v1.0.4 plus
canary.20261215T065603Z-v1.0.4 (GitHub releases API, 16 Dec
2026); no baseline movement.

Benchmark this run (bench/RESULTS.md Stage 17 rerun): local
cells only. 9Router was down on arrival and restarted from
~/workspace/9router-local/start-local.sh; route probes then
showed GET /v1/models 200, Codex OAuth model cx/gpt-6-luna
still 503 (upstream 401, dead), combos 503/timeout, and
fallback cbai/deepseek-v4.1-flash timed out at 75s on both
shapes, so model cells were unrunnable and no model
movement is claimed; the ACP change does not touch the
model loop.

## Addendum 2026-12-16: Stage 18 LSP code intelligence

Landed in the 16 Dec 2026 parity run (0.13.0): LSP client
(ranked gap 8). `lsp` agent tool plus `styx lsp
status|diagnostics|symbols|definition|references|hover`
against an operator-installed server (pyright/pylsp,
typescript-language-server, gopls, rust-analyzer, clangd;
env override per language). Read-only operations only, so it
stays in the read-only approval class and plan mode. Honest
limits: no bundled/downloaded server, one short-lived server
process per query, no rename/formatting/code actions, no
live-server claim on this VM (none installed; verified
against a fake LSP server in tests). LSP row moves from
missing to partial; scorecard counts unchanged until the
next audit re-tags rows. Remaining ranked gaps: publish
(blocked on Darren token+word), full-screen TUI,
marketplace/catalog, OS computer use, OTEL export, live
voice.

## Addendum 2026-12-16: Stage 19 terminal UX

Landed 0.14.0: banner, ❯ prompt, streaming ⏺ text, tool
cards, colored diffs, approval card, slash palette with Tab
completion, readline history, multiline continuation,
Ctrl-C interrupt, dim status line. Line-based, not
full-screen curses; no mouse/ghost autocomplete/steering
queue. Interactive-terminal row stays partial, closer.
Evidence: evidence/tui-repl-0.14.0.png (rendered from real
REPL output shape), evidence/cli-0.13.0.png.

## Addendum 2026-12-16: Stages 20-24 recap, Stage 25 rewind

Stages 20-24 landed between addenda (see CHANGELOG): 0.15.0
full-screen curses TUI, marketplace catalog, OS computer use,
OTEL export, live voice; 0.16.0 accept-edits/dont-ask modes,
notebook reading, output styles, session fork, MCP server mode,
setup/update check, Dockerfile; 0.17.0-0.19.0 CLI redesign and
layout iteration (two-column welcome, bordered composer,
markdown/diff/tool polish) plus `styx connect router`. Rows for
TUI, marketplace, OS computer use, OTEL, voice, permission
modes, notebook, output styles, fork, and MCP server move from
missing/partial toward partial/done; scorecard counts above are
stale until the next full re-tag audit and are not restated here.

Stage 25 (0.20.0): conversation + code rewind. `/rewind` is a
numbered picker; `/rewind <n|id> [both|code|conversation|summary]`
restores files and/or truncates conversation to the checkpoint's
recorded message point, summary replacing the tail with a
deterministic extractive summary. Points are recorded per
checkpoint in the session and pruned when stale (after rewind or
compaction, conversation mode refuses rather than truncating at
a stale index); checkpoints without a point (older/other session)
refuse conversation mode, code-only still works. Before-batch
points normalize to before the assistant tool turn. Checkpoint
row moves partial toward done; remaining: points are same-session
(or resumed-session) only, picker is line-based in both REPL and
fullscreen scrollback, no desktop rewind-to-message yet.
Evidence: evidence/rewind-0.20.0.png (rendered from real REPL
output, personally inspected), tests/unit/test_rewind.py
(10 tests), live REPL smoke: write, picker, `/rewind 3 both`
removed the file and dropped 3 messages.

Looks deltas recorded this run (not yet closed, ranked):
fullscreen TUI grammar differs from the line REPL screenshot
evidence (unboxed editor, permanent header hints, uncolored
banner in scrollback); composer has no placeholder or
mode affordance; duplicated `? for shortcuts`; busy status
lacks elapsed/tokens/interrupt hint; slash palette detached
from composer; amber used for every emphasis level. Fixed this
run: blank checkpoint id, raw JSON tool-result dump.

Version watch: Claude Code still 2.1.348 latest stable (GitHub
releases API, 16 Dec 2026). Hermes moved to v1.0.5 (16 Dec 2026,
358 PRs since v1.0.4; desktop reply-visibility, plugin skill-edit
exclusion, named SSH machines/`hermes machines`, Codex quota
reset times, new media models, catalog entries; no row status
change claimed without a re-tag audit). Baseline above updates
to Hermes v1.0.5 on next audit. npm `styx-harness` latest is
still 0.14.0; 0.19.0/0.20.0 are not published (Darren's staged
approval/security-key gate, not this run).

Benchmark this run (bench/RESULTS.md Stage 25 rerun): local
cells only. 9Router was down on arrival, restarted from
~/workspace/9router-local/start-local.sh; Codex OAuth model
cx/gpt-6-luna 503 (dead), fallback cbai/deepseek-v4.1-flash
timed out at 75s, so model cells unrunnable, no model movement
claimed. CI on 0.19.0 was red only on windows-latest python
3.12: delegation budget test wall bound 39.78s vs 20s with all
semantic assertions passing (runner stall, not budget failure);
bound removed in 0.20.0.

## Addendum 2026-12-17: Stage 26 full-screen TUI grammar

Landed in the 17 Dec 2026 parity run (0.21.0): closes the
looks deltas recorded at Stage 25. Full-screen frame is now
scrollback, slash palette attached to the composer top rule,
boxed composer (placeholder, permission-mode chip in the
bottom rule, amber only for plan/trusted/accept-edits/
dont-ask), one status row; the permanent header row and its
hints are gone (identity in banner + terminal title). Busy
status shows spinner, elapsed, ctrl+c interrupt, and tokens
when known, animated by a ticker thread while a turn runs.
"? for shortcuts" appears exactly once. Welcome banner keeps
per-part colors in the scrollback via styled segment rows.
Amber reserved for brand/prompt/spinner/selection; palette
selection amber-on-black, inline code a quiet chip. Modals
render inside the composer box. Interactive-terminal row
stays partial: no ghost-text autocomplete, no mid-turn
steering queue, full-screen opt-in and unavailable on
Windows. Evidence: evidence/tui-grammar-0.21.0.png (three
states rendered from real frame segments, personally
inspected; evidence font lacks the braille spinner glyph,
drawn with a fallback font), 4 new tests in
tests/unit/test_tui_fullscreen.py. Neither competitor is
installed on the VM, so no live side-by-side reference
screenshot was possible this run; grammar follows the
documented Claude Code / Hermes layout from earlier audits.

Version watch this run: Claude Code still 2.1.348 latest
stable and Hermes still v1.0.5 (GitHub releases API, 17 Dec
2026; unauthenticated API was rate-limited, checked via
authenticated gh api); no baseline movement. CI on Stage 25
HEAD was green on ubuntu/macos/windows (run 49815348342).
npm `styx-harness` latest is still 0.14.0; publishing stays
behind Darren's staged approval/security-key gate.

Benchmark this run (bench/RESULTS.md Stage 26 rerun): local
cells only. 9Router down on arrival, restarted; Codex OAuth
model cx/gpt-6-luna 503 (dead, upstream 401), fallback
cbai/deepseek-v4.1-flash timed out at 75s twice, so model
cells unrunnable, no model movement claimed. Startup median
0.237s, capability probes 19/19.

Remaining ranked gaps: publish/auto-update (Darren gate),
desktop rewind-to-message and desktop looks pass, agent
teams/cross-session messaging, advisor consult, dynamic
workflow scripts, natural-language cron, model-written
compaction, ghost-text autocomplete and steering queue in
the TUI, scorecard re-tag audit (counts above are stale).

## Addendum 2026-12-17: Stage 27 mid-turn steering queue

Landed in the 17 Dec 2026 parity run (0.22.0): mid-turn
steering, closing the steering half of the Stage 26
remaining list. Full-screen TUI composer stays editable
while a turn runs; Enter queues the text (slash text queues
as plain text, palette suppressed while busy), scrollback
shows a dim `queued: ...` line, busy status shows
`· N queued` and re-syncs as steers deliver. Runtime
`steer()` is thread-safe (cap 20, empty rejected), drains
FIFO as user messages at the next turn boundary after
compaction, and a steer pending at a final answer continues
the loop instead of finishing. Esc/Ctrl-C interrupt the
turn with the composer draft kept; cancellation now resets
per run so an interrupted REPL turn cannot poison the next.
Undelivered steers return in the result as `pending_steers`
and are prefilled into the composer (line REPL prints them),
never silently dropped. Approval/ask modals keep exclusive
key ownership: the busy key reader pauses before the card
shows and resumes after. Interactive-terminal and
streaming/steer rows stay partial: steering is full-screen
only (line REPL has no mid-turn input, desktop/ACP do not
expose it), no ghost-text autocomplete, full-screen opt-in
and unavailable on Windows. Evidence:
evidence/tui-steering-0.22.0.png (busy frame from real
segments, personally inspected; evidence font lacks the
spinner/assistant glyphs), 12 new tests in
tests/unit/test_steering.py (app, session-thread, and
runtime levels; real-terminal key timing not verified).
Coordinator re-ran: targeted 48 tests OK; full suite 666
tests with 1 failure, the pre-existing load-sensitive
test_otel collector test (proven on clean tree by the
implementing lane; module passes standalone 20/20, and CI
was green on ubuntu/windows for 0.21.0).

Version watch this run: Claude Code moved to 2.1.349
(16 Dec 2026, GitHub releases API; MCP event subscriptions
beta, Claude Platform plugin, MCP/connector sign-in prompt,
fixes; no row status change). Hermes still v1.0.5 (16 Dec
2026). Baseline header above updates on next re-tag audit.
CI on Stage 26 HEAD: ubuntu/windows green on both Pythons;
both macOS jobs failed twice without acquiring a runner
(GitHub capacity, not code), so macOS proof for 0.21.0 is
still outstanding and rides on the 0.22.0 push. npm
`styx-harness` latest is still 0.14.0; publishing stays
behind Darren's staged approval/security-key gate.

Benchmark this run (bench/RESULTS.md Stage 27 rerun): local
cells only. 9Router down on arrival, restarted; Codex OAuth
model cx/gpt-6-luna 503 (dead), fallback
cbai/deepseek-v4.1-flash timed out at 75s on the OpenAI
shape and answered the Anthropic shape in 40.09s, so model
cells were not rerun and no model movement is claimed.
Startup median 0.214s, capability probes 19/19.

Remaining ranked gaps: publish/auto-update (Darren gate),
desktop rewind-to-message and desktop looks pass, agent
teams/cross-session messaging, advisor consult, dynamic
workflow scripts, natural-language cron, model-written
compaction, ghost-text autocomplete, scorecard re-tag audit
(counts above are stale).
