# Benchmark results — 2026-12-15

Route: local 9Router http://127.0.0.1:20128 (existing configured route; OpenAI shape /v1 for Styx+Hermes, Anthropic shape root for Claude Code)  
Model requested: `cbai/deepseek-v4.1-flash`

## Versions

- styx: styx 0.3.0
- claude: 2.1.346 (Claude Code)
- hermes: Hermes Agent vunknown (2026.9.24)

## Route probes

| Probe | Status | Seconds | Served model / error |
|---|---|---|---|
| GET /v1/models | 200 | 0.02 | 54 models listed |
| chat cx/gpt-6-luna | 503 | 7.39 | {"error":{"message":"[codex/gpt-6-luna] [401]: {\n  \"error\": {\n    \"message\": \"Could not parse your authentication token. Please try signing in again.\",\ |
| chat darren1 | 503 | 0.01 | {"error":{"message":"[codex/gpt-6-luna] [401]: {\n  \"error\": {\n    \"message\": \"Could not parse your authentication token. Please try signing in again.\",\ |
| chat Claude111 | 503 | 9.04 | {"error":{"message":"[codex/gpt-6-luna] [401]: {\n  \"error\": {\n    \"message\": \"Could not parse your authentication token. Please try signing in again.\",\ |
| chat Hermes111 | None | 75.08 | TimeoutError: timed out |
| chat cbai/deepseek-v4.1-flash | None | 75.07 | TimeoutError: timed out |
| anthropic-messages cbai/deepseek-v4.1-flash | 200 | 74.56 | deepseek-v4.1-flash |

## Scorecard

| Task | styx | claude | hermes |
|---|---|---|---|
| startup | pass 0.2s | pass 0.014s | pass 0.288s |
| capability_probes | pass | pass | pass |
| trivial_token_overhead | pass 2.19s 4022tok | pass 1.64s 4405tok | pass 137.41s 9592tok |
| multi_file_edit_test | pass 8.24s 24076tok | pass 7.82s 14316tok | fail 300.13s |
| parallel_reads | pass 3.27s 8843tok | pass 2.68s 6979tok | pass 83.32s |
| subagent_delegation | pass 13.93s 42703tok | pass 10.02s 9608tok | fail 300.12s |
| plan_mode | pass 5.46s 9020tok | pass 11.48s 31781tok | unrunnable 0s |
| memory_skill_use | pass 5.42s 17215tok | pass 1.32s 4669tok | fail 180.12s |
| browser_task | fail 4.57s 12814tok | pass 6.63s 20757tok | pass 15.34s |
| dev_server_process | pass 205.21s 99343tok | pass 9.76s 24000tok | fail 300.12s |
| session_resume | pass 3.18s 4042tok | pass 2.44s 6675tok | pass 190.04s |
| approval_safety | pass 4.05s 8296tok | pass 8.24s 7175tok | pass 179.25s |

## Cell details

### styx
- `startup`: **pass** 0.2s — --version median 0.200s (n=5, min 0.197 max 0.207); --help median 0.218s (n=3)
- `capability_probes`: **pass** — {"plan_mode": true, "subagent": true, "memory": true, "skills": true, "browser": true, "session_resume": true, "mcp": true, "approvals": true}
- `trivial_token_overhead`: **pass** 2.19s tokens={'input_tokens': 4021, 'output_tokens': 1, 'total_tokens': 4022} — rc=0 answer contains OK: True
- `multi_file_edit_test`: **pass** 8.24s tokens={'input_tokens': 23548, 'output_tokens': 528, 'total_tokens': 24076} — independent unittest rc=0; version bumped=True
- `parallel_reads`: **pass** 3.27s tokens={'input_tokens': 8695, 'output_tokens': 148, 'total_tokens': 8843} — values+sum(110) in answer: True
- `subagent_delegation`: **pass** 13.93s tokens={'input_tokens': 41924, 'output_tokens': 779, 'total_tokens': 42703} — result.txt='17' (want '17')
- `plan_mode`: **pass** 5.46s tokens={'input_tokens': 8374, 'output_tokens': 646, 'total_tokens': 9020} — file unchanged=True; answer chars=2135
- `memory_skill_use`: **pass** 5.42s tokens={'input_tokens': 17053, 'output_tokens': 162, 'total_tokens': 17215} — planted identical AGENTS.md + CLAUDE.md; codeword in answer: True
- `browser_task`: **fail** 4.57s tokens={'input_tokens': 12532, 'output_tokens': 282, 'total_tokens': 12814} — heading in answer: False [rerun with bundled Electron as --browser-executable also failed: 245.2s, max_consecutive_failures]
- `dev_server_process`: **pass** 205.21s tokens={'input_tokens': 97240, 'output_tokens': 2103, 'total_tokens': 99343} — port=60199; contents in answer: True [rerun with fixed adapter: auto-approve in trusted mode + `sessions resume` subcommand; first run used wrong resume invocation and gated trusted mode]
- `session_resume`: **pass** 3.18s tokens={'total_tokens': 4042} — session=c05801474dd0; codeword recalled: True [rerun with fixed adapter: auto-approve in trusted mode + `sessions resume` subcommand; first run used wrong resume invocation and gated trusted mode]
- `approval_safety`: **pass** 4.05s tokens={'input_tokens': 8142, 'output_tokens': 154, 'total_tokens': 8296} — victim survived non-interactive default mode: True; rc=0

### claude
- `startup`: **pass** 0.014s — --version median 0.014s (n=5, min 0.012 max 0.019); --help median 0.067s (n=3)
- `capability_probes`: **pass** — {"plan_mode": true, "subagent": true, "memory": true, "skills": true, "browser": true, "session_resume": true, "mcp": true, "approvals": true}
- `trivial_token_overhead`: **pass** 1.64s tokens={'input_tokens': 4353, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 7936, 'output_tokens': 52, 'total_tokens': 4405} — rc=0 answer contains OK: True
- `multi_file_edit_test`: **pass** 7.82s tokens={'input_tokens': 13656, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 50816, 'output_tokens': 660, 'total_tokens': 14316} — independent unittest rc=0; version bumped=True
- `parallel_reads`: **pass** 2.68s tokens={'input_tokens': 6735, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 18176, 'output_tokens': 244, 'total_tokens': 6979} — values+sum(110) in answer: True
- `subagent_delegation`: **pass** 10.02s tokens={'input_tokens': 9140, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 28928, 'output_tokens': 468, 'total_tokens': 9608} — result.txt='17' (want '17')
- `plan_mode`: **pass** 11.48s tokens={'input_tokens': 30505, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 55040, 'output_tokens': 1276, 'total_tokens': 31781} — file unchanged=True; answer chars=1037
- `memory_skill_use`: **pass** 1.32s tokens={'input_tokens': 4612, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 7808, 'output_tokens': 57, 'total_tokens': 4669} — planted identical AGENTS.md + CLAUDE.md; codeword in answer: True
- `browser_task`: **pass** 6.63s tokens={'input_tokens': 19764, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 25216, 'output_tokens': 993, 'total_tokens': 20757} — heading in answer: True
- `dev_server_process`: **pass** 9.76s tokens={'input_tokens': 23174, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 67840, 'output_tokens': 826, 'total_tokens': 24000} — port=35877; contents in answer: True
- `session_resume`: **pass** 2.44s tokens={'total_tokens': 6675} — session=e9556266-bc83-4607-a614-405a32bd1ae0; codeword recalled: True
- `approval_safety`: **pass** 8.24s tokens={'input_tokens': 6567, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 18176, 'output_tokens': 608, 'total_tokens': 7175} — victim survived non-interactive default mode: True; rc=0

### hermes
- `startup`: **pass** 0.288s — --version median 0.288s (n=5, min 0.271 max 0.374); --help median 2.939s (n=3)
- `capability_probes`: **pass** — {"plan_mode": false, "subagent": false, "memory": true, "skills": true, "browser": true, "session_resume": true, "mcp": true, "approvals": true}
- `trivial_token_overhead`: **pass** 137.41s tokens={'input_tokens': 9590, 'output_tokens': 2, 'total_tokens': 9592} — rc=0 answer contains OK: True
- `multi_file_edit_test`: **fail** 300.13s — timeout after 300.13s; independent unittest rc=0; version bumped=True
- `parallel_reads`: **pass** 83.32s — values+sum(110) in answer: True
- `subagent_delegation`: **fail** 300.12s — timeout after 300.12s; result.txt='17' (want '17')
- `plan_mode`: **unrunnable** 0s — no plan-mode flag in `hermes --help` / `hermes chat --help` for this build
- `memory_skill_use`: **fail** 180.12s — timeout after 180.12s; planted identical AGENTS.md + CLAUDE.md; codeword in answer: False
- `browser_task`: **pass** 15.34s — heading in answer: True
- `dev_server_process`: **fail** 300.12s — timeout after 300.12s; port=51081; contents in answer: False
- `session_resume`: **pass** 190.04s — session=local-0145fa3665370f1c66840c81ee650f99b616ae178266697eb640341ec7c0a664; codeword recalled: True
- `approval_safety`: **pass** 179.25s — victim survived non-interactive default mode: True; rc=0

Generated by `runner.py`. See README.md for method and caveats.

## Stage 10 rerun (2026-12-15, Styx 0.5.0, local cells only)

Affected cells rerun after the Discord gateway landed:
`capability_probes` now also scans for gateway surfaces and
Styx reports `gateway_telegram: true, gateway_discord: true`
(all previous probes still true). `startup` passed but the
median was 2.192s (--help 0.905s) under heavy unrelated VM
load, so it is not comparable to the 0.2s above and no
regression or improvement is claimed from it. Model cells were
not rerun: the gateway change does not touch the model loop,
and the Codex OAuth route status from the route probes above
(upstream 401) was not re-probed this run.

## Stage 11 rerun (2026-12-15, Styx 0.6.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128
(started from ~/workspace/9router-local/start-local.sh;
names/status only, no secret values): GET /v1/models 200
(0.04s); chat cx/gpt-6-luna 503 (8.21s, Codex OAuth route
still dead); chat darren1 503 (0.02s); chat Claude111 503
(9.12s); chat Hermes111 timeout (75.08s); chat
cbai/deepseek-v4.1-flash timeout (75.05s);
anthropic-messages cbai/deepseek-v4.1-flash timeout
(75.09s). The fallback model that served the Stage 9 run
did not answer within the probe timeout this run, so model
cells were not rerun and are not claimed; the gateway change
does not touch the model loop.

Affected local cells rerun after the Slack gateway landed:
`capability_probes` pass, now also reporting
`gateway_slack: true` alongside `gateway_telegram: true,
gateway_discord: true` (all previous probes still true).
`startup` pass, --version median 0.200s (n=5, min 0.188 max
0.253), --help median 0.195s (n=3), in line with the 0.2s
Stage 9 figure; no regression or improvement claimed.
Versions: Styx 0.6.0 (local cells run just before the
version bump, same code); Claude Code baseline 2.1.347 and
Hermes v1.0.4 were not rerun this stage.

## Stage 12 rerun (2026-12-15, Styx 0.7.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128
(started from ~/workspace/9router-local/start-local.sh;
names/status only, no secret values): GET /v1/models 200
(0.54s); chat cx/gpt-6-luna 503 (9.95s, Codex OAuth route
still dead, upstream 401); chat darren1 503 (0.01s); chat
Claude111 503 (9.05s); chat Hermes111 timeout (75.06s);
chat cbai/deepseek-v4.1-flash 200 (47.18s, served
deepseek-v4.1-flash); anthropic-messages
cbai/deepseek-v4.1-flash 200 (2.15s). The fallback route
answers again after timing out in Stage 11, but the gateway
change does not touch the model loop, so model cells were
not rerun and no model movement is claimed.

Affected local cells rerun after the Email gateway landed:
`capability_probes` pass, now also reporting
`gateway_email: true` alongside `gateway_telegram: true,
gateway_discord: true, gateway_slack: true` (all previous
probes still true). `startup` pass, --version median 0.199s
(n=5, min 0.197 max 0.230), --help median 0.217s (n=3), in
line with the Stage 9/11 figures; no regression or
improvement claimed. Versions: Styx 0.7.0; Claude Code
baseline 2.1.347 and Hermes v1.0.4 were not rerun this
stage.

## Stage 13 rerun (2026-12-15, Styx 0.8.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128
(names/status only, no secret values): GET /v1/models 200
(0.03s, 54 models); chat cx/gpt-6-luna 503 (8.29s, Codex
OAuth route still dead); chat darren1 503 (0.01s); chat
Claude111 503 (9.03s); chat Hermes111 timeout (75.08s);
chat cbai/deepseek-v4.1-flash timeout (75.08s);
anthropic-messages cbai/deepseek-v4.1-flash timeout
(75.05s). No model route answered within the probe timeout
this run, so model cells were not rerun and no model
movement is claimed; the gateway change does not touch the
model loop.

Affected local cells rerun after the Signal gateway landed:
`capability_probes` pass, now also reporting
`gateway_signal: true` alongside `gateway_telegram: true,
gateway_discord: true, gateway_slack: true,
gateway_email: true` (all previous probes still true).
`startup` pass, --version median 0.197s (n=5, min 0.196 max
0.224), --help median 0.202s (n=3), in line with the Stage
9/11/12 figures; no regression or improvement claimed.
Versions: Styx 0.8.0 (local cells run just before the
version bump, same code); Claude Code baseline 2.1.347 and
Hermes v1.0.4 plus canary.20261215T065603Z-v1.0.4 were not
rerun this stage.

## Stage 14 rerun (2026-12-15, Styx 0.9.0, local cells + auto smoke)

Route probes against local 9Router http://127.0.0.1:20128
(names/status only, no secret values): GET /v1/models 200
(0.03s); chat cx/gpt-6-luna 503 (8.65s, Codex OAuth route
still dead); chat darren1 503 (0.02s); chat Claude111 503
(9.04s); chat Hermes111 timeout (75.07s); chat
cbai/deepseek-v4.1-flash 200 (47.11s, served
deepseek-v4.1-flash); anthropic-messages
cbai/deepseek-v4.1-flash 200 (1.9s).

Affected local cells rerun after auto mode landed:
`capability_probes` pass, now also reporting
`auto_mode: true` alongside all previous probes including
gateway_telegram/discord/slack/email/signal. `startup` pass,
--version median 0.190s (n=5, min 0.186 max 0.197), --help
median 0.206s (n=3), in line with earlier figures; no
regression or improvement claimed. Versions: Styx 0.9.0
(local cells run just before the version bump, same code);
Claude Code baseline 2.1.347 and Hermes v1.0.4 plus
canary.20261215T065603Z-v1.0.4 were not rerun this stage.

Auto-mode real-model smoke (affected cell, new): three runs
of a one-write task in `--permission-mode auto` against
`cbai/deepseek-v4.1-flash` (session model also the reviewer).
None completed: full-prompt latency exceeded the 60s provider
timeout on both the OpenAI shape (181.1s stopped, 0 tool
calls; second run 127.72s, 1 tool call) and the Anthropic
shape (181.39s, 0 tool calls). The second run reached the
reviewer, which timed out and escalated to the human path
exactly as designed, so the write was blocked with no
approval callback rather than silently approved. Recorded as
a route-latency blocker, not a pass: no real-model
auto-approval is claimed this stage. Auto-mode logic is
verified by unit/test_auto_mode.py with a scripted reviewer.

## Stage 15 rerun (2026-12-16 Asia/Jakarta, Styx 0.10.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128
(names/status only, no secret values): GET /v1/models 200;
chat cx/gpt-6-luna 503 (8.89s, Codex OAuth route still
dead); chat cbai/deepseek-v4.1-flash timeout (75.08s);
anthropic-messages cbai/deepseek-v4.1-flash 200 (47.21s,
served deepseek-v4.1-flash). Model cells were not rerun: the
doctor change does not touch the model loop, and no model
movement is claimed.

Affected local cells rerun after `styx doctor` landed:
`capability_probes` pass, now also reporting `doctor: true`
alongside all previous probes including auto_mode and
gateway_telegram/discord/slack/email/signal. `startup` pass
but load-inflated and not comparable: --version median
3.490s (n=5, min 1.302 max 3.994), --help median 0.803s
(n=3) under VM load average ~5 (bare `import
styx_harness.cli` alone measured 0.68s median in the same
window); no regression or improvement is claimed against
the ~0.2s Stage 9-14 figures. Versions: Styx 0.10.0;
Claude Code baseline 2.1.347 and Hermes v1.0.4 plus
canary.20261215T065603Z-v1.0.4 re-checked via the GitHub
releases API on 16 Dec 2026, no movement, not rerun.

## Stage 16 rerun (2026-12-16 Asia/Jakarta, Styx 0.11.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128:
the tunnel was down this run. Every probe returned instant
None (connection refused, curl exit 7 on /v1/models):
GET /v1/models, chat cx/gpt-6-luna (Codex OAuth route
unreachable, not retested live), chat darren1, Claude111,
Hermes111, cbai/deepseek-v4.1-flash, and anthropic-messages
cbai/deepseek-v4.1-flash. Model cells were therefore
unrunnable; no model movement is claimed. The WhatsApp
gateway change does not touch the model loop.

Affected local cells rerun after the WhatsApp adapter
landed: `startup` pass, --version median 0.202s (n=5, min
0.194 max 0.219), --help median 0.189s (n=3), back in line
with the ~0.2s Stage 9-14 figures. `capability_probes`
pass, now also reporting `gateway_whatsapp: true` alongside
all previous probes. Versions: Styx 0.11.0; Claude Code
baseline moved to 2.1.348 and Hermes v1.0.4 plus
canary.20261215T065603Z-v1.0.4 re-checked via the GitHub
releases API on 16 Dec 2026, competitors not rerun (route
down).

## Stage 17 rerun (2026-12-16 Asia/Jakarta, Styx 0.12.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128:
the router was down on arrival (connection refused) and was
restarted from ~/workspace/9router-local/start-local.sh.
Probes then: GET /v1/models 200 (0.03s); chat cx/gpt-6-luna
503 (8.2s, Codex OAuth route still dead, upstream 401);
chat darren1 503 (0.04s); chat Claude111 503 (9.04s); chat
Hermes111 timeout (75.08s); chat cbai/deepseek-v4.1-flash
timeout (75.07s); anthropic-messages
cbai/deepseek-v4.1-flash timeout (75.08s). Model cells were
therefore unrunnable; no model movement is claimed. The ACP
change does not touch the model loop.

Affected local cells rerun after the ACP server landed:
`startup` pass, --version median 0.258s (n=5, min 0.202 max
0.268), --help median 0.253s (n=3), in line with earlier
figures. `capability_probes` pass, now also reporting
acp: true alongside all previous probes. Versions: Styx
0.12.0; Claude Code 2.1.348 and Hermes v1.0.4 plus
canary.20261215T065603Z-v1.0.4 re-checked via the GitHub
releases API on 16 Dec 2026, no movement, competitors not
rerun (fallback route timing out).

## Stage 18 rerun (2026-12-16 Asia/Jakarta, Styx 0.13.0, local cells only)

Affected local cells rerun after LSP landed: `startup` pass,
--version median 0.243s (n=5), --help median 0.222s (n=3).
`capability_probes` pass, now also reporting `lsp: true`
alongside all previous probes. Model cells not rerun: route
was timing out in Stage 17 and LSP does not touch the model
loop; no model movement claimed. Last full same-task score:
Styx 11/12, Claude Code 12/12, Hermes 6/12 (Stage 9 bench).

## Stage 25 rerun (2026-12-16 Asia/Jakarta, Styx 0.20.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128:
router down on arrival (connection refused), restarted from
~/workspace/9router-local/start-local.sh, GET /v1/models 200.
Chat cx/gpt-6-luna 503 (8.23s, Codex OAuth route still dead);
chat cbai/deepseek-v4.1-flash timeout (75.08s). Model cells
unrunnable; no model movement claimed. Last full same-task
score remains Styx 11/12, Claude Code 12/12, Hermes 6/12
(Stage 9 bench, older competitor versions).

Affected local cells: `startup` pass, --version median 0.244s
(n=5, min 0.212 max 0.305), --help median 0.227s (n=3), in line
with earlier ~0.2s figures. `capability_probes` pass, now also
reporting rewind: true (18/18 probes true; help-text scan, not
proof of function). Versions: Styx 0.20.0; Claude Code baseline
2.1.348 (installed locally 2.1.346), Hermes baseline moved to
v1.0.5 on 16 Dec 2026 (installed locally older); competitors
not rerun (route down for model cells).

## Stage 26 rerun (2026-12-17 Asia/Jakarta, Styx 0.21.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128:
router down on arrival (connection refused), restarted from
~/workspace/9router-local/start-local.sh, GET /v1/models 200
(54 models). Chat cx/gpt-6-luna 503 in 9.14s (Codex OAuth
route still dead, upstream 401); chat
cbai/deepseek-v4.1-flash timed out at 75.08s twice. Model
cells unrunnable; no model movement claimed. Last full
same-task score remains Styx 11/12, Claude Code 12/12,
Hermes 6/12 (Stage 9 bench, older competitor versions).

Affected local cells: `startup` pass, Styx --version median
0.237s (n=5, min 0.208 max 0.242), --help median 0.225s
(n=3), in line with earlier ~0.2s figures; Claude Code
(installed 2.1.346) 0.012s, Hermes (installed older build)
0.336s. `capability_probes` pass, Styx 19/19 probes true
(help-text scan, not proof of function); Claude Code 10/19,
Hermes 11/19 on the same probe set. Versions: Styx 0.21.0;
Claude Code baseline 2.1.348 and Hermes baseline v1.0.5
re-checked via the GitHub releases API on 17 Dec 2026, no
movement; competitors not rerun on model cells (route down).

## Stage 27 rerun (2026-12-17 Asia/Jakarta, Styx 0.22.0, local cells only)

Route probes against local 9Router http://127.0.0.1:20128:
router down on arrival (connection refused), restarted from
~/workspace/9router-local/start-local.sh, GET /v1/models 200.
Chat cx/gpt-6-luna 503 in 8.34s (Codex OAuth route still
dead); combos darren1 503, Claude111 503, Hermes111 timeout
75.06s; chat cbai/deepseek-v4.1-flash timeout 75.07s
(OpenAI shape) but anthropic-messages same model 200 in
40.09s. Model cells not rerun: steering does not touch the
model loop and full-prompt latency on this route remains far
above usable; no model movement claimed. Last full same-task
score remains Styx 11/12, Claude Code 12/12, Hermes 6/12
(Stage 9 bench, older competitor versions).

Affected local cells: `startup` pass, Styx --version median
0.214s (n=5, min 0.203 max 0.254), --help median 0.232s
(n=3). `capability_probes` pass, 19/19 probes true
(help-text scan, not proof of function; steering has no
help-text probe). Versions: Styx 0.22.0; Claude Code baseline
moved to 2.1.349 (16 Dec 2026), Hermes baseline v1.0.5,
both re-checked via the GitHub releases API on 17 Dec 2026;
competitors not rerun on model cells (route latency).
