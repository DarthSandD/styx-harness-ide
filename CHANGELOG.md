# Changelog

## 0.1.0

First packaged release of the Styx harness.

- CLI and REPL on a standard-library-only Python core: native tool
  calling, exact approvals with diff cards, permission rules and
  modes, plan mode, checkpoints and rewind, context inspector,
  status line, slash command palette, mid-session model switching.
- Delegation: subagent profiles, permission intersection, budgets,
  worktree isolation, background sessions, schema-typed headless
  runs, tool-RPC code execution, MCP inheritance by subagents.
- Context engine: three-tier prompt, instruction hierarchy with
  trust gating, bounded memory, repo-map, skills with progressive
  disclosure, MCP client, staged compaction, web fetch and search
  with an SSRF guard.
- Learning plane: unified approval inbox, reflection, skill
  manager, curator with ledger and rollback, session search,
  journey timeline, trajectory export. Learning never grants
  authority.
- Persistence surfaces: isolated profiles, durable cron, Telegram
  gateway with in-chat exact approvals, recipes, scoped MCP,
  checksum-pinned plugins, Docker and SSH terminal backends.
- Desktop IDE on the same session service as the CLI, with a
  per-launch auth token, sandboxed renderer, learning and context
  surfaces, and cyan and violet branding on deep ink.
- npm packaging: `styx-harness` Node wrapper that finds Python
  3.10 or newer (including the Windows `py` launcher), forwards
  stdio, signals, arguments, and exit codes, and bundles only the
  Python core and docs.
- GitHub Actions gate for Linux and macOS: unit suite, npm pack
  with clean-install smoke, headless mock run, approval and replay
  checks.

Known limits are listed in PARITY.md and docs/user-guide.md.
WhatsApp sending is not implemented; the adapter seam validates
webhook payloads and says so plainly.
