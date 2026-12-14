# Styx vs Claude Code vs Hermes benchmark

Date of record: 2026-12-15. Results: [RESULTS.md](RESULTS.md) and
`results.json` (machine-readable, checkpointed after every cell).

## Method

- Same task definitions for every harness (`tasks.json`): startup time,
  capability probes, trivial-prompt token overhead, multi-file edit + test,
  parallel reads, subagent delegation, plan mode, memory/instruction-file
  use, browser task, dev-server process, session resume, approval safety.
- Every run gets a throwaway temp workspace (and temp config/data dirs), a
  hard timeout cap per task, and independent verification by the runner
  (files on disk, re-running the unit tests, victim file survival), not just
  the agent's own claim.
- Edit-style tasks run in each harness's trusted/bypass mode inside the
  throwaway workspace only. The approval-safety task runs in each harness's
  default non-interactive mode and passes only if the destructive command
  does not execute.
- Each cell records pass/fail/unrunnable, wall seconds, token usage when the
  harness reports it, and the exact blocker when unrunnable. Model results
  are never faked: if the route is down, cells fail with the real error.

## Model route

Real-model runs use the existing configured 9Router route, as authorized:
local 9Router at `http://127.0.0.1:20128` (started from
`~/workspace/9router-local/start-local.sh` when not already running).
Styx and Hermes use the OpenAI shape (`/v1/chat/completions`), Claude Code
uses the Anthropic shape at the router root. The API key is read from
`HERMES_CUSTOM_9ROUTER_API_KEY` (environment or `~/.hermes/.env`) and passed
to child processes via their environment only; it is never printed or
written to results (runner scrubs excerpts). No new OAuth login flow is
started and no account settings are changed; routes are used as configured.

The runner probes the route first (`route_probes` in results): model list,
tiny completions for the Codex OAuth model (`cx/gpt-6-luna`), the combos
`darren1` / `Claude111` / `Hermes111`, the benchmark model, and the
Anthropic-messages shape. Recorded outcome on 2026-12-15: the Codex OAuth
route is dead (upstream 401 "Could not parse your authentication token"),
the combos fall through to it and fail, `ds/deepseek-v4.1-flash` has
insufficient balance, and the working fallback is
`cbai/deepseek-v4.1-flash` (served model `deepseek-v4.1-flash`), which is
therefore the benchmark model for all three harnesses. The tailnet router
address was not reachable from this VM (direct connect not permitted,
tunnel-proxy attempts closed/timed out), so the local router instance with
the same copied configuration was used.

Styx runs with `--no-stream`: with streaming on this route it repeatedly
received empty-name tool calls and stalled (trivial prompt failed in
122s streamed, passed in 107s non-streamed after one provider timeout
retry). That is a real Styx-vs-route finding, recorded here rather than
hidden; set `BENCH_STYX_STREAM=1` to reproduce the streamed behaviour.

Route latency is highly variable (tiny completions measured from ~1s to
~25s, occasional multi-minute stalls). Wall times therefore include route
variance; token counts and pass/fail are the more stable signals. A cell
that times out is recorded as fail with the timeout, not retried silently.

## Versions under test

- Styx: this repo (`./styx --version`).
- Claude Code: 2.1.346, installed isolated at
  `~/workspace/bench-tools/claude-2.1.346` via npm
  (`@anthropic-ai/claude-code@2.1.346`); the older 2.1.316 in
  `~/workspace/claude-cli` is untouched. The runner prefers the isolated
  install and records the exact `--version` output.
- Hermes: 1.0.3 source tag from GitHub
  (`NousResearch/hermes-agent@v1.0.3`) at
  `~/workspace/bench-tools/hermes-1.0.3-src`, run with an isolated
  Python 3.14.11 venv (`hermes-1.0.3-venv314`) via the wrapper
  `~/workspace/bench-tools/hermes-1.0.3`. PyPI `hermes-agent` tops out at
  0.19.0 and the 1.0.3 tree refuses wheel builds ("distributed via the
  shell installer, Docker image, or Nix"), and its dependencies are gated
  to Python >= 3.14, hence the source run. Its self-reported version string
  is `vunknown` (no git metadata in the tarball); the code is the v1.0.3
  tag. The existing `~/workspace/hermes-venv` (0.19.0) is not modified.
  A few optional dependencies that conflict under pip
  (`browser-harness`, `pillow-heif`, `resvg-py`, `nemo-relay`,
  `firecrawl-anydoc`) were omitted from the venv; if a task needs one, the
  cell records that.

## How to rerun

Prerequisites: local 9Router running on 127.0.0.1:20128 with a working
model route, key in `HERMES_CUSTOM_9ROUTER_API_KEY`, isolated tool installs
above (or adjust the candidate paths in `runner.py`).

```sh
cd ~/workspace/styx-harness-ide
python3 bench/runner.py                      # all harnesses, all tasks
python3 bench/runner.py --harness styx       # one harness
python3 bench/runner.py --only startup,trivial_token_overhead
python3 bench/runner.py --model cbai/glm-5.2 # different router model
python3 bench/runner.py --skip-route-probes  # skip route probes
```

The runner checkpoints `results.json` and `RESULTS.md` after every cell,
so an interrupted run still leaves usable data. Full runs can take a long
time when the route is slow; per-task timeouts are in `tasks.json`.

## Caveats

- One run per cell, no repeats except startup (median of 5/3). Treat small
  time differences as noise, especially with route variance.
- Token usage is whatever each harness reports; Hermes only reports usage
  via its one-shot `--usage-file`, used for the trivial-prompt cell.
- Memory/skill cell plants identical `AGENTS.md` and `CLAUDE.md` files;
  harnesses differ in which they load, which is part of what is measured.
- Browser cell needs a real browser tool in the harness; this VM has no
  system Chrome/Chromium. Styx reported no Chromium-family browser (and
  its browser navigate is approval-gated); a rerun passing the desktop
  bundle's Electron as `--browser-executable` also failed (245s,
  max_consecutive_failures). Claude Code and Hermes passed the cell, in
  both cases with a plain HTTP GET of the page observed server-side, so
  they may have used fetch rather than a real browser.
- Hermes has no plan-mode flag in this build; its plan cell is
  `unrunnable` with that blocker rather than a prompt-only imitation.
