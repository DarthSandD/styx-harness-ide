# Third-party notices

Styx Harness IDE code in this repository is original work by Darren
Labs and is licensed under the MIT License. See LICENSE.

## Concepts studied, no code copied

Stage 0 was designed after studying the public behavior and
architecture concepts of other agent harnesses. No third-party code,
prompts, branding, or assets were copied into Stage 0. The projects
studied, with their licenses as understood at the time of the study:

- Claude Code: proprietary. Concepts only. No code or prompts copied.
- Hermes: MIT.
- OpenHands: MIT.
- OpenCode: MIT.
- Aider: Apache-2.0.
- Codex: Apache-2.0.
- Cline: Apache-2.0.
- Goose: Apache-2.0.
- Gemini CLI: Apache-2.0.

Studying a concept, such as a native tool-calling loop, exact
approval cards, or an append-only event log, does not make the Styx
implementation a copy of any of those projects. The Styx loop,
tools, event store, providers, prompts, and policy code were written
for this repository.

## Desktop dependencies

The Electron desktop shell uses third-party packages recorded in
desktop/package.json and desktop/package-lock.json. Those packages
remain under their own licenses, as stated in their package metadata
and license files inside node_modules when installed. They are not
relicensed by this repository, and this notice does not replace
their license texts.

## Upstream reference sync, 2026-12-11

- Hermes Agent (NousResearch/hermes-agent), MIT. Reference re-synced
  to v1.0.1, tag commit 64b4feacbb6c3f1ac31b9cd271cbb09d2ba46f48,
  released 2026-12-10. Stage 0 took mechanisms, not code: bounded
  memory design, skill manager and curator model, reflection-to-inbox
  pattern, FTS5 session search design, profiles, cron, gateway model,
  hardline deny floor. All are scheduled in PARITY.md stages 1 to 5;
  none of the Hermes code was copied into Stage 0. When code is taken
  in a later stage, the exact upstream commit will be recorded here.
- OpenCode (anomalyco/opencode), MIT, verified live 2026-12-11. Chosen
  as the legitimate open codebase for Claude Code-class mechanism
  research: client/server session split, agent profiles as prompt plus
  model plus permission rules, deferred tool schemas, compaction,
  headless runs. Mechanisms only; no code copied into Stage 0.

## Stage 1 mechanisms, 2026-12-12

Stage 1 took mechanisms, not code: permission rules with deny over
ask over allow and tool specifiers, shell command decomposition for
permission checks, deterministic lifecycle hooks that can deny with
a reason, plan mode as a permission state, shadow-git checkpoints,
settings scopes with workspace trust gating, and a sandbox dial
separate from approvals. These are public behaviour concepts from
the harnesses listed above (Claude Code proprietary, concepts only;
Hermes and OpenCode MIT). All Stage 1 code in this repository is an
original implementation written for Styx; no third-party code,
prompts, or assets were copied.

## Stage 2 mechanisms, 2026-12-12

Stage 2 took mechanisms, not code: a three-tier cache-stable prompt,
a capped instruction hierarchy with just-in-time subdirectory
files, bounded curated memory with a staged approval inbox
(Hermes, MIT), a PageRank-ranked repo-map within a token budget
(Aider, Apache-2.0; reimplemented with the Python ast module and
regexes instead of tree-sitter, so the core stays stdlib-only),
SKILL.md progressive disclosure, deferred MCP tool schemas with an
on-demand schema search tool (OpenCode, MIT), and staged compaction
with re-injection of key state from disk. The Stage 2 web tools
(web_fetch, web_search) likewise take only the public mechanism
concept of fetch/search tools gated by domain and query permission
specifiers; the HTTP client, SSRF guard, HTML extraction, and
search parsing are original stdlib-only implementations. All
Stage 2 code in this repository is an original implementation
written for Styx; no third-party code, prompts, or assets were
copied.

## Stage 3 mechanisms, 2026-12-12

Stage 3 took mechanisms, not code: subagent delegation with fresh
context and summary return, agent profiles as Markdown with
frontmatter (prompt plus model plus tool allowlist plus permission
mode), hidden system agents with narrow tool policies, worktree
isolation with explicit merge-back, background sessions with a
supervisor, schema-typed headless output with repair retries, and
tool-RPC code execution where a script calls harness tools through
a gated channel (Hermes, MIT; OpenCode, MIT; OpenHands, MIT;
Claude Code proprietary, concepts only). All Stage 3 code in this
repository is an original implementation written for Styx; no
third-party code, prompts, or assets were copied.

## Stage 4 mechanisms, 2026-12-12

Stage 4 took mechanisms, not code: bounded curated memory with a
frozen snapshot, FTS5 session search with discovery, scroll, read,
and browse modes, autonomous skill creation and patching with a
quality template, background reflection proposing memory and
skill patches with a what-not-to-save list and patch-first
preference order, curator aging with an append-only ledger and
rollback, /learn distillation, /journey audit, and trajectory
recording for evaluation (Hermes, MIT); the auto-memory inbox
approval gate, where background-mined proposals apply only after
human approval (Gemini CLI, Apache-2.0). Styx deliberately stages
every learned write through the inbox instead of applying it
autonomously. All Stage 4 code in this repository is an original
implementation written for Styx; no third-party code, prompts, or
assets were copied.

## Stage 5 mechanisms, 2026-12-12

Stage 5 took mechanisms, not code: isolated profiles as separate
homes, durable cron jobs with delivery and unattended policy, a
messaging gateway with allowlist pairing and in-chat approvals,
recipes with a workflow DAG and verifier retries, MCP client
scopes with trust and limits, code plugins, and terminal backends
(Hermes, MIT; Claude Code proprietary, concepts only). The
Telegram Bot API and the Model Context Protocol are public
protocol specifications; the clients here are original
standard-library implementations written for Styx. WhatsApp is
deliberately not implemented: there is no clean standard-library
path, and the seam documents that instead of faking it. No
third-party code, prompts, or assets were copied.
