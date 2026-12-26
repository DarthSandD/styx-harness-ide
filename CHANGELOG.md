# Changelog

## 0.63.0

- Marketplace update policy: installed skills, plugins, and MCP
  manifests can now be checked and updated under an operator
  policy, `marketplace_update_mode`: off, check (the default,
  report only), approve (exact approval phrase per update), or
  auto. `styx marketplace check-updates` reports per-entry state,
  `styx marketplace update [name]` applies pending updates under
  the mode, and `styx marketplace auto-update [mode]` shows or
  sets the policy in profile settings. An update is only ever a
  strictly newer version (real version ordering, prereleases
  below their release): a downgrade is never an update, and the
  same version under a different checksum is a re-pin alarm that
  the update path refuses and surfaces, never installs. Auto mode
  is standing consent with narrow gates: same source and
  publisher as the installed record, scan risk no higher than
  the installed record's, high risk only from a trusted source,
  revoked skills suppressed; anything failing a gate demotes to
  approve with the reason named. Managed upgrades now retain the
  replaced tree under marketplace/backups/ and record
  previous_version and installed_via, so a bad update can be
  rolled back. A throttled scheduled check
  (`marketplace_update_check_hours`, default 24, 0 disables) runs
  in the background at interactive session start and leaves a
  one-time notice for the next session; updated code loads in new
  sessions, never mid-session. The policy keys are blocked from
  untrusted workspace settings, and the desktop gains a read-only
  GET /api/marketplace/updates snapshot (applying stays on the
  CLI exact-approval surface). Honest limits: no desktop
  auto-update switch or plugins page yet, no per-entry opt-out,
  and no gateway-housekeeping check (session start is the
  trigger).

## 0.62.0

- Proactive cron tool: the agent can propose scheduled jobs. The
  cron engine and operator CLI existed since Stage 5, but the
  model had no surface, so a recurring check asked for in chat or
  over the gateway could only be answered with "run `styx cron
  add` yourself". The new `cron` stack tool (list, show, history,
  create, enable, disable, remove) is propose-and-approve, never
  silent scheduling: reads run without a prompt (including plan
  mode), and every mutation is a forced exact approval at high
  risk, so auto-approve settings, allow rules, the auto reviewer,
  and PreToolUse hook allows can never wave persistent unattended
  work through. The approval key binds the canonical job and the
  card shows the canonical schedule (with the natural-language
  words it came from), the next fire, the verbatim prompt, and
  the pinned policy and budget, because the stored prompt is a
  future unattended instruction. Model-settable fields are only
  id, schedule, prompt, and jitter; profile and workspace are the
  current session's, delivery is file only, the unattended tool
  policy pre-authorizes nothing (permission mode ask, no allow
  rules, no allowed-tools list), jobs are prompt-only, and a
  per-fire budget cap (20 iterations, 200000 tokens, 600 seconds)
  is always present instead of the operator CLI's uncapped
  default. Extra arguments are rejected, not ignored. Subagents
  do not inherit the tool, and a cron run has no approval
  callback, so a job can never create jobs. Created jobs are
  ordinary jobs: they appear in `styx cron list`, the REPL
  `/cron`, and the desktop cron panel, and fire under the
  existing daemon/tick. The card (full authority, frequency,
  jitter, verbatim prompt) reaches every approval surface: CLI,
  TUI, desktop, gateway, ACP, and voice; a job changed during
  the approval window blocks instead of executing under stale
  consent, reads return a redacted summary (no allow rules or
  delivery targets), model prompts cap at 3000 chars so the card
  shows them whole, and CronStore writes are serialized across
  processes now that the tool multiplies writers. Honest limits:
  no desktop cron editing, no staged-for-later suggestions
  (approval happens in the moment), and no model control over
  delivery, policy, or budget; the operator keeps those through
  the CLI.

## 0.61.0

- Subagent fan-out aggregate spend ceiling. Per-child caps alone
  let N parallel children each spend up to the full parent cap;
  now every descendant of one root session shares one ledger.
  `fanout_max_total_tokens` / `fanout_max_cost_usd` (settings,
  `STYX_FANOUT_MAX_TOTAL_TOKENS` / `STYX_FANOUT_MAX_COST_USD`,
  `--fanout-max-total-tokens` / `--fanout-max-cost-usd`) set the
  aggregate ceiling; with neither set, the session
  `max_total_tokens` / `max_cost_usd` budget bounds the aggregate
  instead, and the tighter of the two wins when both are set. A
  child's grant is what remains (envelope ask clamped to the
  parent's remaining budget and the ledger's remaining ceiling),
  never the full parent cap again. An explicit envelope budget
  reserves its ask before the child starts so parallel siblings
  see it; a child with no ask reserves nothing and cannot starve
  siblings. Every descendant debits its own turns live, a
  descendant stops when aggregate spend crosses the ceiling
  (overshoot bounded by turns already in flight), the root keeps
  running to wrap up, and a new child is refused with a plain
  reason once the ceiling is exhausted. Nested children and
  workflow agents debit the same ledger; a hook-denied start
  releases its reservation in full. Delegate results carry
  `budget_granted` and the `fanout` ledger snapshot; the desktop
  overview carries the same snapshot and the status bar shows
  fan-out spend when a ceiling is set. Cost ceilings bind only
  when cost is reported or a price table is set, never on
  invented numbers. The ceiling keys, and the session token/cost
  ceilings and price table they are measured against (including
  the nested `limits:` / `budgets:` / `cost:` / `pricing:`
  sections), are operator configuration blocked from untrusted
  workspace settings. Not counted against the ceiling: advisor
  consults, goal judge calls, compaction summaries, and
  reflection, which keep their own caps as before; the ledger is
  per root runtime, so a resumed session starts a fresh aggregate
  like the session budgets do.

## 0.60.0

- Persistent `/goal` loop (Hermes v1.1.x semantics). `/goal
  <text>` sets a standing goal for the session and kicks off the
  first turn immediately; after each turn a lightweight judge
  model checks the goal and subgoal criteria against the latest
  response and recorded progress, and a `continue` verdict feeds
  a labelled continuation prompt back into the same session
  automatically (`↻ Continuing toward goal (n/250): ...`) until
  the judge says done (`✓ Goal achieved: ...`), needs the user
  (the loop parks and the next reply turn resumes judging), is
  blocked, or the turn budget runs out (`⏸ Goal paused — n/250
  turns used...`). `/goal pause`, `/goal resume [N]` (bare keeps
  used/remaining and renews an exhausted budget; N starts a fresh
  round of N turns, capped at the configured `goal_max_turns`
  maximum), `/goal clear`, `/goal status`/`show`,
  `/goal add <criterion>`, `/goal subgoals`, and `/goal remove
  <N|all>` manage it without restarting; `/goal -- <text>` sets a
  goal starting with a control word. The default budget is 250
  continuation turns (`goal_max_turns` or `goals.max_turns` in
  settings, `STYX_GOAL_MAX_TURNS`; `goal_judge_model` /
  `STYX_GOAL_JUDGE_MODEL` names the judge model on the session
  route), and both keys are blocked from untrusted workspace
  settings so a repo cannot raise the budget or pick the judge.
  The budget counts continuation turns only: the kickoff turn
  that `/goal <text>` starts immediately is not counted against
  it. Goal, subgoals, counters, and progress notes persist in the
  session record, so they survive resume/--continue and two
  sessions never share a goal. A judge failure or unparseable
  verdict pauses the loop with a plain message, never loops
  forever and never marks the goal achieved; interrupting a goal
  turn pauses it too. The status line shows a compact `goal
  n/250` indicator while a goal is live or parked. Desktop: the
  composer accepts the same `/goal` commands, the overview
  payload carries the goal state, goal lines render in the
  transcript and status bar, and the continuation loop runs in
  the existing task thread; pausing from the composer while a
  task runs is refused (cancel the task instead, which pauses
  the loop). Not in this stage: `/goal gate`, `/goal wait` /
  `unwait`, `/goal draft`, and a desktop Continue button.

## 0.59.0

- Revoked-skills list (Hermes v1.1.0 delta). A name on the
  operator's revocation list (`<styx home>/revoked-skills.json`,
  managed with `styx skills revoke <name> [--reason ...]`,
  `styx skills unrevoke <name>`, `styx skills revoked`) is
  blocked at discovery from every source (user, settings,
  trusted project), case-insensitively, so a reinstall, a
  project copy, or a curator restore cannot silently bring a
  revoked skill back; `skills list` and the desktop skills
  payload show revoked entries with their reason, and invoking
  one explains the revocation instead of "unknown skill". The
  list is a deny list, so a corrupt or unreadable file fails
  closed: all discovered skills are blocked with a loud warning
  and the file is left in place for repair, and revoke/unrevoke
  refuse to overwrite it (starting empty would un-revoke
  everything). Hand-edited shapes (bare list, plain name strings)
  are accepted, malformed entries fail closed instead of being
  coerced, and writes are atomic under a sidecar lock so
  concurrent revoke/unrevoke cannot lose an entry. Enforcement
  is live, not just at discovery: invoking a skill re-reads the
  list, so revoking in another terminal stops a running session
  from loading it. Writes that would resurrect a revoked skill
  refuse instead of succeeding silently: curator restore,
  proposal approval, marketplace install, and consolidation
  proposals never include a revoked skill.

## 0.58.0

- Stability stage: five reproduced data-loss defects, no new
  surface. (1) Corrupt JSON stores no longer wipe silently:
  teams, cron jobs, gateway allowlist/sessions, workspace trust,
  and goals/todos now share one durable-JSON helper
  (`jsonfile.py`, modeled on the file tools' atomic write:
  unique mkstemp temp, fsync, replace, directory fsync) whose
  loader distinguishes a missing file (empty store) from a
  corrupt/unreadable one, which is quarantine-renamed to
  `<name>.corrupt-<UTC timestamp>` with a loud stderr warning
  naming both paths before starting empty; unparseable cron job
  dicts are additionally preserved verbatim through saves
  instead of being dropped by the next write. (2) The event
  log hash chain no longer forks under concurrent processes:
  `EventStore.append` runs its prev-hash SELECT and INSERT in
  one `BEGIN IMMEDIATE` transaction on one connection (separate
  short-lived connections let two writers read the same
  prev_hash), and the runtime surfaces an append failure once
  per session instead of swallowing it, keeping the turn alive.
  No schema change; repairing already-forked chains is separate
  design work. (3) A corrupt session file is no longer
  overwritten with a blank record: `SessionManager.load` raises
  typed `SessionNotFoundError` / `SessionCorruptError`,
  `make_runtime` creates new only on not-found and otherwise
  quarantine-copies the corrupt file and fails with a clean
  error naming the path, and `list_sessions` skips-and-reports
  corrupt records like `recent()` instead of crashing.
  (4) Concurrent vault adds no longer lose entries: add/remove
  hold an inter-process sidecar lockfile (stale-lock stealing
  by age) around load-modify-save with a reload under the lock,
  and the save uses a unique mkstemp temp keeping 0600 + fsync.
  (5) OTEL export tests stop flaking under suite load: the fake
  collector config gets the same generous 60s timeout the CLI
  test already used (exactly-once assertions against an
  at-least-once retrying exporter and an accidental 10s
  deadline), with daemon handler threads and a short
  serve_forever poll interval.

## 0.57.0

- Prompt-cache-miss view (Hermes v1.1.1-window delta). Cache
  writes are now parsed alongside cache reads
  (`cache_creation_input_tokens`, including the Anthropic
  per-TTL `cache_creation` block and OpenAI-compatible
  `cache_creation_tokens`), accumulated per session and per
  child, and the latest turn's usage is kept as a snapshot.
  `/context` gains a provider-reported prompt-cache section
  (session and last turn: prompt, hit, write, miss, hit rate),
  the desktop context payload carries the same split as
  structured data, and the status line shows a compact
  `cache NN%` once a provider has reported cache reads or
  writes. Provider semantics differ (OpenAI input includes the
  cached subset; Anthropic input excludes reads and writes),
  so the split uses a documented heuristic and never invents
  a hit rate when no prompt tokens were reported.

## 0.56.0

- Desktop reply-to-message (Hermes v1.1.0 delta). User and
  assistant transcript rows, live and replayed, carry a Reply
  button revealed on hover or keyboard focus; choosing it, or
  choosing it with text selected inside the row to quote just
  that excerpt, pins a bounded single-line quote (140 chars)
  in a bar above the composer, cancellable with its close
  button or Escape. Sending prefixes the quote to the task
  text (`> snippet`, blank line, message) so the agent sees
  exactly what the sent bubble shows, and the bubble's quote
  jumps back to the original row with a highlight. Client-only:
  the server already accepts arbitrary task text, so no new
  endpoint or stored message id. Jump-back is best-effort by
  design: a live row reference within the session, snippet
  match against rendered rows after a session replay; a quote
  whose source cannot be found renders as plain quoted text.
  Switching sessions or starting a new chat clears any pending
  reply, a failed send restores both the typed text and the
  pending reply, and slash commands and the demo task never
  inherit a pending quote.

## 0.55.0

- Terminal env secret stripping is always on (Hermes v1.1.0
  delta). Local bash and process commands no longer inherit
  secret-shaped environment variables in any sandbox mode,
  including the default sandbox-off and when no sandbox object
  is configured: exact credential channels (SSH_AUTH_SOCK and
  friends, matched case-insensitively) and secret-shaped names
  (api key, token, secret, password, credential, auth, session,
  cookie, bearer, cloud and forge prefixes) are stripped, while
  HOME, PATH, and ordinary variables pass through unchanged.
  Sandbox modes still reset HOME to the sandbox tmp. The one
  escape hatch is operator-only: `env_passthrough` (alias
  `envPassthrough`, env `STYX_ENV_PASSTHROUGH` comma-separated)
  names exact variables exempt from stripping, no wildcards,
  and it is blocked from untrusted workspace settings so a
  repository cannot exempt its own access to the operator's
  keys. Child agents inherit the parent's exemptions and never
  widen them. Non-local docker/ssh backends keep the full
  environment for their local CLI, which is not forwarded into
  the remote command. Honest cost: a command that relied on an
  inherited token now fails visibly until the operator names
  that variable in `env_passthrough`; the secret-shape pattern
  also strips innocent names containing auth/session, as it
  already did inside the sandbox.
- Desktop past-prompt recall and prefix autocomplete (Hermes
  v1.1.0 delta, mirroring the TUI editor). The composer seeds a
  100-entry history from the open session's user messages and
  appends each submitted prompt; ArrowUp/ArrowDown walk it,
  stashing and restoring the in-progress draft, and typing a
  prefix of a past prompt shows the rest as a dim ghost suffix
  that Tab accepts without submitting and Escape dismisses.
  An open slash palette owns the arrows, and the empty-composer
  next-prompt ghost is untouched. A long image filename now
  ellipsizes inside its chip instead of crushing the composer
  input.
## 0.54.0

- Network-drop turn resume (Hermes 1.1.0 delta, retry policy).
  Provider failures are now classified instead of flattened:
  transient (connection errors, timeouts, DNS, HTTP 408/429/5xx,
  rate-limit/overloaded error bodies) retries the same turn with
  exponential backoff plus jitter, 6 attempts by default, delays
  from 1s doubling and capped at 30s, total wait bounded at
  120s and by the session deadline, honouring a server
  Retry-After up to the cap. Each retry emits a `provider_retry`
  event (desktop bus type `provider.retry`, shown in the TUI)
  with attempt, delay, and error class, never headers or
  secrets. Fatal failures (other HTTP 4xx: auth, bad request)
  stop the run immediately with the real error instead of
  repeating a request that cannot succeed; unknown failures
  keep the existing `max_consecutive_failures` loop. Cancel
  during backoff aborts promptly. Knobs:
  `provider_retry_attempts`, `provider_retry_base_delay_seconds`,
  `provider_retry_max_delay_seconds`,
  `provider_retry_max_total_seconds` (env `STYX_PROVIDER_RETRY_*`,
  clamped, blocked from untrusted workspace settings). Limits,
  honestly: partial streamed text is not resumed, a retried
  turn streams again from zero; and there is no cross-process
  pending-turn resume yet, so a process that dies mid-backoff
  still relies on normal session resume.

## 0.53.0

- Faster session search (Hermes 1.0.8 delta). The first FTS index
  sync no longer opens a connection and commits per event: it
  indexes in chunked transactions where each chunk's rows and the
  last-indexed marker commit together, so a crash mid-sync resumes
  without duplicate matches and two processes searching at once
  cannot double-index. Measured on a synthetic 50,000-event store:
  first sync 44.3s to 1.4s. Browse (recent sessions) no longer
  loads every event of every listed session just to show task and
  status; it pages by index and reads only the started/terminal
  rows, with identical output.
- Desktop MCP page: same 720px measure as chat instead of the
  wide secondary-page sprawl, a Servers section heading matching
  Prompt skills and Deferred tools, Refresh in the header row,
  server cards with labelled meta instead of one dot-joined line,
  and prompt/tool rows with mono names and right-aligned actions
  that stack cleanly at narrow widths.

## 0.52.0

- Resuming a compressed chat no longer loses the compaction.
  Compaction now syncs the session record immediately (after
  PreCompact/PostCompact hook context is injected), so a crash
  during the provider call that follows compaction, or quitting
  right after a manual `/compact`, resumes from the summary
  instead of replaying the full history and paying for a second
  summarizer call. The compaction report and event now carry the
  redacted summary text (bounded by the existing summary caps),
  so the summary is recoverable from the append-only event log
  alone, and event replay surfaces `compactions` plus a
  `compacted` flag instead of silently presenting the full
  pre-compaction transcript as what the model saw. The full
  transcript stays in the log; nothing is deleted.
- Full-screen TUI: choice modals (approval cards) and the
  too-small-terminal frame now hide the hardware cursor instead
  of leaving it blinking on the status row. It reappears in the
  composer or text modal, toggles only on visibility changes,
  and is restored on exit.

## 0.51.0

- Sandbox ask paths, matching Claude Code 2.1.354
  `sandbox.filesystem.ask`. Operator-listed paths
  (`sandbox: {filesystem: {ask: [...]}}` in user settings,
  `sandbox_ask_paths`, or `STYX_SANDBOX_ASK_PATHS`) cannot be
  opened by sandboxed commands until the human approves them.
  Entries are path strings or objects with `path`, optional
  `access: "write"` (block only writes; default blocks reads
  and writes), `reason` shown in the prompt, and
  `yesLasts: "always"` (persisted to
  `<data_dir>/sandbox-ask-allow.json`, deletable to revoke;
  default is session-only). A pending path inside the visible
  tree is masked (write-only entries remounted read-only), a
  pending path outside it is not mounted, and approval binds an
  outside path in (writable only in workspace-write mode).
  A bash or process command naming a pending path prompts
  before running, human only: auto review and auto-approve
  never lift an ask path, and headless runs block naming the
  path. Credential masking always wins over an approved ask
  path, subagents inherit the list and session approvals, and
  an untrusted workspace cannot list ask paths. Honest limits:
  only sandboxed shell commands are gated (file tools follow
  permission rules, as in the reference), the prompt triggers
  when the command names the path (the mask still enforces
  against unnamed access), and there is no `/permissions`-style
  manager UI for persisted approvals yet.

## 0.50.0

- Continue and resume from the terminal: `styx repl --continue`
  (`-c`) resumes the most recent session in this workspace,
  `styx repl --resume [id]` (`-r`) resumes by id or picks from
  the recent-session list, and the same flags work on `styx tui`
  and `styx run --task "..."`. Sessions are stamped with their
  workspace, so `--continue` in one project never silently
  resumes another project's conversation (legacy unstamped
  sessions still count, after stamped ones). Combining
  `--continue` with `--resume`, resuming a missing id, or
  continuing with no prior session is a plain error, exit 2.
- Fix: `styx repl --session-id <existing>` warned about presence
  but then overwrote the session record with a blank one and
  started with empty history; quitting immediately lost the
  conversation for good. An explicit id naming an existing
  session now restores its record and messages everywhere.
- Desktop settings sync: the Settings controls now sync from the
  saved record on load and on open, and closing without saving
  reverts all of them. Before, theme and permission mode were
  never synced, so a saved dark theme reloaded as System and
  pressing Save untouched silently overwrote the saved theme and
  mode with System/Ask. Leaving plan mode restores the previous
  mode instead of hardcoded Ask, the accent picker shows the
  theme default after Reset, and the settings modal gets the
  same radius and label hierarchy as the composer.

## 0.49.0

- Session presence notice: resuming a conversation that is still
  open on another surface (desktop, another terminal, the gateway,
  an editor over ACP) warns that the two will not see each other's
  work. Warning only, never blocking. Holders register a small
  heartbeat file under the data dir; a holder counts as open while
  its pid is alive and its heartbeat is fresh, so a crashed holder
  never warns. The desktop shows the notice as a banner, the
  gateway appends it to the chat reply, and terminals print it on
  stderr. A surface resuming its own session stays silent.
- Reasoning effort: `--effort`, `STYX_EFFORT`, config/settings
  `effort`, `/effort [level|auto]`, Shift+Up/Down in the
  full-screen TUI, and a desktop status-bar picker set
  low/medium/high/xhigh/max. Auto (the default) omits effort from
  the provider payload; Anthropic routes get
  `output_config.effort`, OpenAI-compatible routes get
  `reasoning_effort` (max clamps to xhigh). The status line shows
  the level when set. Untrusted workspace settings cannot set
  effort.
- Fix: desktop hook-wake bus events (`hook.wake_steered`,
  `hook.wake_started`, `hook.wake_dropped`) were not registered
  event types, so emitting one raised inside the wake callback.

## 0.48.0

- Async shell hooks wake idle sessions. A command hook with
  `"async": true` (optional `"timeout"` in seconds) on a
  non-blocking event (`PostToolUse`, `Stop`, `SessionEnd`,
  `SessionStart`, `PostCompact`, `SubagentStop`) is started at
  the event and not awaited; when it exits 0 with a JSON
  `"wake"` text, the host starts a new turn in the idle session
  with that text labelled as hook output. Plain stdout, failure,
  and timeout never wake. Gateway chats run the wake under the
  principal's permission mode and in-chat exact approvals,
  queueing behind an active run and dropping redelivered wake
  ids; the desktop steers a busy session, continues an idle
  active one, and drops a wake for a session switched away from
  visibly. Wakes chain at most twice from one user turn
  (`wake_depth`/`hook_wake_active` ride in the hook payload).
  Blocking events and hosts with no idle session run the hook
  synchronously with a recorded warning. Gateway chats also now
  continue their bound session across messages instead of
  starting fresh each time.
- Memory over-limit warning: a hand-edited `MEMORY.md`/`USER.md`
  past its load cap no longer truncates silently; startup
  warnings and the status line (`memory over limit`) say so.
- Desktop looks: ink on the accent (send button, team badge)
  now follows a custom accent colour by luminance, so a dark
  accent no longer hides the send arrow; sidebar tertiary text
  contrast raised in the light theme.

## 0.47.0

- Gateway event queue: one run at a time per chat. Task
  messages arriving while a chat's run is active (a webhook
  burst, a second message during a long task) no longer race
  the same session; distinct queued events from the same
  principal combine into a single follow-up run, in arrival
  order, with one reply. A redelivered event (same sender and
  platform message id, while queued, running, or recently
  finished) is dropped and never runs twice; the same text
  under a new id, or the same timestamp id from another
  sender, is a distinct event. Two principals in one chat
  never merge under one profile. Pairing and approval replies
  bypass the queue so an approval always reaches the waiting
  run, different chats still run concurrently, the queue is
  capped at 20 per chat with a plain refusal past it, and a
  failed run releases its waiters and lets the queue drain.
- Desktop looks: the shell now fills the window height on
  every page (the sidebar background no longer ends partway
  down non-chat pages), and sidebar project paths show their
  last segments instead of truncating away the part that
  distinguishes them; the full path is in the tooltip. The
  chat status bar stays on one line, version included.

## 0.46.0

- Shared projects across profiles. `styx project add <name>
  <path>` registers an existing directory owned by the selected
  profile in `<base>/projects.json` (beside the profiles, since
  the registry spans them; atomic writes, and a corrupt registry
  is a clear error naming the file, never a silent reset). The
  owner may share with named profiles (`styx project share
  <name> <profile>...`, or `--share a,b` at add time) or with
  every profile (`--all`); `unshare` revokes, and unsharing one
  profile while shared with all is refused with the reason.
  Only the owner can share, unshare, or remove (`remove` needs
  `--yes` and never touches the directory). A profile sees only
  projects it owns or that are shared with it: `list`/`show`
  mark access (`owner`/`shared`/`all`) and a missing path, and
  an unshared project is indistinguishable from a nonexistent
  one. Sharing is visibility only: opening the directory still
  goes through workspace trust and exact approvals, exactly as
  for any other folder. The desktop sidebar lists the selected
  profile's visible projects from `GET /api/projects` (name,
  owner/access badge, path) and click-to-open uses the existing
  workspace-open path; a missing path is shown and disabled.

## 0.45.0

- Desktop custom accent colour with live preview. Settings
  carries a colour picker plus a `#rrggbb` hex field and a
  Reset to the theme default; previewing applies immediately
  to the accent and focus colours and to everything derived
  from them (message bubbles, hover/active rows, selection,
  and a tint over the page, sidebar, and titlebar
  backgrounds). Save settings persists the colour; closing
  Settings without saving (Close or Escape) reverts the
  preview to the saved value. Only a strict six-digit hex
  colour, or empty for the theme default, may persist:
  invalid values posted to `/api/settings` are refused and
  the previous value stands, and a hand-edited
  `settings.json` is sanitised on load, so arbitrary CSS
  cannot reach the accent custom property.

## 0.44.0

- Per-job cron jitter. `styx cron add --jitter-seconds N`
  (0-3600, default 0) delays each fire by a deterministic
  offset in [0, N] hashed from the job id and scheduled
  minute, so jobs sharing a minute spread out instead of
  stampeding and the same fire always gets the same offset
  across ticks and restarts. Jitter only delays, never
  advances. A due fire whose effective time is still ahead
  is persisted in the job's `pending_fires` list, so
  advancing `last_tick_at` cannot lose it; the first tick at
  or after the effective time runs it exactly once (the
  existing idempotency key still guards duplicates).
  Missed policy is judged when the fire is first seen due,
  overlap policy when it actually runs; a pending minute
  that no longer matches an edited schedule, or is already
  claimed, is dropped, and a disabled job's pending fires
  wait until re-enable. Run history records the window,
  applied offset, and effective time; dry-run ticks report
  deferred fires and persist nothing. Desktop `/api/cron`
  exposes the fields read-only with the rest of the job.
  Honest limits: the daemon tick interval is the granularity
  floor (an offset below one tick still starts on a tick
  boundary), and multiple pending fires hitting
  overlap=queue coalesce into the existing single queued
  execution.

## 0.43.0

- Desktop MCP page and prompt invocation, plus transcript
  deduplication. `GET /api/mcp` lists registered servers
  (scope, transport, limits), deferred tools, and prompt
  skills with their arguments, built from the same settings
  scopes and workspace trust as the CLI; listing fetches no
  prompt body and calls no tool. The composer slash palette
  carries `/mcp` and the dynamic `/mcp__<server>__<prompt>`
  rows; sending one fetches the prompt as the user turn with
  the REPL's gates (typing is the approval, a deny rule still
  blocks, arguments validate before any fetch, a refusal
  starts no task). Transcript rows no longer duplicate: the
  bare runtime tool outcome is not forwarded beside the
  recorded one (it also always read as a failure), bash gets
  its one command result row, terminal session events emit
  once, approval and panel plumbing events stay out of the
  transcript, and the renderer polls with an in-flight guard,
  per-id dedupe, a session filter, and a boot cursor that
  restores the active session instead of replaying history.
  Honest limits: a panel refresh spawns the configured
  servers to list them, like `styx mcp list`; prompt
  invocation spawns them again for the fetch.

## 0.42.0

- Hook lifecycle events `PreCompact`, `PostCompact`,
  `SubagentStart`, and `SubagentStop`, joining the existing six.
  Compaction hooks match on the trigger (`manual` or `auto`) and
  subagent hooks on the agent profile name, using the same matcher
  grammar as tool hooks. `PreCompact` fires only when compaction
  would actually be attempted (window pressure past the prune
  threshold, or forced), never on every turn check; a deny
  (decision `deny`/`block` or exit 2) blocks that compaction, the
  conversation continues uncompacted, and the block is recorded.
  `PreCompact` additionalContext survives compaction by riding
  after it, labelled as hook output. `PostCompact` receives the
  compaction report (stage, counts, tokens before/after) and may
  add context the same way; its deny is recorded but cannot undo
  a compaction that already happened, and its context is then not
  injected. `SubagentStart` fires in the parent before the child
  runs: a deny prevents the child starting (its session is marked
  stopped, not left running), and additionalContext joins the
  child's instructions labelled as hook output and persists with
  the delegation contract for crash resume. `SubagentStop` fires
  when a child finishes: a deny sends the reason back to the
  child as a continuation instead of accepting the stop, at most
  twice (`stop_hook_active` tells the hook it is seeing a
  continuation), so a hook cannot loop a child forever; only a
  finished child can be sent back, and the final hook's
  additionalContext is appended to the summary the parent reads.
  Plugin manifests may declare the new events. Honest limits:
  workflow/code agent steps reach these events through the same
  delegate path; a `PreCompact` deny on every attempt leaves the
  context uncompacted until the hook changes; `SubagentStop`
  continuations run before output-schema repair, so a schema
  repair turn does not re-fire the stop hook.

## 0.41.0

- Hook `updatedInput` and `permissionDecision` on `PreToolUse`:
  a hook may return `hookSpecificOutput.updatedInput` (an object
  replacing the tool input; when several hooks return one the
  last wins, and later hooks see the updated input) and
  `hookSpecificOutput.permissionDecision` (`allow`, `deny`, or
  `ask`, with optional `permissionDecisionReason`). Across hooks
  the precedence is deny > ask > allow; a top-level
  `decision: "deny"`/`"block"` or exit 2 also denies and wins
  over any `permissionDecision`, and a denied call carries no
  updated input. Command hooks (stdout JSON) and callable hooks
  share one parser; non-object `updatedInput`, an invalid
  `permissionDecision`, or either field on a non-`PreToolUse`
  event is ignored with a warning, never a crash. The updated
  input is applied before permission rules and approval, is
  re-validated (including file path restrictions), and is
  exactly what the approval prompt shows and what executes; a
  hook that both updates input and allows runs the updated input
  with no prompt, and the hook event entry records
  `permission_decision`, `input_updated`, and the updated keys
  (metadata, not the payload) so the skip is auditable. `ask`
  forces the human prompt even where auto-approve, accept-edits,
  or an allow rule would have passed; `allow` skips the prompt
  only where approval is policy. Honest limits: a hook `allow`
  never bypasses plan/observe blocks, deny permission rules, a
  rule `ask`, prohibited or outside-workspace bash commands, or
  high-risk exact approvals (computer use, credential fill,
  artifact delete stay human-only); `updatedInput` for the
  `code` and `workflow` tools replaces the script only through
  the same validation and digest/approval path as a fresh call,
  and a resumed workflow's stored script cannot be swapped;
  hooks still come only from user-configured settings or code,
  since untrusted workspace settings cannot inject them.

## 0.40.0

- Hook `additionalContext` and `systemMessage`: a hook may now
  return context for the model under
  `hookSpecificOutput.additionalContext` (a top-level
  `additionalContext` is also accepted; both are collected,
  hook-specific first) and a top-level `systemMessage` for the
  user. Command hooks (stdout JSON, including an exit-2 deny body)
  and callable hooks share one parser. A `hookSpecificOutput`
  naming a different event is ignored with a warning while
  top-level `decision`/`reason` still apply; non-string or empty
  values are dropped with a warning, never a crash. Context from
  all matching hooks accumulates in hook order, terminal control
  characters are stripped (newline and tab kept), and text is
  capped at 10,000 chars per hook and 30,000 per event with a
  truncation marker. Injection is labelled as user-configured
  hook output, following the peer-message grammar:
  `SessionStart` then `UserPromptSubmit` context arrives as
  labelled user messages before the first provider call and
  persists/replays like a steer; `PreToolUse` context is stashed
  by tool call id and rides in that tool result's
  `hook_additional_context` metadata beside `PostToolUse`
  context, without flipping ok/error status. A denied prompt
  injects no context (not even `SessionStart`'s); `PostToolUse`
  context still attaches on deny because the tool already ran;
  a denying `PreToolUse` hook's context is not attached, since
  its reason already reaches the model as the tool error.
  `systemMessage` surfaces through the record/emit path and is
  never injected. The hook event entry records context and
  system-message counts/chars, not the text. Honest limits:
  `updatedInput` and `permissionDecision` are not implemented
  and are ignored if present (use `decision` to deny);
  `Stop`/`SessionEnd` context is collected and recorded but not
  injected, as there is no next turn; a resumed runtime runs
  `SessionStart` again and may inject fresh context; very large
  tool results can still truncate hook context under the
  existing output cap.

## 0.39.0

- MCP prompts as skills: servers that offer MCP prompts now
  surface each one beside local skills as
  `mcp__<server>__<prompt>`. The session prompt lists names,
  descriptions, and declared arguments only; the body is fetched
  with `prompts/get` on invocation, never at session start.
  Typing `/mcp__<server>__<prompt> [args]` in the line REPL or
  full-screen TUI loads the prompt, shows it, and sends it as
  your message; arguments parse as `key=value` or positional in
  declaration order, and a missing required argument errors
  before any fetch. The model can load one through the skill
  tool with an `arguments` object, gated exactly like
  `mcp_call`: granular permission rules by server, prompt, and
  arguments, then exact human approval before fetching, blocked
  in observe/plan modes. A permission deny rule also blocks the
  slash form. Prompt content is untrusted external data: it is
  labelled as such, terminal control characters are stripped,
  non-text blocks become visible placeholders, the per-server
  rate limit and output cap apply, and it is never executed.
  Servers without prompts support (no capability, or a
  `prompts/list` error) simply have none; their tools still
  work, and malformed prompt entries are skipped. `prompts/list`
  pagination cursors are followed. `/skills`, `/mcp`,
  `styx skills list|show`, and `styx mcp list|tools` list prompt
  skills. Honest limits: project/local servers still require a
  trusted workspace, so their prompts never register otherwise;
  approval covers fetching the named prompt with the shown
  arguments, the content itself is not previewed before a
  model-initiated load; the desktop skills panel does not list
  MCP prompts yet.

## 0.38.0

- Full-screen TUI next-prompt ghost suggestions, mirroring the
  desktop: after a finished turn the empty composer shows a dim
  predicted next prompt instead of the placeholder. Tab or Right
  accepts it into the composer (never auto-submitted), Escape
  dismisses that suggestion, typing clears it, and Enter on an
  empty composer never submits the ghost. A carried-over steer
  prefill or a draft typed during the turn wins over the ghost.
  The local heuristic shows immediately; for live providers a
  background thread then asks the session route to predict and
  swaps the ghost in only while the composer is still empty and
  idle, so the REPL never blocks on the model. The mock provider
  uses the local heuristic only. Turn it off with the
  `next_prompt_suggestions` setting (or
  `STYX_NEXT_PROMPT_SUGGESTIONS=0`); the key is blocked from
  untrusted workspace settings because a live prediction is a
  model call per finished turn. Honest limits: full-screen TUI
  only, the line REPL is unchanged; a model prediction that
  fails or arrives after typing, dismissal, or a newer turn is
  dropped silently and the local heuristic stands.

## 0.37.0

- Desktop next-prompt ghost suggestions: after a task completes,
  the empty composer shows a dim predicted next prompt. Tab
  accepts it into the composer (it is never auto-submitted),
  Escape dismisses it, and typing clears it. A "Next-prompt
  suggestions" checkbox in Settings turns it off. Honest limits:
  live providers (Styx Router, OpenAI-compatible, Anthropic)
  predict through the configured model route, while the mock
  provider uses a small deterministic local heuristic based on
  the last exchange; if the model route fails or returns nothing
  usable, the local heuristic is used instead and the response
  says so. Suggestion generation is read-only and never mutates
  the session.

## 0.36.0

- Granular MCP permission rules: settings rules can now name an
  MCP server and tool and restrict one argument, for example
  deny `mcp__github__create_pull_request(repo:acme*)` or ask
  `mcp__github__merge(repo:acme*)`. Whole-tool
  (`mcp__github__create_pull_request`) and server-wide
  (`mcp__github`) rules work too, and wildcards in server/tool
  names are allowed in deny/ask rules. Parameter rules are
  deny/ask only: an allow rule with a parameter specifier, or with
  a wildcard server/tool, is rejected with a settings warning
  instead of silently dropped, so a pattern can restrict a call
  but never pre-authorize one. Invalid permission rules of any
  kind now surface as settings warnings.
- MCP rules merge with legacy `mcp_call(tool_name)` rules under
  one deny-over-ask-over-allow precedence: a parameter deny blocks
  before any approval prompt, and a parameter ask forces exact
  approval even over a legacy allow. Server/tool names match
  exactly (case-sensitive, underscores kept); the parameter glob
  is lexical and case-sensitive, matching strings as-is, JSON
  spellings for booleans/null/numbers, any list element, and
  nested object values. Rule-evaluation errors fail closed.

## 0.35.0

- ACP sessions are now real conversations: the ACP session id is
  the persisted Styx session id, prompts in one session continue
  the same conversation (prior messages carried over, interrupted
  tool batches repaired, like CLI `sessions resume`), and
  `session/load` is implemented (`loadSession: true`): it replays
  the stored user/agent text as `session/update` chunks, then the
  next prompt continues the conversation, so an editor restart
  can reopen a session by id. A session created through ACP only
  loads with the same `cwd` it was created in; unknown, malformed,
  or aliasing ids are refused, and an unreadable record errors
  instead of being overwritten.
- Honest limits: replay is text only (tool calls/results are not
  re-emitted, images replay as a named placeholder, replay is
  capped at 200k characters), exact approvals never carry over
  between prompts or across a load (an identical action asks
  again), and one writer per session (concurrent processes on
  the same id race last-writer-wins, as with CLI resume).

## 0.34.0

- Desktop Teams panel: roster with roles, shared tasks with
  claim/done, peer mailbox, unread badge, and join/send/add-task
  acting as the active session (read-only without one). Amber
  grammar from 0.33; `/team` in the desktop composer opens it.
- Live peer push: a running session that joined a team receives
  teammate messages at turn boundaries without polling its
  inbox, capped and labelled as peer data, never as user or
  system instructions. The desktop transcript shows each arrival
  as it lands. Delivery marks the message read.


## 0.33.0

- Looks overhaul: `styx run` prints one identity line, the answer
  as markdown, only facts that happened (files, commands,
  failures), and one dim footer. The duplicated usage/cost/
  session/event-log dump is gone from text output (JSON keeps
  every field). REPL turns end with one status line.
- Welcome banner ferry mark redrawn (mast, sail, hull, river);
  desktop shares the CLI amber brand, solid, no gradient, and
  the final answer renders as prose instead of a monospace dump.

## 0.32.0

Vision input:

- Images attach to a user turn on every surface: `styx run
  --image PATH` (repeatable), `/image <path>` in the line REPL
  and full-screen TUI (attaches to the next message, `/image
  clear` drops), ACP image prompt blocks (`data` + `mimeType`,
  capability now advertised), and the desktop composer attach
  button with removable chips (`POST /api/task/start` `images`).
- One canonical part shape (`vision.py`): PNG/JPEG/GIF/WebP
  validated by magic bytes, never by extension, 5 MiB per image
  and 8 per turn. Anthropic routes get base64 image source
  blocks; OpenAI-compatible routes get `image_url` data URLs.
  A model without vision will reject the request and that error
  surfaces as-is; nothing silently drops the picture.
- Image data is stripped before persistence: the session record
  and event log keep only name and media type (`data_omitted`),
  so a resumed session shows an explicit placeholder to the
  model instead of resending megabytes or pretending the image
  was never there. The live conversation keeps the data for the
  current process. Context/compaction accounting charges a
  fixed per-image estimate instead of counting base64 as text.

## 0.31.0

Model-written compaction:

- Stage B compaction summarization is now model-written by
  default (`compaction_summarizer = "model"`): when older turns
  collapse, the session model, or the model named by
  `--compaction-model` / `STYX_COMPACTION_MODEL` on the same
  provider route (mirroring `advisor_model`), receives a bounded
  (24k chars), secret-redacted digest of the old turns only,
  framed as untrusted data, called with no tools, and asked for
  the task, decisions, files, commands, failures, and next steps
  without inventing facts. The summary message keeps the
  `[Compacted conversation summary` header contract and says
  model-written, not verbatim.
- The reply is validated before use: non-empty, at most 8000
  chars, and smaller than the turns it replaces. Any failure
  (provider error, empty/oversize/no-shrink reply, unavailable
  named model) falls back to the existing deterministic
  extractive summary, so compaction never fails or blocks the
  task because the summarizer did. `--compaction-summarizer
  extractive` / `STYX_COMPACTION_SUMMARIZER=extractive` never
  calls a model to compact.
- Only live model providers are called for a summary
  (`supports_model_summary` on the OpenAI-compatible and
  Anthropic providers). Scripted/mock providers consume a queued
  turn per `complete()` call, so automatic compaction never
  spends one; offline and mock runs keep the extractive summary,
  recorded as a `provider_unsupported` fallback.
- The compaction report/event gains `summary_source`
  (`model`/`extractive`/`none`), `summary_model`, and
  `summary_fallback_reason`/`summary_fallback_detail` (category
  plus redacted short detail, never raw secrets). `/compact`
  prints which source was used. Compaction is internal context
  management, not a tool: no hooks, approvals, or recursion, and
  subagents compact the same way as the root session. An
  untrusted workspace cannot set `compaction_summarizer` or
  `compaction_model` through project settings.

## 0.30.0

Dynamic workflows:

- The root session can run a model-authored workflow script with
  the `workflow` tool: restricted Python that orchestrates
  subagents deterministically with `agent()`, `parallel()` fan-out,
  `pipeline()` item/stage flow, `phase()`/`log()` narration, and
  read-only `tool()` calls, plus `args` input and a `result`
  return value. Optional `meta = {"name": ..., "phases": [...]}`
  names the run. Humans use `styx workflow
  list|show|validate|run|resume` and `/workflows [id]` in the
  REPL and full-screen TUI.
- Scripts are AST-allowlisted (no imports, classes, dunder/private
  access, eval/exec/open, or format-string traversal) and run in a
  scrubbed subprocess with restricted builtins and a temporary
  working directory: no direct filesystem, network, environment,
  or secret access. Every agent/tool primitive returns over RPC
  through the normal delegate/tool gates (hooks, permission
  rules, exact approvals, intersected child permissions). Running
  a workflow needs exact approval bound to the script hash unless
  a rule allows it; plan/observe modes keep list/show/validate.
- Runs persist under `<data_dir>/workflows/<id>.json` with phases,
  logs, per-agent steps, and the result. `resume` re-runs the
  stored script and reuses completed agent steps whose spec hash
  still matches, so finished work is not re-spent. Caps: 32 agent
  steps per run (`--workflow-max-agents` /
  `STYX_WORKFLOW_MAX_AGENTS`, `--no-workflows` disables), parallel
  width follows `--max-parallel-children`, overall timeout
  enforced even for scripts that loop without calling primitives.

## 0.29.0

Natural-language cron schedules:

- `styx cron add <job-id> --schedule "every weekday at 9am"` now
  works alongside five-field cron. A deterministic grammar (no
  model call) covers intervals ("every 15 minutes", "every 6
  hours", "hourly"), daily/weekday/weekend/day-list forms with a
  local time ("mondays and fridays at 9:30 pm", "daily at noon"),
  monthly forms ("monthly on the 1st at 9", "on day 15 of every
  month"), and the @daily/@hourly/@weekly/@monthly/@midnight
  aliases. A bare hour means HH:00 local time; no time means
  midnight. Vague wording ("sometimes"), one-shot dates
  ("tomorrow"), and invalid values are rejected with examples,
  never guessed.
- The canonical five-field expression is stored in `schedule`
  (the stored invariant stays strict cron) and the original words
  in `schedule_text`, shown by `styx cron list`. Plain cron jobs
  are unchanged. New `styx cron parse "<text>"` prints the
  canonical expression and next fire without creating a job.

## 0.28.0

Agent teams:

- Sessions can join a named team as named teammates and coordinate
  across terminals, desktop, and gateway through one persisted
  store (`teams.json` in the data dir): the `team` tool offers
  join/leave/list, peer `send` to a teammate or broadcast
  (`to="*"`), `inbox` with read marking, and a shared task list
  (`task_add`, `task_list`, `task_claim`, `task_done`) with claim
  ownership; leaving releases claimed tasks. Humans use
  `styx team list|show|join|send|inbox|tasks` and `/team [name]`
  in the REPL and full-screen TUI.
- Identity is the session: a member name is bound to the session
  that claimed it and cannot be taken over. Peer messages are
  redacted before storage and returned labelled as data from other
  agent sessions, never user instructions; joining grants no
  authority and every session keeps its own hooks, permission
  rules, and exact approvals. Plan/observe modes keep reads
  (list, inbox, task_list) and block mutations. Caps: 32 members,
  500 messages, 200 tasks per team.

## 0.27.0

Advisor consult:

- The root session can consult a second model for advice before a
  consequential decision or when stuck, through the `advisor` tool
  (optional `question`) or `/advisor [question]` in the line REPL
  and full-screen TUI. `--advisor-model` / `STYX_ADVISOR_MODEL`
  names the advisor model on the same provider route; empty
  consults the session model. The advisor receives a bounded,
  redacted digest of the task and recent turns (system messages
  excluded, transcript framed as untrusted data), has no tools,
  and cannot act: its reply returns labelled advisory and the main
  agent decides.
- Consults are capped per session (`--advisor-max-calls` /
  `STYX_ADVISOR_MAX_CALLS`, default 5; 0 disables the tool and
  `/advisor` entirely), are never offered to subagents, and pass
  the same PreToolUse hook and permission-rule gates as `delegate`
  (deny blocks, ask needs exact approval). A provider error or
  empty reply returns a clean error, never fabricated advice, and
  still counts against the cap. The recorded `advisor_consult`
  event carries the model name and question length, not the
  question or advice text. An untrusted workspace cannot pick the
  advisor model or retune the cap through project settings.

## 0.26.0

Desktop model picker:

- The status bar now shows the current model as a button next to
  the provider select, and `/model` opens a real picker instead of
  only focusing the provider dropdown. The list comes from the
  route itself (`GET /api/models` reads the router/OpenAI-compatible
  or Anthropic `/models` endpoint with the environment key; mock is
  built in), the current model is marked, and search filters the
  list. Typing an id the route does not list saves it unverified
  with that warning shown, never as a fake confirmation; an
  unreachable route or a missing Anthropic key says so plainly.
- Choosing a model (`POST /api/model`) persists the provider/model
  pair in desktop settings and applies to the next task, including
  a continued conversation; a running task keeps its model.
  Changing the provider adopts that route's current/default model,
  and a route with no default model (Anthropic, generic
  OpenAI-compatible) opens the picker instead of silently reusing
  the previous route's model. Starting such a route with no model
  chosen is refused up front with a picker hint, and unknown
  providers are refused instead of failing inside the run.
- The status bar and overview now report the effective model
  (saved choice, else `STYX_MODEL`, else the route default), and
  the provider select syncs from saved settings on load.

## 0.25.0

Desktop rewind-to-message and live transcript prose:

- The Review pane checkpoint picker now rewinds the active
  session, not just files: mode select for code + conversation
  (default), code only, conversation only, or code + extractive
  summary, matching CLI `/rewind`. Rows show the recorded
  conversation point (or that none was recorded), newest first.
  `POST /api/session/rewind` plans the conversation first, so a
  missing or stale point refuses before any file is touched;
  confirm is required and rewind is refused while a task runs.
  The full transcript stays in the session event log.
- Assistant prose now renders live in the desktop transcript
  while a run streams: deltas grow one Styx row and the final
  message replaces it, instead of raw event rows with JSON
  details.

## 0.24.0

Desktop conversation continuation:

- The desktop composer now continues the active session instead
  of starting a fresh one per task. The server tracks the active
  session, `POST /api/task/start` accepts `continue` or an explicit
  `session_id` (unknown ids are a 404, never a silent fresh start),
  and continuation mirrors CLI `sessions resume`: stored messages
  are repaired and handed to the runtime as the conversation the
  new task extends, in the same session record.
- New session clears the active conversation
  (`POST /api/session/new`); opening a sidebar session makes it
  active and renders its user/assistant transcript, so the next
  composer task continues that conversation. Workspace and
  profile switches clear the active session.
- The status bar shows the live runtime version instead of a
  stale hard-coded one.

## 0.23.0

Ghost-text autocomplete in the full-screen composer:

- While typing, a dim suggestion completes the line from your
  prompt history (most recent match), or mirrors the highlighted
  slash-palette row while the palette is open. Right-arrow at the
  end of the line or Tab accepts it; Esc dismisses it; typing or
  Backspace recomputes it. The suggestion is display-only until
  accepted and is never submitted as typed text.
- No suggestion while a turn is running (steering text queues
  verbatim), while an approval/question modal is open, while
  browsing history with Up/Down, or in a multiline buffer. Long
  suggestions are cut at the composer box edge.
- Full-screen only; the line REPL keeps readline completion.

## 0.22.0

Mid-turn steering queue:

- Full-screen TUI: the composer stays live while a turn runs.
  Type and press Enter to queue a message; it is delivered to
  the model as a user message at the next turn boundary, and a
  queued message prevents the session ending on a final answer.
  The status row shows the queued count, queued lines appear in
  the scrollback, and Esc/Ctrl-C interrupt the turn without
  losing composer text. Approval and question modals keep
  exclusive keyboard ownership while they are open.
- Slash commands typed while busy are queued as plain-text
  steers for the model; they are not executed mid-turn.
- Runtime: thread-safe `steer()` queue (cap 20 pending),
  `pending_steers()`, drain at the loop top and on a final
  answer, and undelivered steers returned in the result dict as
  `pending_steers`. The CLI carries those over: full-screen
  prefills the composer, the line REPL prints them. Cancellation
  now applies to the run in flight only, so an interrupted REPL
  turn no longer poisons the next one.
- The line REPL has no mid-turn input; steering is full-screen
  only.

## 0.21.0

Stage 26 full-screen TUI grammar (looks parity):

- The full-screen frame now follows the Claude Code / Hermes
  grammar: scrollback, slash palette attached to the composer,
  boxed composer, one status row. The permanent header row is
  gone; identity lives in the welcome banner and the terminal
  title.
- Composer: rounded box with a dim placeholder ("Type a task,
  or / for commands") and the permission mode as a chip in the
  bottom rule, amber only for plan/trusted/accept-edits/
  dont-ask so a non-default mode is visible where you type.
- Busy status: spinner, elapsed clock, "ctrl+c to interrupt",
  and cumulative tokens when known, kept moving by a ticker
  thread during silent model/tool stretches; session status
  (model, mode, context, cost) moves to the right.
- "? for shortcuts" appears exactly once (status row in
  full-screen, composer bottom in the line REPL); it was also
  in the banner. Banner tips now point at `/rewind`.
- The welcome banner keeps its per-part colors in the
  full-screen scrollback (styled segment rows) instead of
  flattening to one style. Amber is reserved for brand, prompt,
  spinner, and selection: palette selection is amber-on-black
  instead of a yellow block, inline code is a quiet chip, and
  unselected slash names are body text.
- Approval/question modals render inside the same composer
  box. Mouse click mapping follows the new gutter.

## 0.20.0

Stage 25 conversation + code rewind:

- `/rewind` with no argument is a numbered picker (newest first,
  label, time, recorded conversation point). `/rewind <n|id>
  [both|code|conversation|summary]` restores files and/or truncates
  the conversation to the checkpoint; summary replaces the tail
  with a deterministic extractive summary. Default is both, and
  both never half-applies: conversation is planned first, files
  stay untouched if it cannot rewind.
- Checkpoints record their conversation point in the session
  (`checkpoint_messages`), so a resumed REPL can still rewind.
  Older checkpoints without a point refuse conversation rewind
  rather than guessing; code-only rewind still works. Truncation
  passes through message repair, so a cut between a tool call and
  its result stays provider-valid. The full transcript remains in
  the session event log.
- Fixed: checkpoint events printed a blank id in the REPL, and
  `state.messages` went stale after compaction reassigned the
  message list.
- CI: delegation budget test wall-clock sanity bound raised
  (windows runner took 39.8s under load; the stopped/time-budget
  assertions are the real check).

## 0.19.0

Stage 24 CLI layout iteration toward Claude Code / Hermes class,
plus Styx ecosystem interconnect:

- Welcome panel is now two-column with the title in the top rule:
  identity, ferryman mark, model/mode/cwd left; tips and session
  commands right, divided by a rule (single column under 76 cols).
- Composer is a bordered box: prompt inside the rule, shortcuts
  hint left and live status (model, mode, context bar) right
  under it, instead of a bare prompt line.
- Tool results drop the check mark (summary only, red x on
  failure), diffs drop the duplicate file/hunk header lines,
  bullets and inline code lose their amber fills, spinner reads
  Thinking with elapsed and interrupt hint, status context gets
  a fill bar.
- `styx connect router [url]` one-shot: discovers a local Styx
  Router (20128, legacy 20127, or STYX_ROUTER_URL), checks
  health and models via /v1/models, reads /api/version, picks
  the served model, and merges provider/base_url/model into the
  shared ~/.styx/settings.json (backup kept, no secret written).
  `styx connect status|models` probe without writing.

## 0.18.0

Stage 23 CLI refinement beyond the 0.17 redesign:

- Assistant markdown renders in the terminal: headings, bold,
  italic, inline code, links, bullets, numbered lists, quotes,
  and fenced code blocks with a language label. Streaming deltas
  render per complete line, so raw `**` markers never flash.
- Diffs get a line-number gutter, single file header, hunk
  context, width truncation, and a `+x -y` count footer.
- Tool cards use pretty names (Read/Edit/Bash/Grep), quoted
  search subjects, corner-branch results with summary and
  elapsed time. Tool results now actually reach the event
  printer (they were recorded but never emitted).
- Working spinner with elapsed seconds in the line REPL,
  clearing on first delta or tool call; approval cards show
  `[1] yes [2] no [3] cancel`; slash palette has a selection
  marker; banner drops its dead rows; full-screen status bar
  is dim text instead of a reversed bar.

## 0.17.0

CLI redesign, Claude Code class terminal UX:

- Compact welcome banner (76 cols, faint border, amber title,
  version right, model/mode/cwd dim) replacing the oversized box.
- User turns render as a full-width grey bar, white text;
  assistant and tool marks are white dots (no tofu glyphs),
  tool names bold with dim subjects, results on a corner branch.
- Diffs get tinted red/green backgrounds; status line is human
  (model, mode, context %, cost when known), no raw key=value.
- Truecolor Darren Labs palette: amber accent, warm text,
  muted/faint greys. NO_COLOR and pipes unchanged.

## 0.16.0

Stage 21 surface parity (Claude Code + Hermes audit):

- Permission modes `accept-edits` (file edits auto-approved,
  bash still exact-approved) and `dont-ask` (never prompt;
  anything not already allowed is denied), with
  `acceptEdits`/`dontAsk` aliases.
- Jupyter notebook reading: `read` renders `.ipynb` cells,
  text outputs, and errors; image/binary outputs are
  placeholders, never base64 dumps.
- Output styles: `--output-style`, `STYX_OUTPUT_STYLE`,
  `styx style list|show`, REPL `/style`; built-ins concise,
  detailed, reviewer, teacher, operator plus custom
  `.styx/output-styles/<name>.md`.
- Session fork: `styx sessions fork <id>` copies history
  under a new id with lineage; approvals do not carry over.
- MCP server mode: `styx mcp serve` exposes read-only
  `styx_read`/`styx_glob`/`styx_grep` over MCP stdio.
- `styx setup` first-run report (read-only, `--write` saves
  suggested config) and `styx update` read-only npm check
  that prints the install command, never installs.
- Dockerfile for a container image (Node wrapper + Python
  core); image publish itself is not automated.

## 0.15.1

- Patch release so plain `npm install -g styx-harness` resolves the latest build.

## 0.15.0

- Full-screen curses TUI (`styx tui`, `repl --fullscreen`) with scrollback, multiline editor, slash palette, mouse, bracketed paste, approval modals; line REPL fallback.
- Marketplace catalog: list/search/install/remove/verify skills, plugins, MCP manifests with checksum pinning and security scan.
- OS computer use tool (opt-in, high-risk exact approval): screenshot, mouse, keyboard, windows across Linux/macOS/Windows backends, dry-run.
- OpenTelemetry OTLP/HTTP JSON export of traces, metrics, logs with redaction, opt-in endpoint.
- Live voice loop: push-to-talk STT to agent to TTS via operator commands or OpenAI-compatible realtime HTTP, voice approval confirmation, doctor.

## 0.14.0

Stage 19 parity push: Claude Code-class terminal UX (ranked
gap 2, TUI/REPL surface).

- New `src/styx_harness/tui.py`: banner box with model,
  workspace, mode, profile; amber ❯ prompt; streaming ⏺
  assistant text; ⏺ tool-call cards with ✓/✗ results;
  colored diffs; approval card with exact command, cwd, why,
  diff, 1/2/3 answer; dim status line; themed slash palette.
- Keyboard: readline history (persisted in styx home), Tab
  slash completion, trailing-backslash multiline, Ctrl-C
  interrupts a turn, Ctrl-D exits.
- Colors only on a real TTY; NO_COLOR or STYX_TUI=0 disables.
  Pipes and CI keep stable plain text.
- Honest limits: line-based REPL, not a full-screen curses
  TUI; no mouse, no inline autocomplete ghost text, no
  mid-turn steering queue yet.
- Verified with 5 new TUI tests plus REPL smoke.

## 0.13.0

Stage 18 parity push: LSP code intelligence (ranked gap 8).

- New `lsp` agent tool and `styx lsp` CLI
  (`src/styx_harness/lsp.py`, `tools/lsp_tool.py`): read-only
  diagnostics, document symbols, definition, references, hover
  via an operator-installed language server over stdio
  (pyright/pylsp, typescript-language-server, gopls,
  rust-analyzer, clangd; `STYX_LSP_<LANG>` override). Styx ships
  and downloads no server; `lsp status` reports discovery
  honestly. Read-only approval class, plan-mode safe,
  subagent-inheritable, path-restriction checked.
- Architecture diagram as showcase SVG with Archify candidate
  JSON (`docs/diagrams/`), embedded in README.
- Benchmark capability probes now report `lsp: true`.
- Verified with 4 new tests (fake LSP server end to end).

## 0.12.0

Stage 17 parity push: ACP server for editors (ranked gap 6,
IDE integration, partially closed).

- New `styx acp` command (`src/styx_harness/acp.py`): an Agent
  Client Protocol agent speaking newline-delimited JSON-RPC 2.0
  over stdio, so ACP clients (Zed, and ACP clients for VS Code
  or JetBrains) can drive Styx. Stdout carries only protocol
  messages; diagnostics go to stderr. Implements `initialize`
  (protocol version 1, honest capabilities), `session/new`
  (cwd validated as an existing directory and used as the
  workspace through the normal `load_config` path),
  `session/prompt` (text blocks, streamed
  `agent_message_chunk` updates, `end_turn` / `cancelled`
  stop reasons, runtime failure as a JSON-RPC error), and
  `session/cancel`. Prompts run on a worker thread so cancel
  and permission responses are processed while a prompt is in
  flight; one prompt at a time per session.
- Exact approvals bridge to the client as
  `session/request_permission` with the exact command or key,
  cwd, risk, and reasons (long values truncated, secret-shaped
  text redacted) and `allow_once` / `reject_once` options.
  Timeout (300 seconds), error, or malformed replies deny:
  approvals fail closed. A cancelled permission outcome
  cancels the prompt.
- Honest limits: text prompt blocks only (no image, audio, or
  embedded context), no `session/load`, each prompt is a fresh
  Styx task so conversation history is not carried between
  prompts yet, and `mcpServers` from `session/new` are accepted
  but not wired (Styx uses its own MCP configuration). Editor
  compatibility is proven at the protocol-shape level by tests,
  not against a live editor yet.
- Benchmark capability probes now report `acp: true`.
- Verified with 17 new tests (full suite 504 green locally):
  initialize shape, cwd validation, prompt streaming and
  no-stream summary fallback, unknown session / no-text
  params, allow / reject / cancelled / malformed / timeout
  permission outcomes against a real write in ask mode, cancel
  and concurrent-prompt rejection against a blocking provider,
  unknown method, malformed line, runtime-failure error
  mapping, and a subprocess smoke test proving stdout is
  protocol-only.

## 0.11.0

Stage 16 parity push: WhatsApp gateway (ranked gap 3, last
adapter; gateway breadth now Telegram, Discord, Slack,
Email, Signal, WhatsApp).

- New WhatsApp adapter over Meta's official WhatsApp
  Business Platform Cloud API: `styx gateway whatsapp
  run|status|pair` with `STYX_WHATSAPP_TOKEN`,
  `STYX_WHATSAPP_PHONE_NUMBER_ID`,
  `STYX_WHATSAPP_VERIFY_TOKEN`, and
  `STYX_WHATSAPP_APP_SECRET` from the environment only.
  Sending posts text to the Graph API messages edge
  (4096-character chunking; the token is refused over plain
  HTTP to non-loopback hosts; Meta error messages are
  scrubbed of secret values). Receiving is a webhook server
  on loopback 127.0.0.1:18767 that answers Meta's
  verification handshake and only accepts POSTs whose
  `X-Hub-Signature-256` HMAC matches the app secret
  (constant-time, before parsing, 1 MiB body cap, ack-first
  dispatch, message-id dedupe for Meta retries). Text and
  interactive button/list replies become core messages;
  statuses and media are skipped, never faked.
- Same allowlist pairing and hash-bound exact approvals as
  every channel; cron delivery accepts `whatsapp:<number>`;
  `styx doctor` reports the four env names present/absent.
- Honest limits: the operator creates the Meta app/business
  account and exposes the webhook at a public HTTPS URL
  (tunnel or reverse proxy); free-form text only sends
  inside Meta's 24-hour customer service window and
  approved templates outside it are not implemented; a
  personal WhatsApp number cannot be driven and no
  unofficial linked-device bridge is bundled.
- Benchmark capability probes now report
  `gateway_whatsapp: true`.
- Verified with 11 new tests (full suite 487 green
  locally): stub Graph send shape/chunking/refusals, error
  scrubbing, handshake and signature accept/reject, pairing,
  allowlist refusal, dedupe, approval-hash flow, real
  loopback webhook server, cron delivery, CLI status/pair,
  secret sentinels absent from status and errors.

## 0.10.0

Stage 15 parity push: `styx doctor` onboarding diagnostics.

- New `styx doctor [--json] [--workspace ...]` command
  (`src/styx_harness/doctor.py`): one ok/warn/fail check per
  subsystem with a concrete fix. Checks Python >= 3.10, Styx
  version, workspace, profile home and data directory
  exist-or-creatable/writable, settings files parsing (invalid
  JSON fails with the path), workspace trust, provider route and
  key-env presence (mock is ok offline; a missing key only warns),
  event-log `integrity_check` plus hash-chain verification,
  sandbox backend availability (fails only when
  `--sandbox-required` and unavailable), browser executable/CDP,
  git, gateway tokens per platform, voice TTS/STT, bounded-memory
  caps, and MCP config shape. Exit 0 when nothing fails, 1 when
  any check fails; `--json` prints `{checks, summary, version}`.
- Doctor is read-only and secret-safe: it creates no directories
  (writability of a missing directory is judged from its nearest
  existing ancestor), opens the event database read-only, launches
  no browser or sandbox probe, touches no network, and reports
  environment variables by name plus present/absent only. Each
  check is isolated: an exception in one becomes a fail entry
  instead of crashing the report.
- Benchmark capability probes now report `doctor: true`.
- Verified with 11 new tests (full suite 476 green locally):
  healthy mock setup exits 0 and creates nothing, invalid
  settings JSON fails with exit 1, missing provider key warns
  without failing, secret sentinel never appears in human or JSON
  output, --json shape, a broken check degrades to a fail entry,
  required-but-unavailable sandbox fails, event-log absent/valid/
  corrupt, memory over cap, and MCP shape problems.

## 0.9.0

Stage 14 parity push: auto mode, classifier-reviewed approvals
(ranked gap 5).

- New `auto` permission mode (`--permission-mode auto`,
  `STYX_PERMISSION_MODE=auto`, desktop mode select, gateway
  pairing): low/medium exact approvals are reviewed by a second
  model call with no tools (`policy/auto_review.py`) before the
  human prompt. `--auto-classifier-model` /
  `STYX_AUTO_CLASSIFIER_MODEL` names a reviewer model on the same
  route; empty reviews with the session provider/model. The
  reviewer can only approve that one exact action or escalate to
  the human path: high risk, permission rule asks, credential
  fills, voice commands, and other force-approval actions never
  reach it, and prohibited commands, outside-workspace paths,
  and rule denies are decided before review. Malformed verdicts,
  reviewer errors, and timeouts escalate; review stops for the
  session after 3 escalations in a row
  (`STYX_AUTO_MAX_CONSECUTIVE_ESCALATIONS`). Every verdict is
  recorded as an `auto_review` event with model and reason.
  Delegation intersects auto between trusted and ask, so a child
  cannot widen into it. Cron still refuses auto unattended.
- Safety fix found while wiring auto: an untrusted workspace
  could select its own permission mode and pre-approve risk
  classes through project settings. `permission_mode`,
  `auto_approve_*`, the reviewer model, sandbox, allow-network,
  and trust keys are now dropped from untrusted project/local
  settings.
- Verified with 15 new tests (full suite 465 green locally):
  scripted reviewer approve/escalate/error paths, high-risk and
  prohibited bash never reviewed, rule-ask skip, delegation
  intersection, untrusted-settings block. Real-model smoke on
  the 9Router fallback (`cbai/deepseek-v4.1-flash`) did not
  complete: full-prompt latency exceeded the 60s provider
  timeout on both shapes; one run reached review and escalated
  on reviewer timeout exactly as designed. No real-model
  auto-approval is claimed. Codex OAuth route still dead (503).
- PARITY-LATEST.md version watch: Claude Code still 2.1.347,
  Hermes still v1.0.4 plus canary.20261215T065603Z-v1.0.4; no
  baseline movement. Benchmark local cells rerun (startup
  0.190s, capability probes now report `auto_mode: true`).

## 0.8.0

Stage 13 parity push: gateway breadth (ranked gap 3, last
named adapter).

- Signal gateway adapter over a local signal-cli-rest-api
  instance with stdlib urllib: `styx gateway signal
  run|status|pair`, number from `STYX_SIGNAL_NUMBER`, API
  base from `STYX_SIGNAL_API_BASE` (default
  http://127.0.0.1:8080). The operator runs and registers
  signal-cli themselves; Styx bundles no Signal registration
  and holds no Signal credentials. Same allowlist pairing,
  per-channel tool restrictions, and hash-bound exact
  approvals as Telegram, Discord, Slack, and Email.
  Receiving polls the receive endpoint (latency bounded by
  the poll interval, no websocket); first poll discards the
  backlog; own, sync, receipt, and typing envelopes are
  skipped; repeats are deduplicated in memory; text only.
  Cron gateway delivery accepts `signal:<recipient>`.
  Verified against a stub signal-cli-rest-api server (14 new
  tests); no live Signal number was available, so no
  live-Signal claim is made.
- PARITY-LATEST.md version watch: Claude Code still 2.1.347;
  Hermes stable still v1.0.4, canary moved to
  canary.20261215T065603Z-v1.0.4; no row status changes.
- Benchmark local cells rerun (startup, capability probes:
  `gateway_signal: true`). Model route probes: Codex OAuth
  route still dead (503); fallback
  `cbai/deepseek-v4.1-flash` timed out at 75s on both
  shapes, so model cells were not rerun.

## 0.7.0

Stage 12 parity push: gateway breadth (ranked gap 3, continued).

- Email gateway adapter over stdlib imaplib/smtplib:
  `styx gateway email run|status|pair`, credentials from
  `STYX_EMAIL_ADDRESS`, `STYX_EMAIL_PASSWORD`,
  `STYX_EMAIL_IMAP_HOST`, `STYX_EMAIL_SMTP_HOST` (optional
  username, ports, SMTP TLS mode, mailbox). Same allowlist
  pairing, per-channel tool restrictions, and hash-bound
  exact approvals as Telegram, Discord, and Slack; approval
  replies are the exact body `approve <hash>` with quoted
  history stripped. Receiving polls one mailbox by IMAP UID
  instead of holding an IDLE connection (latency bounded by
  the poll interval); first poll seeds the cursor and never
  replays history; own, auto-submitted, and DMARC-failed
  mail is skipped. Identity is the sender address, which
  can be spoofed where the receiving provider does not
  enforce SPF/DKIM/DMARC; a dedicated mailbox on an
  enforcing provider is the documented setup. Cron gateway
  delivery accepts `email:<address>`. Verified against stub
  IMAP/SMTP objects (13 new tests); no live mailbox
  credentials were available, so no live-mailbox claim is
  made.
- PARITY-LATEST.md version watch: Claude Code still 2.1.347
  and Hermes still v1.0.4 plus canary; no baseline movement.
- Benchmark local cells rerun (startup, capability probes:
  `gateway_email: true`). Model route probes: Codex OAuth
  route still dead (503, upstream 401); fallback
  `cbai/deepseek-v4.1-flash` answered again (200 on both
  shapes), but model cells were not rerun because the
  gateway change does not touch the model loop.

## 0.6.0

Stage 11 parity push: gateway breadth (ranked gap 3, continued).

- Slack gateway adapter over the Slack Web API with stdlib
  urllib: `styx gateway slack run|status|pair`, token from
  `STYX_SLACK_TOKEN`, polled channels from
  `STYX_SLACK_CHANNELS`. Same allowlist pairing, per-channel
  tool restrictions, and hash-bound in-chat exact approvals as
  Telegram and Discord. Receiving polls
  `conversations.history` for configured channels instead of
  holding a Socket Mode or Events API connection (latency
  bounded by the poll interval; thread replies are not
  polled). The first poll per channel seeds the cursor and
  never replays history as new tasks; bot, subtype, empty,
  and own messages are skipped; HTTP 429 waits the
  server-stated retry delay. Cron gateway delivery accepts
  `slack:<channel_id>` alongside `telegram:<chat_id>` and
  `discord:<channel_id>`. Verified against a stub Slack Web
  API server (13 new tests); no live Slack workspace token
  was available, so no live-workspace claim is made.
- PARITY-LATEST.md baseline refreshed: Claude Code moved to
  2.1.347 (14 Dec 2026); Hermes Agent still v1.0.4 plus
  canary.20261214T150348Z-v1.0.4. No row status changed by
  the 2.1.347 notes.
- Benchmark local cells rerun (startup, capability probes:
  `gateway_slack: true`). Model route probes: Codex OAuth
  route still dead (503); fallback
  `cbai/deepseek-v4.1-flash` timed out at 75s on both shapes
  this run, so model cells were not rerun.

## 0.5.0

Stage 10 parity push: gateway breadth (ranked gap 3).

- Discord gateway adapter over the REST API with stdlib urllib:
  `styx gateway discord run|status|pair`, token from
  `STYX_DISCORD_TOKEN`, polled channels from
  `STYX_DISCORD_CHANNELS`. Same allowlist pairing, per-channel
  tool restrictions, and hash-bound in-chat exact approvals as
  Telegram. Receiving polls configured channels instead of
  holding a gateway websocket (latency bounded by the poll
  interval; the bot needs Discord's Message Content intent).
  The first poll per channel seeds the cursor and never replays
  history as new tasks; bot and empty messages are skipped;
  HTTP 429 waits the server-stated retry delay. Cron gateway
  delivery accepts `discord:<channel_id>` alongside
  `telegram:<chat_id>`.
- PARITY-LATEST.md baseline refreshed: Claude Code still
  2.1.346; Hermes Agent moved to v1.0.4 (14 Dec 2026) plus
  canary.20261214T150348Z-v1.0.4.

## 0.4.0

Stage 9 parity program: audit and benchmark against Claude Code
2.1.346 and Hermes Agent 1.0.3, plus the top feasible fixes.

- PARITY-LATEST.md: feature-by-feature audit from primary
  sources with ranked gaps. bench/: same-task benchmark runner
  and real results (Styx vs Claude Code 2.1.346 vs Hermes 1.0.3,
  one run per cell, route and blockers recorded honestly).
- Credential vault: encrypted-at-rest store in the Styx home,
  `styx vault add|list|remove`, browser `fill_credential` with
  exact approval on every fill; the secret never appears in an
  approval card, log, or tool result.
- Sandbox credential hiding: sandboxed commands cannot read
  SSH/cloud/agent credential paths, secret-shaped environment
  variables are scrubbed, and the policy classifier hard-denies
  credential-path reads.
- Crash-resumable subagents and background tasks: interrupted
  children resume with their stored restrictions as the ceiling.
- Voice seam: `speak`/`transcribe` tools and `styx voice` via
  operator-configured TTS/STT commands, no bundled keys.

## 0.3.0

Stage 8 wrapper stack: the Muse-style product surfaces on the
same runtime, approvals, and event log.

- `todo`: visible working checklist, persisted per session.
- `goal`: durable goals and tracked commitments with an activity
  log (`styx goal list|add|show|log|done|reopen`).
- `artifact`: durable HTML spaces and Markdown documents under
  `.styx/artifacts/`, exact-approved on create and delete,
  verifiable in the browser tool (`styx artifact list|show`).
- `notify`: notification queue for desktop and gateway surfaces
  (`styx notify list`).
- `connector`: operator-defined API connectors from manifests in
  `~/.styx/connectors/`, searched by name, called with exact
  approval, secrets from the environment only
  (`styx connector list|search`).
- `ask_user` is now advertised with structured options; the CLI
  and REPL render numbered choices, free text still works.
- Desktop gains `GET /api/stack` (goals, artifacts,
  notifications, connectors).
- STACK.md maps every Muse wrapper capability to its Styx
  status, including honest non-replications (hosted phone calls,
  wallet payments, editorial feed) and the next stack work:
  credential vault, voice, inline widgets, OS computer use.

## 0.2.0

Stage 7 computer use: the harness drives a real browser and
long-running processes, at the same approval standard as bash.

- `browser` tool over the Chrome DevTools Protocol, standard
  library only (own WebSocket client, no new dependencies):
  navigate, interactive snapshot with stable element refs, click
  and type at real coordinates, press, scroll, wait_for,
  screenshot into the workspace, console and page errors, tabs,
  back/forward/reload, and high-risk evaluate approved per exact
  script. The session persists across tool calls and REPL turns,
  and across desktop tasks.
- Browser sourcing, never faked: launch a system Chrome, Chromium,
  Edge, or Brave headless (headed with `--browser-headed`), attach
  to a running browser with `--browser-cdp-url`, or, in the desktop
  wrapper, launch the bundled Electron as a dedicated browser
  window so desktop installs need no separate browser. No browser
  found is an honest error with the exact fix; `styx browser
  status|check` reports what is usable without launching anything.
- Approvals stay exact and get smoother: snapshot, text,
  screenshot, console, tabs, wait, and scroll are reads (plan and
  observe included); the first navigate to an origin and the first
  interaction there ask once, then that origin stays smooth for
  the session; a new origin asks again. Typed text never enters an
  approval key, card, or log, and password values never appear in
  a snapshot. Private and loopback hosts need the
  `--web-allow-private` operator opt-in; file URLs and screenshots
  stay inside the workspace.
- `process` tool for dev servers and watchers: start, poll new
  output, write to stdin, list, kill. Start goes through the same
  policy classification and exact approval as the same bash
  command, with sandbox and terminal-backend wrapping to match.
  Processes stop when the runtime closes.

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
