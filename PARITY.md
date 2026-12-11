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

## Claude Code CLI capabilities

| Capability | Styx stage | Status |
|---|---|---|
| Interactive terminal session (REPL/TUI) | 0 basic run, 1 full REPL | run + interactive approvals done; REPL pending |
| Streaming output | 0 | done |
| Native tool use: read, edit exact-replace, write, glob, grep, bash | 0 | done |
| Parallel tool calls | 0 | done (read batches) |
| Permission modes and exact approval prompts | 0 ask/observe/trusted, 1 rules | partial |
| Permission rules deny over ask over allow, with specifiers | 1 | pending |
| Sandbox separate from approvals | 1 | pending |
| Slash commands | 1 core set, grows per stage | pending |
| Sessions, resume, continue | 0 event log + replay, 1 resume UX | partial |
| Headless/print mode, scriptable | 0 run, 3 schema-typed output | partial |
| Model selection and switching | 0 provider/model flags, 2 roles | partial |
| Subagents (Markdown definitions, fresh context, summary return) | 3 | pending |
| Skills (SKILL.md, progressive disclosure) | 2 load, 4 manage | pending |
| Hooks (deterministic, can deny) | 1 | pending |
| Plan mode (permission state, plan file) | 1 | pending |
| MCP client (deferred schemas, trust approval) | 2 deferred, 5 full | pending |
| Instruction hierarchy (project/user/local files) | 2 | pending |
| Auto-memory | 4 (bounded, staged approval) | pending |
| Compaction with re-injection from disk | 2 | pending |
| Checkpoints and rewind | 1 | pending |
| Settings scopes | 1 | pending |
| Background sessions | 3 | pending |
| Worktree isolation | 3 | pending |
| Context inspector | 2 | pending |
| Web fetch/search tools | 2 | pending |
| Cost and usage reporting | 0 | done (unknown when provider hides cost) |
| Budgets and stuck detection | 0 | done |

## Hermes CLI capabilities

| Capability | Styx stage | Status |
|---|---|---|
| Interactive CLI session | 0 basic, 1 full | partial |
| Tool use with approvals, hardline deny floor | 0, 1 rules | partial (git push hard-blocked) |
| Bounded curated memory (MEMORY.md, USER.md, frozen snapshot) | 4 | pending |
| Session search (SQLite FTS5) | 4 | pending |
| Autonomous skill creation and patching | 4, staged inbox approval | pending |
| Background reflection proposing memory/skill patches | 4 | pending |
| Curator aging, ledger, rollback | 4 | pending |
| /learn and /journey | 4 | pending |
| Messaging gateway (Telegram, WhatsApp, in-chat approvals) | 5 | pending |
| Isolated profiles | 5 | pending |
| Durable cron jobs | 5 | pending |
| Delegation to subagents | 3 | pending |
| Tool-RPC code execution | 3 | pending |
| Recipes and workflow DAG | 5 | pending |
| Plugins and hooks | 1 hooks, 5 code plugins | pending |
| Terminal backends (local, Docker, SSH) | 1 sandbox dial, later backends | pending |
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
