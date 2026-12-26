"""Styx CLI.

Usage:
  styx run --task "Create hello.txt" --workspace ./workspace
  styx repl --workspace ./workspace
  styx repl --continue   (most recent session in this workspace)
  styx repl --resume [session-id]   (pick from recent sessions)
  styx run --task "keep going" --continue
  styx tui --workspace ./workspace   (full-screen; repl --fullscreen too)
  styx demo
  styx sessions list
  styx sessions show <id>
  styx sessions replay <id>
  styx sessions resume <id> --task "continue"
  styx config explain --workspace ./workspace
  styx doctor [--json] --workspace ./workspace
  styx otel status|export|test [--json] [--session ID] [--dry-run]
  styx checkpoints list --workspace ./workspace
  styx checkpoints restore <id> --workspace ./workspace
  styx trust --workspace ./workspace
  styx memory list
  styx memory add --kind preference --text "Use plain language"
  styx memory delete <id>
  styx memory show | inbox | propose --kind memory --text "..."
  styx memory approve <id> | reject <id>
  styx repomap --workspace ./workspace --budget 1024
  styx skills list | show <name>
  styx skills propose --action create --name my-skill \
      --description "..." --body-file skill-body.md
  styx skills inbox | approve <id> | reject <id> | rollback <hash>
  styx skills pin <name> | unpin <name> | restore <name>
  styx inbox list | show <id> | approve <id> | reject <id>
  styx search <query> [--mode discovery|scroll|read|browse]
  styx learn <file|url|session-id> [--name slug]
  styx reflect --session <id>
  styx journey
  styx curator run [--consolidate] [--dry-run] | status
  styx trajectory export <session|all> --out traj.jsonl
  styx memory rollback <ledger-hash>
  styx profile list | create <name> | show [name] | use <name>
  styx profile clone <src> --to <dst> | delete <name> --yes
  styx project add <name> <path> [--description TEXT] [--share a,b] [--all]
  styx project list | show <name>
  styx project share <name> <profile>... | --all
  styx project unshare <name> <profile>... | --all
  styx project remove <name> --yes
  styx cron add <job-id> --schedule "0 9 * * 1" --prompt "..."
  styx cron add <job-id> --schedule "every weekday at 9am" --prompt "..."
  styx cron parse "every weekday at 9am"
  styx cron list | show <id> | remove <id> | enable|disable <id>
  styx cron run-now <id> | tick [--dry-run] | daemon | history
  styx gateway telegram run | status | pair
  styx gateway discord run | status | pair
  styx gateway slack run | status | pair
  styx gateway email run | status | pair
  styx gateway signal run | status | pair
  styx gateway whatsapp run | status | pair
  styx recipe list | show <name> | validate <name> | run <name>
  styx mcp list | health | tools   (tools also lists prompt skills)
  styx plugins list | show <name>
  styx marketplace list | search <query> | install <name[@version]> | remove <name> | verify [name]
  styx marketplace check-updates | update [name] | auto-update [off|check|approve|auto]
  styx context --workspace ./workspace
  styx agents list | show <name>
  styx vault add <name> --origin https://example.com [--username u]
  styx vault list | remove <name>
  styx voice status | doctor [--probe] | live [--max-turns N]
  styx computer status [--backend auto|xdotool|ydotool|pyautogui|cliclick|powershell]
  styx voice speak --text "..." [--out file] | transcribe <file>
  styx background start --task "..." --workspace ./workspace
  styx background list | status <id> | output <id> | cancel <id>
  styx background resume <id> [--task "continue with ..."]
  styx agents resume <child-session-id> [--task "continue"]
  styx workflow list | show <run-id> | validate <file.py>
  styx workflow run <file.py> [--args '{...}'] | resume <run-id>
  styx worktree list | merge <id> [--force] | discard <id>
  styx run --task "..." --output-format json
  styx run --task "..." --output-schema schema.json
  styx acp   (Agent Client Protocol server for editors, stdio)
  styx version

Delegation: the delegate tool runs subagent profiles (explore,
plan, general, plus ~/.styx/agents/*.md and, in a trusted
workspace, <workspace>/.styx/agents/*.md) with fresh context and
permissions intersected with the parent. Only a summary plus
metadata return. isolation=worktree edits land in an isolated
checkout and merge back only through `styx worktree merge`.
Background sessions are detached subprocesses with durable state
under the data dir; they survive this CLI exiting. The code tool
runs a Python script whose tools.* calls return over RPC through
the same approval gates. Headless runs exit 0 only when finished,
1 when stopped, 3 when the output schema is not satisfied after
bounded repair retries.

Settings scopes: ~/.styx/settings.json (user),
<workspace>/.styx/settings.json (project), and
<workspace>/.styx/settings.local.json (local). An untrusted
workspace cannot load project hooks or grant itself permission
allow rules; run `styx trust` once per workspace to trust it.
Permission modes: observe, ask, auto (classifier-reviewed
exact approvals; high risk still asks), trusted, plan.
Sandbox dial:
--sandbox off, workspace-write, or read-only, separate from
approvals. Web tools (web_fetch, web_search) need exact approval
unless a WebFetch(domain) or WebSearch(pattern) allow rule covers
them; private addresses are SSRF-blocked unless --web-allow-private
is given for local development. Search uses STYX_SEARCH_API_URL
plus STYX_SEARCH_API_KEY when set, else a keyless HTML endpoint
that fails honestly when blocked.

Persistence surfaces (Stage 5): isolated profiles (--profile or
STYX_PROFILE on every command; the default profile keeps the
legacy ~/.styx and ./data paths), shared projects (Stage 51:
`styx project` registers a directory owned by one profile and
shared with named profiles or all; visibility only, workspace
trust and approvals still apply), durable cron jobs that run
unattended with exact approvals denied and recorded unless a
narrow allow rule pre-authorizes them, Telegram, Discord,
Slack, email, Signal and WhatsApp gateways with allowlist
pairing and
in-chat exact approvals bound to a hash (tokens from
STYX_TELEGRAM_TOKEN / STYX_DISCORD_TOKEN / STYX_SLACK_TOKEN
only, Discord channels from STYX_DISCORD_CHANNELS, Slack
channels from STYX_SLACK_CHANNELS, email credentials from
STYX_EMAIL_* only, Signal via a locally run
signal-cli-rest-api with the registered number in
STYX_SIGNAL_NUMBER; WhatsApp via Meta's official Cloud
API with STYX_WHATSAPP_TOKEN, STYX_WHATSAPP_PHONE_NUMBER_ID,
STYX_WHATSAPP_VERIFY_TOKEN and STYX_WHATSAPP_APP_SECRET, a
signed webhook behind the operator's public HTTPS URL, and
free-form text only inside Meta's 24-hour window), YAML or
JSON recipes with a deterministic DAG
runner and verifier retries, MCP user/project/local scopes with
whole-entry precedence, limits, env filtering, and HTTP
transport, checksum-pinned subprocess code plugins, and docker
and ssh terminal backends behind the same policy gates.

Learning plane (Stage 4): memory and skill proposals stage in one
unified inbox (`styx inbox`) with provenance and take effect only
on human approval; learning never grants authority. Reflection
(--reflection-mode off|manual|auto, default manual) proposes into
the inbox after a session; `styx search` is FTS5 keyword search
over past sessions with no LLM calls; the curator ages unused
skills (stale, then archived, never deleted) with an append-only
ledger and rollback by hash; `styx learn` distils a file, URL
(through the web_fetch approval gate), or session into a skill
proposal; `styx journey` audits it all; `styx trajectory export`
writes redacted JSONL for evaluation.

The default provider route is the local Styx Router at
http://127.0.0.1:20127/v1, using native tool calling. Native
Anthropic and other OpenAI-compatible endpoints are also available.
`styx demo` always uses the offline mock provider, with no
credentials and no network. API keys come from the environment only:
STYX_API_KEY for the router route, ANTHROPIC_API_KEY for Anthropic.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys

# Allow running from a checkout without installing the package.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src"))

from styx_harness import __version__
from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import (
    DEFAULT_BASE_URL, EFFORT_LEVELS, StyxConfig, apply_config_dict,
    load_config_file, normalize_effort)
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.mock import MockProvider
from styx_harness.models.openai_compatible import OpenAICompatibleProvider
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager

ROUTER_PROVIDERS = ("styx_router", "openai_compatible", "nine_router", "9router")


def _supported_kwargs(factory, candidates: dict) -> dict:
    try:
        parameters = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return dict(candidates)
    return {k: v for k, v in candidates.items() if k in parameters}


def build_provider(config: StyxConfig, mock_script: list[dict] | None = None):
    provider = (config.provider or "styx_router").strip().lower()
    rates = {
        "input_cost_per_million": config.input_cost_per_million_usd,
        "output_cost_per_million": config.output_cost_per_million_usd,
    }
    if provider == "mock":
        # A shared MockProvider instance keeps one script sequence
        # across cron jobs, gateway messages, and recipe steps.
        if mock_script is not None and not isinstance(
                mock_script, list) and hasattr(
                mock_script, "complete"):
            try:
                mock_script.effort = getattr(config, "effort", "")
            except Exception:
                pass
            return mock_script
        return MockProvider(mock_script,
                            effort=getattr(config, "effort", ""))
    if provider in ROUTER_PROVIDERS:
        kwargs = _supported_kwargs(OpenAICompatibleProvider, {
            "stream": config.stream,
            "max_tokens": config.max_tokens,
            "effort": getattr(config, "effort", ""),
            **rates,
        })
        return OpenAICompatibleProvider(
            base_url=config.base_url or DEFAULT_BASE_URL,
            model=config.effective_model(),
            api_key=config.api_key(),
            **kwargs,
        )
    if provider == "anthropic":
        from styx_harness.models.anthropic import AnthropicProvider

        kwargs = _supported_kwargs(AnthropicProvider, {
            "stream": config.stream,
            "max_tokens": config.max_tokens,
            "effort": getattr(config, "effort", ""),
            **rates,
        })
        return AnthropicProvider(
            model=config.model,
            api_key=config.anthropic_api_key(),
            base_url=config.anthropic_base_url,
            **kwargs,
        )
    raise ValueError(
        "unknown provider: %s (use styx_router, openai_compatible, anthropic, or mock)"
        % config.provider)


def _presence_acquire(data_dir, session_id, surface):
    """Register session presence; print the also-open notice.

    Warning only, never blocking: any presence failure returns a
    None handle and the run proceeds exactly as before.
    """
    try:
        from styx_harness.sessions.presence import (
            acquire, format_warnings)

        handle, warnings = acquire(data_dir, session_id, surface)
    except Exception:
        return None
    if warnings:
        print("Styx: %s" % format_warnings(warnings),
              file=sys.stderr)
    return handle


def _presence_release(handle) -> None:
    if handle is not None:
        try:
            handle.release()
        except Exception:
            pass


def _add_continue_resume_args(parser) -> None:
    parser.add_argument(
        "-c", "--continue", dest="continue_session",
        action="store_true",
        help="continue the most recent session in this workspace")
    parser.add_argument(
        "-r", "--resume", dest="resume_session", nargs="?",
        const=True, default="",
        metavar="SESSION_ID",
        help="resume a session by id, or pick from recent "
             "sessions when no id is given")


def _resolve_resume(config, args):
    """Resolve --continue/--resume/--session-id to a prior session.

    Returns (previous_or_None, error_or_None). ``previous`` is the
    full session record to restore; None with no error means start
    fresh. On success config.session_id is set to the resumed id,
    so presence registration and make_runtime see the same record.
    """
    continue_flag = bool(getattr(args, "continue_session", False))
    resume_flag = getattr(args, "resume_session", "")
    explicit = str(getattr(config, "session_id", "") or "")
    if continue_flag and resume_flag:
        return None, "--continue and --resume cannot be combined"
    if not continue_flag and not resume_flag:
        if not explicit:
            return None, None
        # --session-id naming an existing session is a resume;
        # a new id simply starts that session.
        try:
            return SessionManager(config.data_dir).load(explicit), None
        except Exception:
            return None, None
    sessions = SessionManager(config.data_dir)
    if isinstance(resume_flag, str) and resume_flag:
        if explicit and explicit != resume_flag:
            return None, ("--session-id %s conflicts with "
                          "--resume %s" % (explicit, resume_flag))
        try:
            previous = sessions.load(resume_flag)
        except Exception as exc:
            return None, "cannot load session %s: %s" % (
                resume_flag, exc)
        config.session_id = str(previous.get("id") or resume_flag)
        return previous, None
    recent = sessions.recent(limit=10, workspace=config.workspace)
    if not recent:
        return None, ("no previous session for this workspace; "
                      "start one with: styx repl")
    if continue_flag:
        previous = recent[0]
    else:
        # --resume with no id: pick from recent sessions.
        print("Recent sessions:")
        for index, item in enumerate(recent, 1):
            task = " ".join(str(item.get("task") or "").split())
            print("  %d. %s  %s  %s" % (
                index, item.get("id", ""),
                str(item.get("updated_at") or "")[:16],
                task[:60]))
        try:
            choice = input("Resume which session? [1-%d] "
                           % len(recent)).strip()
        except EOFError:
            return None, "no session chosen"
        if not choice.isdigit() or not (
                1 <= int(choice) <= len(recent)):
            return None, "no session chosen"
        previous = recent[int(choice) - 1]
    if explicit and explicit != str(previous.get("id") or ""):
        return None, ("--session-id %s conflicts with the "
                      "session to resume (%s)"
                      % (explicit, previous.get("id", "")))
    config.session_id = str(previous.get("id") or "")
    return previous, None


def _restored_messages(previous):
    """Repaired prior messages for a resumed session (or [])."""
    if not previous:
        return []
    from styx_harness.sessions.manager import repair_messages

    messages, repairs = repair_messages(previous.get("messages"))
    if repairs:
        print("Repaired %d interrupted message(s) from the "
              "previous run" % repairs, file=sys.stderr)
    return messages


def format_status_line(config, runtime, messages=None) -> str:
    """One-line status: model, mode, context estimate, cost.

    Cost is shown only when the provider reported it or local rates
    are configured; otherwise it says unknown, never invented.
    """
    model = config.effective_model() or "not set"
    context = "context ?"
    engine = getattr(runtime, "context_engine", None)
    if engine is not None:
        try:
            current = messages or runtime.state.messages or \
                engine.initial_messages("status",
                                        plan_mode=config.permission_mode == "plan")
            report = engine.report(current, runtime._tool_schemas())
            if report["window_tokens"]:
                context = "context %.1f%%" % (report["fraction"] * 100)
            else:
                context = "context ~%d" % report["total_tokens"]
        except Exception:
            context = "context ?"
    state = getattr(runtime, "state", None)
    if state is not None and getattr(state, "cost_known", False):
        cost = "$%.4f" % state.cost_usd
    else:
        cost = ""
    tokens = ""
    if state is not None and getattr(state, "usage", None):
        total = int(state.usage.get("total_tokens", 0) or 0)
        if total:
            tokens = " tokens %d" % total
    # Stage 62: compact prompt-cache hit rate, only once a
    # provider actually reported cache reads or writes.
    cache = ""
    if state is not None and getattr(state, "usage", None):
        from styx_harness.context_engine import prompt_cache_view

        view = prompt_cache_view(state.usage)
        if view["prompt_total_tokens"] and (
                view["cached_input_tokens"]
                or view["cache_creation_input_tokens"]):
            cache = "cache %d%%" % round(view["hit_rate"] * 100)
    parts = [model, config.permission_mode, context]
    effort = normalize_effort(getattr(config, "effort", "")) or ""
    if effort:
        parts.append("effort %s" % effort)
    # Stage 64: compact standing-goal indicator while a /goal
    # loop is live or parked (never after it is achieved).
    from styx_harness.goal_loop import status_indicator

    goal_indicator = status_indicator(
        (getattr(runtime, "session", None) or {}).get("goal_loop"))
    if goal_indicator:
        parts.append(goal_indicator)
    if cost:
        parts.append(cost)
    if tokens.strip():
        parts.append(tokens.strip())
    if cache:
        parts.append(cache)
    profile = getattr(config, "profile", "default")
    if profile and profile != "default":
        parts.append(profile)
    if engine is not None:
        try:
            oversize = engine.memory.oversize_warnings()
        except Exception:
            oversize = []
        if oversize:
            parts.append("memory over limit")
    return " \u00b7 ".join(parts)


def cli_approval_callback(command_or_key: str, cwd: str, risk: str,
                          reasons: list[str], detail: dict | None = None):
    from styx_harness.tui import Theme, render_approval

    print()
    print(render_approval(Theme(), command_or_key, cwd, risk,
                          reasons, detail))
    answer = input("Approve? [1 yes / 2 no / 3 cancel]: ").strip().lower()
    if answer in ("yes", "y", "1"):
        return True
    if answer in ("cancel", "c", "3"):
        return "cancel"
    return False


def make_runtime(config: StyxConfig, task: str, mock_script: list[dict] | None, interactive: bool,
                 allowed_tools=None, approval_callback=None,
                 extra_allow_rules=None, extra_deny_rules=None,
                 unattended: bool = False, allowed_paths=None,
                 depth: int = 0, system_extra: str = "",
                 parent_session_id: str = "",
                 wake_callback=None, wake_depth: int = 0):
    workspace = WorkspaceManager(config.workspace)
    loaded = getattr(config, "loaded_settings", None)
    if loaded is None:
        from styx_harness.settings import load_settings

        loaded = load_settings(
            workspace.root,
            trust_workspace=config.trust_workspace,
            styx_home=getattr(config, "styx_home", "") or None)
        config.loaded_settings = loaded
    from styx_harness.hooks import HookRunner
    from styx_harness.policy.rules import PermissionRules
    from styx_harness.sandbox import Sandbox

    rules = PermissionRules(
        deny=[rule for rule, _scope in loaded.permissions.get("deny", [])]
        + list(extra_deny_rules or []),
        ask=[rule for rule, _scope in loaded.permissions.get("ask", [])],
        allow=[rule for rule, _scope in loaded.permissions.get("allow", [])]
        + list(extra_allow_rules or []),
    )
    # A malformed rule (e.g. a typo'd deny) must never drop
    # silently: surface it with the other settings warnings.
    loaded.warnings.extend(rules.errors)
    hooks = HookRunner(loaded.hooks, cwd=workspace.root,
                       wake_callback=wake_callback,
                       wake_depth=wake_depth)
    # Stage 5 code plugins: profile plugins always, project
    # plugins only in a trusted workspace, checksum pinned,
    # subprocess hosted. Refusals are warnings, never silent.
    plugin_registry = None
    if getattr(config, "plugins_enabled", True):
        from styx_harness.plugins import PluginRegistry

        plugin_registry = PluginRegistry.discover(
            getattr(config, "styx_home", "") or
            os.path.join(os.path.expanduser("~"), ".styx"),
            workspace=workspace.root,
            trusted=bool(loaded.trusted))
        for warning in plugin_registry.warnings:
            print("Plugins warning: %s" % warning, file=sys.stderr)
        for event, entries in plugin_registry.hook_entries().items():
            for entry in entries:
                hooks._hooks.setdefault(event, []).append(
                    {"matcher": entry["matcher"],
                     "command": entry["command"],
                     "scope": "plugin", "fn": None})
        for warning in plugin_registry.register_into(hooks):
            print("Plugins warning: %s" % warning, file=sys.stderr)
    from styx_harness.sandbox import load_always_approved, parse_ask_paths

    ask_paths, ask_warnings = parse_ask_paths(
        getattr(config, "sandbox_ask_paths", []),
        workspace=workspace.root)
    loaded.warnings.extend(ask_warnings)
    sandbox = Sandbox(mode=config.sandbox, workspace=workspace.root,
                      allow_network=config.allow_network,
                      required=config.sandbox_required,
                      extra_credential_paths=[
                          getattr(config, "styx_home", "") or ""],
                      ask_paths=ask_paths,
                      env_passthrough=getattr(
                          config, "env_passthrough", []) or [],
                      approved_ask_paths=[
                          entry.path for entry in ask_paths
                          if entry.yes_lasts == "always"
                          and entry.path in load_always_approved(
                              config.data_dir)])
    from styx_harness.terminal_backends import TerminalBackend

    backend = TerminalBackend(
        kind=getattr(config, "terminal_backend", "local"),
        docker_image=getattr(config, "docker_image", ""),
        ssh_target=getattr(config, "ssh_target", ""),
        workspace=workspace.root)
    terminal = TerminalTool(workspace, timeout_seconds=config.command_timeout_seconds,
                            max_output_chars=config.max_output_chars,
                            sandbox=sandbox, backend=backend)
    # The runtime approval callback is preferred over the approval
    # manager interactive prompt, so approvals land in the event log.
    # Unattended runs (cron) force medium and high auto-approve
    # off: no callback means exact approvals deny, recorded.
    approvals = ApprovalManager(
        auto_approve_low=config.auto_approve_low,
        auto_approve_medium=False if unattended
        else config.auto_approve_medium,
        auto_approve_high=False if unattended
        else config.auto_approve_high,
        interactive=False)
    policy = PolicyEngine(workspace.root, approvals, allow_network=config.allow_network)
    sessions = SessionManager(config.data_dir)
    session = None
    if config.session_id:
        # An explicit id naming an existing session resumes that
        # record; it must never be overwritten with a blank one
        # (repl --session-id used to lose the conversation before
        # the first turn, and quitting immediately lost it for
        # good). Callers restore messages from the record.
        # Only a genuinely missing file starts a new session: a
        # corrupt one used to fall into the same except branch and
        # be overwritten blank, destroying the only copy. Now it
        # is quarantine-copied and reported, original untouched.
        from styx_harness.sessions.manager import (
            SessionCorruptError, SessionNotFoundError)

        try:
            session = sessions.load(config.session_id)
        except SessionNotFoundError:
            session = None
        except SessionCorruptError as exc:
            from styx_harness.jsonfile import quarantine_file

            try:
                dest = quarantine_file(exc.path, copy=True)
                detail = "a copy was quarantined to %s" % dest
            except OSError as copy_exc:
                detail = "quarantine copy failed (%s)" % copy_exc
            raise SessionCorruptError(
                exc.path,
                "%s; refusing to overwrite it with a blank "
                "session" % detail) from exc
    if session is None:
        session = sessions.new_session(
            task, session_id=config.session_id)
    session["styx_profile"] = getattr(config, "profile", "default")
    session["workspace"] = workspace.root
    sessions.save(session)
    memory_path = os.path.join(config.data_dir, "memory.json")
    memory = JsonMemoryStore(memory_path)
    audit = AuditLogger(os.path.join(config.data_dir, "audit.jsonl"))
    provider = build_provider(config, mock_script)
    from styx_harness.events.store import EventStore

    event_store = EventStore(os.path.join(config.data_dir, "events.sqlite3"))
    checkpoints = None
    if config.checkpoints:
        from styx_harness.checkpoints import CheckpointManager

        checkpoints = CheckpointManager(workspace.root, config.data_dir)
    from styx_harness.context_engine import ContextEngine

    context_engine = ContextEngine(
        workspace.root, config.data_dir, trusted=loaded.trusted,
        settings_values=loaded.values,
        repomap_tokens=config.repomap_tokens,
        window_tokens=config.context_window_tokens,
        enable_skills=config.skills_enabled,
        enable_mcp=config.mcp_enabled,
        styx_home=getattr(config, "styx_home", "") or None,
        mcp_scopes=getattr(loaded, "mcp_servers", None))
    from styx_harness.delegation import ProfileLibrary

    profiles = ProfileLibrary.discover(
        workspace.root, trusted=bool(loaded.trusted),
        styx_home=getattr(config, "styx_home", "") or None)
    for warning in profiles.warnings:
        print("Agents warning: %s" % warning, file=sys.stderr)

    def provider_factory(child_config, profile):
        # A profile model gets its own provider instance; the mock
        # script is one shared sequence, so mock children reuse the
        # parent provider instead of replaying the script.
        if (child_config.provider or "").strip().lower() == "mock":
            return None
        return build_provider(child_config, None)

    style_text = ""
    if getattr(config, "output_style", "default") not in ("", "default"):
        from styx_harness.surface import resolve_output_style
        style_text = resolve_output_style(
            config.output_style, workspace=workspace.root,
            styx_home=getattr(config, "styx_home", "") or "")
    if style_text:
        system_extra = (system_extra + "\n\n" + style_text).strip()
    runtime = AgentRuntime(config, provider, workspace, terminal, policy, sessions,
                           memory, audit, session, event_store=event_store,
                           rules=rules, hooks=hooks,
                           checkpoints=checkpoints, settings=loaded,
                           context_engine=context_engine,
                           profiles=profiles,
                           provider_factory=provider_factory,
                           allowed_tools=allowed_tools,
                           allowed_paths=allowed_paths or [],
                           depth=depth,
                           system_extra=system_extra,
                           parent_session_id=parent_session_id,
                           plugins=plugin_registry)
    if approval_callback is not None:
        runtime.approval_callback = approval_callback
    elif interactive:
        runtime.approval_callback = cli_approval_callback
    return runtime, sessions, memory


# Environment variables that override a config file, mapped to fields.
_ENV_FIELDS = {
    "STYX_WORKSPACE": "workspace",
    "STYX_PROVIDER": "provider",
    "STYX_MODEL": "model",
    "STYX_BASE_URL": "base_url",
    "STYX_API_KEY_ENV": "api_key_env",
    "STYX_ANTHROPIC_API_KEY_ENV": "anthropic_api_key_env",
    "STYX_ANTHROPIC_BASE_URL": "anthropic_base_url",
    "STYX_MAX_TOKENS": "max_tokens",
    "STYX_STREAM": "stream",
    "STYX_MAX_ITERATIONS": "max_iterations",
    "STYX_MAX_CONSECUTIVE_FAILURES": "max_consecutive_failures",
    "STYX_PROVIDER_RETRY_ATTEMPTS": "provider_retry_attempts",
    "STYX_PROVIDER_RETRY_BASE_DELAY_SECONDS":
        "provider_retry_base_delay_seconds",
    "STYX_PROVIDER_RETRY_MAX_DELAY_SECONDS":
        "provider_retry_max_delay_seconds",
    "STYX_PROVIDER_RETRY_MAX_TOTAL_SECONDS":
        "provider_retry_max_total_seconds",
    "STYX_MAX_APPROVALS": "max_approvals",
    "STYX_MAX_SESSION_SECONDS": "max_session_seconds",
    "STYX_COMMAND_TIMEOUT": "command_timeout_seconds",
    "STYX_MAX_OUTPUT_CHARS": "max_output_chars",
    "STYX_MAX_TOOL_CALLS": "max_tool_calls",
    "STYX_MAX_TOTAL_TOKENS": "max_total_tokens",
    "STYX_MAX_COST_USD": "max_cost_usd",
    "STYX_FANOUT_MAX_TOTAL_TOKENS": "fanout_max_total_tokens",
    "STYX_FANOUT_MAX_COST_USD": "fanout_max_cost_usd",
    "STYX_STUCK_REPEAT_LIMIT": "stuck_repeat_limit",
    "STYX_INPUT_COST_PER_MILLION_USD": "input_cost_per_million_usd",
    "STYX_INPUT_COST_PER_MILLION": "input_cost_per_million_usd",
    "STYX_OUTPUT_COST_PER_MILLION_USD": "output_cost_per_million_usd",
    "STYX_OUTPUT_COST_PER_MILLION": "output_cost_per_million_usd",
    "STYX_AUTO_APPROVE_LOW": "auto_approve_low",
    "STYX_AUTO_APPROVE_MEDIUM": "auto_approve_medium",
    "STYX_AUTO_APPROVE_HIGH": "auto_approve_high",
    "STYX_ALLOW_NETWORK": "allow_network",
    "STYX_PERMISSION_MODE": "permission_mode",
    "STYX_EFFORT": "effort",
    "STYX_MARKETPLACE_UPDATE_MODE": "marketplace_update_mode",
    "STYX_MARKETPLACE_UPDATE_CHECK_HOURS":
        "marketplace_update_check_hours",
    "STYX_AUTO_CLASSIFIER_MODEL": "auto_classifier_model",
    "STYX_AUTO_MAX_CONSECUTIVE_ESCALATIONS":
        "auto_max_consecutive_escalations",
    "STYX_ADVISOR_MODEL": "advisor_model",
    "STYX_ADVISOR_MAX_CALLS": "advisor_max_calls",
    "STYX_COMPACTION_SUMMARIZER": "compaction_summarizer",
    "STYX_COMPACTION_MODEL": "compaction_model",
    "STYX_NEXT_PROMPT_SUGGESTIONS": "next_prompt_suggestions",
    "STYX_GOAL_MAX_TURNS": "goal_max_turns",
    "STYX_GOAL_JUDGE_MODEL": "goal_judge_model",
    "STYX_SANDBOX": "sandbox",
    "STYX_SANDBOX_REQUIRED": "sandbox_required",
    "STYX_SANDBOX_ASK_PATHS": "sandbox_ask_paths",
    "STYX_ENV_PASSTHROUGH": "env_passthrough",
    "STYX_TRUST_WORKSPACE": "trust_workspace",
    "STYX_CHECKPOINTS": "checkpoints",
    "STYX_CONTEXT_WINDOW_TOKENS": "context_window_tokens",
    "STYX_REPOMAP_TOKENS": "repomap_tokens",
    "STYX_SKILLS_ENABLED": "skills_enabled",
    "STYX_MCP_ENABLED": "mcp_enabled",
    "STYX_WEB_ALLOW_PRIVATE": "web_allow_private",
    "STYX_SEARCH_API_URL": "search_api_url",
    "STYX_SEARCH_API_KEY_ENV": "search_api_key_env",
    "STYX_SEARCH_URL_TEMPLATE": "search_url_template",
    "STYX_DATA_DIR": "data_dir",
    "STYX_SESSION_ID": "session_id",
    "STYX_DELEGATION_ENABLED": "delegation_enabled",
    "STYX_MAX_DELEGATION_DEPTH": "max_delegation_depth",
    "STYX_MAX_PARALLEL_CHILDREN": "max_parallel_children",
    "STYX_CODE_TOOL_ENABLED": "code_tool_enabled",
    "STYX_WORKFLOWS_ENABLED": "workflows_enabled",
    "STYX_WORKFLOW_MAX_AGENTS": "workflow_max_agents",
    "STYX_REFLECTION_MODE": "reflection_mode",
    "STYX_REFLECTION_MODEL": "reflection_model",
    "STYX_REFLECTION_MIN_TOOL_CALLS": "reflection_min_tool_calls",
    "STYX_CURATOR_STALE_DAYS": "curator_stale_days",
    "STYX_CURATOR_ARCHIVE_DAYS": "curator_archive_days",
    "STYX_TERMINAL_BACKEND": "terminal_backend",
    "STYX_DOCKER_IMAGE": "docker_image",
    "STYX_SSH_TARGET": "ssh_target",
    "STYX_PLUGINS_ENABLED": "plugins_enabled",
    "STYX_BROWSER_ENABLED": "browser_enabled",
    "STYX_BROWSER_EXECUTABLE": "browser_executable",
    "STYX_BROWSER_CDP_URL": "browser_cdp_url",
    "STYX_BROWSER_HEADLESS": "browser_headless",
    "STYX_PROCESS_ENABLED": "process_enabled",
    "STYX_COMPUTER_ENABLED": "computer_enabled",
    "STYX_COMPUTER_BACKEND": "computer_backend",
    "STYX_COMPUTER_DRY_RUN": "computer_dry_run",
    "STYX_VAULT_PASSPHRASE_ENV": "vault_passphrase_env",
    "STYX_VAULT_PASSPHRASE_FILE": "vault_passphrase_file",
    "STYX_VOICE_TTS_COMMAND": "voice_tts_command",
    "STYX_VOICE_STT_COMMAND": "voice_stt_command",
    "STYX_VOICE_TIMEOUT_SECONDS": "voice_timeout_seconds",
    "STYX_VOICE_MIC_COMMAND": "voice_mic_command",
    "STYX_VOICE_SPEAKER_COMMAND": "voice_speaker_command",
    "STYX_VOICE_REALTIME_BASE_URL": "voice_realtime_base_url",
    "STYX_VOICE_REALTIME_API_KEY_ENV": "voice_realtime_api_key_env",
    "STYX_VOICE_REALTIME_STT_MODEL": "voice_realtime_stt_model",
    "STYX_VOICE_REALTIME_TTS_MODEL": "voice_realtime_tts_model",
    "STYX_VOICE_REALTIME_TTS_VOICE": "voice_realtime_tts_voice",
    "STYX_VOICE_RECORD_SECONDS": "voice_record_seconds",
    "STYX_VOICE_PUSH_TO_TALK": "voice_push_to_talk",
    "STYX_VOICE_APPROVAL_CONFIRM": "voice_approval_confirm",
}


def resolve_profile(args=None):
    """The selected Stage 5 profile: --profile, STYX_PROFILE,
    the `styx profile use` pointer, then default."""
    from styx_harness.profiles import ProfileStore

    explicit = getattr(args, "profile", "") if args is not None else ""
    return ProfileStore().resolve(explicit or "")


def load_config(args) -> StyxConfig:
    config = StyxConfig()
    # Profile selection happens before settings: the user settings
    # scope is the profile home. An invalid profile name is a
    # usage error surfaced by the caller paths that catch
    # ValueError; here it falls back to default with a warning so
    # read-only commands still work.
    try:
        profile = resolve_profile(args)
    except ValueError as exc:
        print("Styx: %s; using the default profile" % exc,
              file=sys.stderr)
        from styx_harness.profiles import ProfileStore

        profile = ProfileStore().resolve("default")
    config.profile = profile.name
    config.styx_home = profile.home
    config.profile_record = profile
    # Settings scopes are the base layer: user, then project, then
    # local. An explicit --config file, environment, and CLI flags
    # override them in that order.
    workspace_hint = (getattr(args, "workspace", "")
                      or os.environ.get("STYX_WORKSPACE", "")
                      or config.workspace)
    trust_hint = bool(getattr(args, "trust_workspace", False)) or (
        os.environ.get("STYX_TRUST_WORKSPACE", "").strip().lower()
        in ("1", "true", "yes", "on"))
    try:
        from styx_harness.settings import load_settings

        loaded = load_settings(os.path.abspath(workspace_hint),
                               trust_workspace=trust_hint,
                               styx_home=profile.home)
        config.loaded_settings = loaded
        values = {k: v for k, v in loaded.values.items()
                  if k not in ("permissions", "hooks")}
        sandbox_value = values.pop("sandbox", None)
        if isinstance(sandbox_value, dict):
            if sandbox_value.get("mode"):
                config.sandbox = str(sandbox_value["mode"])
            if "required" in sandbox_value:
                config.sandbox_required = bool(sandbox_value["required"])
            filesystem = sandbox_value.get("filesystem")
            if isinstance(filesystem, dict) and "ask" in filesystem:
                ask = filesystem["ask"]
                config.sandbox_ask_paths = (
                    list(ask) if isinstance(ask, (list, tuple))
                    else [ask])
        elif isinstance(sandbox_value, str):
            config.sandbox = sandbox_value
        config = apply_config_dict(config, values)
    except Exception as exc:  # settings must never block the CLI
        print("Styx: settings load warning: %s" % exc, file=sys.stderr)
    if getattr(args, "config", ""):
        data = load_config_file(args.config)
        config = apply_config_dict(config, data)
    env_config = StyxConfig.from_env()
    for env_name, field_name in _ENV_FIELDS.items():
        if os.environ.get(env_name):
            setattr(config, field_name, getattr(env_config, field_name))
    if getattr(args, "workspace", ""):
        config.workspace = args.workspace
    if getattr(args, "provider", ""):
        config.provider = args.provider
    if getattr(args, "model", ""):
        config.model = args.model
    if getattr(args, "base_url", ""):
        config.base_url = args.base_url
    if getattr(args, "data_dir", ""):
        config.data_dir = args.data_dir
    if getattr(args, "session_id", ""):
        config.session_id = args.session_id
    for field_name in ("max_iterations", "max_tokens", "max_tool_calls",
                       "max_total_tokens", "max_cost_usd",
                       "fanout_max_total_tokens", "fanout_max_cost_usd",
                       "stuck_repeat_limit"):
        value = getattr(args, field_name, None)
        if value is not None:
            setattr(config, field_name, value)
    if getattr(args, "auto_approve_medium", False):
        config.auto_approve_medium = True
    if getattr(args, "auto_approve_high", False):
        config.auto_approve_high = True
    if getattr(args, "allow_network", False):
        config.allow_network = True
    if getattr(args, "no_stream", False):
        config.stream = False
    if getattr(args, "permission_mode", ""):
        config.permission_mode = args.permission_mode
    if getattr(args, "output_style", ""):
        config.output_style = args.output_style
    if getattr(args, "auto_classifier_model", ""):
        config.auto_classifier_model = args.auto_classifier_model
    if getattr(args, "advisor_model", ""):
        config.advisor_model = args.advisor_model
    if getattr(args, "advisor_max_calls", None) is not None:
        config.advisor_max_calls = args.advisor_max_calls
    if getattr(args, "compaction_summarizer", ""):
        config.compaction_summarizer = args.compaction_summarizer
    if getattr(args, "compaction_model", ""):
        config.compaction_model = args.compaction_model
    if getattr(args, "sandbox", ""):
        config.sandbox = args.sandbox
    if getattr(args, "sandbox_required", False):
        config.sandbox_required = True
    if getattr(args, "trust_workspace", False):
        config.trust_workspace = True
    if getattr(args, "web_allow_private", False):
        config.web_allow_private = True
    if getattr(args, "search_api_url", ""):
        config.search_api_url = args.search_api_url
    if getattr(args, "max_delegation_depth", None) is not None:
        config.max_delegation_depth = args.max_delegation_depth
    if getattr(args, "max_parallel_children", None) is not None:
        config.max_parallel_children = args.max_parallel_children
    if getattr(args, "no_delegation", False):
        config.delegation_enabled = False
    if getattr(args, "no_code_tool", False):
        config.code_tool_enabled = False
    if getattr(args, "no_workflows", False):
        config.workflows_enabled = False
    if getattr(args, "workflow_max_agents", None) is not None:
        config.workflow_max_agents = args.workflow_max_agents
    if getattr(args, "reflection_mode", ""):
        config.reflection_mode = args.reflection_mode
    if getattr(args, "terminal_backend", ""):
        config.terminal_backend = args.terminal_backend
    if getattr(args, "docker_image", ""):
        config.docker_image = args.docker_image
    if getattr(args, "ssh_target", ""):
        config.ssh_target = args.ssh_target
    if getattr(args, "no_browser", False):
        config.browser_enabled = False
    if getattr(args, "browser_executable", ""):
        config.browser_executable = args.browser_executable
    if getattr(args, "browser_cdp_url", ""):
        config.browser_cdp_url = args.browser_cdp_url
    if getattr(args, "browser_headed", False):
        config.browser_headless = False
    if getattr(args, "no_process", False):
        config.process_enabled = False
    # Effort canonicalizes once, after every layer: an invalid
    # value from a config file or settings means auto, never a
    # payload the provider would reject. The --effort flag is
    # choices-validated by argparse and wins over env/file.
    if getattr(args, "effort", ""):
        config.effort = args.effort
    config.effort = normalize_effort(
        getattr(config, "effort", "")) or ""
    # Profile identity is operator selection, never settings or
    # config-file content: restore it after every layer above.
    config.profile = profile.name
    config.styx_home = profile.home
    config.profile_record = profile
    # Named profile data isolation: the profile data directory
    # wins over settings and config files. Only an explicit
    # --data-dir or STYX_DATA_DIR (the operator speaking
    # directly) overrides it. The default profile keeps the
    # legacy ./data behavior untouched.
    if not profile.is_default and not getattr(args, "data_dir", "") \
            and not os.environ.get("STYX_DATA_DIR"):
        config.data_dir = profile.data_dir
    return config


def _denied_actions(runtime) -> list:
    """Exact denials recorded during a run, for cron and gateway
    delivery. Approval rejections, policy blocks, and hook denials
    all count; each entry names the exact command or key."""
    denied = []
    seen = set()
    for entry in runtime.session.get("history", []):
        kind = entry.get("type", "")
        text = ""
        if kind == "approval_resolved" and \
                entry.get("verdict") in ("reject", "cancel"):
            text = "approval %s: %s" % (
                entry.get("verdict"),
                entry.get("command_or_key") or entry.get("command")
                or "")
        elif kind == "policy_blocked":
            text = "policy blocked: %s (%s)" % (
                entry.get("command", ""), entry.get("error", ""))
        elif kind == "hook_denied":
            text = "hook denied %s: %s" % (
                entry.get("tool", ""), entry.get("error", ""))
        elif kind == "approval_rejected":
            text = "approval rejected: %s" % entry.get("command", "")
        text = " ".join(str(text).split())
        # One denial per exact key: the approval resolution and
        # the policy block that follows it are the same event.
        dedupe_key = str(entry.get("command_or_key")
                         or entry.get("command") or text)
        if text and dedupe_key not in seen:
            seen.add(dedupe_key)
            denied.append(text)
    return denied


def execute_task(config, task, mock_script=None,
                 approval_callback=None, allowed_tools=None,
                 extra_allow_rules=None, extra_deny_rules=None,
                 unattended: bool = False,
                 resume_session_id: str = "",
                 wake_callback=None, wake_depth: int = 0,
                 presence_surface: str = "gateway") -> dict:
    """Run one agent task and return a plain result dict.

    Shared by cron, gateway, and recipes so every surface gets the
    same runtime, permissions, and denial recording. The result
    always carries the explicit profile context.
    """
    # Resume (gateway chat continuity, hook wakes): load the
    # stored session before make_runtime blanks the record under
    # the resumed id, then continue the same conversation, as
    # `sessions resume` and the desktop already do. A bound id
    # that no longer loads starts fresh rather than failing the
    # turn; "resumed" in the result says which happened.
    previous = None
    prior_messages = None
    if resume_session_id:
        from styx_harness.sessions.manager import (
            SessionManager, repair_messages)

        try:
            previous = SessionManager(config.data_dir).load(
                resume_session_id)
            prior_messages, _repairs = repair_messages(
                previous.get("messages"))
            config.session_id = resume_session_id
        except Exception:
            previous = None
            prior_messages = None
    # Presence (Stage 54): resuming a session another surface
    # still holds warns in the result (the gateway appends it to
    # the chat reply); it never blocks the turn. A session this
    # process already registered (the gateway's bound chat) is
    # refcounted, so own resumes stay silent.
    presence_handle = None
    presence_warning = ""
    if previous is not None:
        try:
            from styx_harness.sessions.presence import (
                acquire, format_warnings)

            presence_handle, _holders = acquire(
                config.data_dir, resume_session_id,
                presence_surface)
            presence_warning = format_warnings(_holders)
        except Exception:
            presence_handle = None
            presence_warning = ""
    try:
        runtime, _sessions, _memory = make_runtime(
            config, task, mock_script, interactive=False,
            allowed_tools=allowed_tools,
            approval_callback=approval_callback,
            extra_allow_rules=extra_allow_rules,
            extra_deny_rules=extra_deny_rules,
            unattended=unattended,
            wake_callback=wake_callback, wake_depth=wake_depth)
    except Exception:
        _presence_release(presence_handle)
        raise
    if previous is not None:
        previous["status"] = "running"
        previous["last_task"] = task
        runtime.session = previous
        runtime._started = True
    try:
        if prior_messages:
            result = runtime.run(task=task,
                                 messages=prior_messages)
        else:
            result = runtime.run()
    finally:
        runtime.close()
        if runtime.plugins is not None:
            runtime.plugins.stop_all()
        if runtime.context_engine is not None:
            runtime.context_engine.close()
        _presence_release(presence_handle)
    return {
        "status": result.get("status", "stopped"),
        "summary": result.get("summary", ""),
        "session_id": result.get("session_id", ""),
        "profile": config.profile,
        "denied_actions": _denied_actions(runtime),
        "usage": result.get("usage", {}),
        "tool_calls": result.get("tool_calls", 0),
        "tools_used": result.get("tools_used", {}),
        "failures": result.get("failures", []),
        "error": "" if result.get("status") == "finished"
                 else "; ".join(result.get("failures", [])),
        "resumed": previous is not None,
        "presence_warning": presence_warning,
    }


def _args_for_profile(args, profile_name: str, workspace: str = ""):
    """A copy of CLI args pinned to one profile.

    Cron jobs and gateway principals carry their profile
    explicitly; executing them must not inherit the ticking
    process profile or an explicit data dir meant for another
    profile.
    """
    import copy as _copy

    clone = _copy.copy(args)
    clone.profile = profile_name
    clone.data_dir = ""
    if workspace:
        clone.workspace = workspace
    return clone


def _load_mock_script(path: str):
    if not path:
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def cmd_run(args) -> int:
    config = load_config(args)
    previous, resume_error = _resolve_resume(config, args)
    if resume_error:
        print("Styx: %s" % resume_error, file=sys.stderr)
        return 2
    output_format = getattr(args, "output_format", "text") or "text"
    output_schema = None
    if getattr(args, "output_schema", ""):
        try:
            with open(args.output_schema, "r", encoding="utf-8") as handle:
                output_schema = json.load(handle)
        except (OSError, ValueError) as exc:
            print("Styx: cannot load output schema: %s" % exc,
                  file=sys.stderr)
            return 2
        if not isinstance(output_schema, dict):
            print("Styx: output schema must be a JSON object",
                  file=sys.stderr)
            return 2
    mock_script = None
    if args.mock_script:
        with open(args.mock_script, "r", encoding="utf-8") as handle:
            mock_script = json.load(handle)
    from styx_harness.vision import load_image_parts

    try:
        image_parts = load_image_parts(getattr(args, "image", []))
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    try:
        runtime, _sessions, _memory = make_runtime(
            config, args.task, mock_script, interactive=args.interactive)
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    if output_format != "json":
        from styx_harness.tui import Theme as _Theme, render_run_header
        note = runtime.terminal.sandbox.describe() \
            if runtime.terminal.sandbox is not None else ""
        if getattr(config, "profile", "default") != "default":
            note = (note + "  " if note else "") + \
                "profile %s" % config.profile
        print(render_run_header(
            _Theme(), __version__,
            config.effective_model() or config.provider,
            config.provider, config.permission_mode,
            runtime.workspace.root, note))
    loaded = getattr(config, "loaded_settings", None)
    if loaded is not None:
        for warning in loaded.warnings:
            print("Settings warning: %s" % warning, file=sys.stderr)
    streamed = {"any": False}

    from styx_harness.tui import StreamPrinter, Theme, make_event_printer

    _streamer = StreamPrinter(Theme())

    def on_delta(delta: str) -> None:
        streamed["any"] = True
        _streamer.delta(delta)

    if output_format != "json" and args.interactive:
        runtime.event_callback = make_event_printer(Theme())

    if output_format != "json" and (args.interactive or config.stream):
        runtime.stream_callback = on_delta
    if previous is not None:
        runtime.session = previous
        runtime._started = True
    result = runtime.run(
        task=args.task,
        messages=_restored_messages(previous) or None,
        ask_callback=_ask_user_cli
        if args.interactive else None, images=image_parts)
    # Schema-typed headless output: validate the final answer and
    # repair with bounded retries in the same session. Invalid
    # after retries is an honest failure (exit 3), never a pass.
    schema_errors: list = []
    parsed_result = None
    repairs = 0
    if output_schema is not None:
        from styx_harness.schema_output import check_answer, repair_prompt

        parsed_result, schema_errors = check_answer(
            result.get("summary", ""), output_schema)
        max_repairs = int(getattr(args, "schema_repair_retries", 2) or 0)
        while schema_errors and repairs < max_repairs \
                and result.get("status") == "finished":
            repairs += 1
            result = runtime.run(
                task=repair_prompt(output_schema, schema_errors),
                messages=result.get("messages"))
            parsed_result, schema_errors = check_answer(
                result.get("summary", ""), output_schema)
    if streamed["any"]:
        # Flush the buffered final line: without finish() a
        # one-line streamed answer never reached the terminal
        # and the old report dump masked the loss.
        _streamer.finish()
    status = result.get("status", "stopped")
    if output_schema is not None and schema_errors:
        status = "schema_invalid"
    if output_format == "json":
        usage = result.get("usage", {})
        envelope = {
            "status": status,
            "result": parsed_result if output_schema is not None
                      and not schema_errors else result.get("summary", ""),
            "summary": result.get("summary", ""),
            "usage": usage,
            "cost_usd": result.get("cost_usd")
                        if result.get("cost_known") else None,
            "cost_known": bool(result.get("cost_known")),
            "session_id": result.get("session_id", ""),
            "event_log_path": result.get("event_log_path", ""),
            "tool_calls": result.get("tool_calls", 0),
            "tools_used": result.get("tools_used", {}),
            "iterations": result.get("iterations", 0),
            "failures": result.get("failures", []),
            "schema_valid": (not schema_errors)
                            if output_schema is not None else None,
            "schema_errors": schema_errors,
            "schema_repairs": repairs,
            "reflection": result.get("reflection"),
        }
        print(json.dumps(envelope, indent=2, sort_keys=True))
    else:
        from styx_harness.tui import (
            Theme as _Theme, render_final, render_run_footer)
        theme = _Theme()
        facts = render_final(
                theme, "" if streamed["any"]
                else result.get("summary", ""),
                files=result.get("files_changed", ""),
                commands=result.get("commands_run"),
                failures=result.get("failures"))
        if facts:
            print(facts)
        print()
        print(render_run_footer(
            theme, status, result.get("tool_calls", 0),
            result.get("usage", {}), result.get("cost_known"),
            result.get("cost_usd", 0.0), result.get("session_id", "")))
        reflection = result.get("reflection")
        if reflection:
            if reflection.get("error"):
                print("Reflection failed: %s" % reflection["error"])
            elif reflection.get("proposals"):
                print("Reflection staged %d proposal(s) in the "
                      "learning inbox: %s"
                      % (len(reflection["proposals"]),
                         ", ".join(item["id"] for item in
                                   reflection["proposals"])))
                print("Review with: styx inbox list")
            else:
                pass  # nothing proposed: silence, not a status row
        if output_schema is not None:
            if schema_errors:
                print("Output schema: invalid after %d repair "
                      "attempt(s): %s"
                      % (repairs, "; ".join(schema_errors)),
                      file=sys.stderr)
            else:
                print("Output schema: valid (%d repair attempt(s))"
                      % repairs)
    # Scriptable contract: only a finished, schema-valid session
    # exits 0. Stopped exits 1, schema-invalid exits 3, usage
    # errors exit 2, so headless callers can tell them apart.
    runtime.close()
    if status == "schema_invalid":
        return 3
    return 0 if status == "finished" else 1


def cmd_demo(args) -> int:
    args.task = "Demo: create hello.txt, list the workspace, and verify its contents."
    args.mock_script = None
    # Force mock for the demo, regardless of env provider.
    args.provider = "mock"
    return cmd_run(args)


def cmd_update(args) -> int:
    """Read-only update check; prints the install command."""
    from styx_harness import __version__
    from styx_harness.surface import check_update
    result = check_update(__version__)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    elif not result["ok"]:
        print("Styx %s. %s" % (__version__, result["error"]),
              file=sys.stderr)
    elif result["update_available"]:
        print("Styx %s installed, %s available." % (
            result["current"], result["latest"]))
        print("Update with: %s" % result["command"])
    else:
        print("Styx %s installed; latest published is %s. "
              "No update needed." % (result["current"],
                                      result["latest"]))
    return 0 if result["ok"] else 1


def cmd_setup(args) -> int:
    """First-run setup report; --write saves suggested config."""
    config = load_config(args)
    from styx_harness.surface import setup_report
    report = setup_report(os.path.abspath(config.workspace))
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print("Styx setup")
        for check in report["checks"]:
            print("  %s %-14s %s" % (
                "ok " if check["ok"] else "warn",
                check["name"], check["detail"]))
        print("Suggested: %s" % json.dumps(report["suggested"]))
        for step in report["next_steps"]:
            print("Next: %s" % step)
    if getattr(args, "write", False):
        target = os.path.join(os.path.abspath(config.workspace),
                              ".styx", "config.json")
        if os.path.exists(target) and not getattr(args, "force", False):
            print("Refusing to overwrite %s (use --force)" % target,
                  file=sys.stderr)
            return 1
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(report["suggested"], handle, indent=2)
            handle.write("\n")
        print("Wrote %s" % target)
    return 0


def cmd_connect(args) -> int:
    """One-shot Styx ecosystem connection (Router discovery)."""
    config = load_config(args)
    from styx_harness.ecosystem import connect_router, discover_router
    api_key = os.environ.get("STYX_API_KEY", "")
    if args.action in ("status", "models"):
        probe = discover_router(getattr(args, "url", ""), api_key)
        if getattr(args, "json", False):
            print(json.dumps(probe, indent=2, sort_keys=True))
        elif not probe["ok"]:
            print("Styx Router not reachable at %s (%s). Start it: "
                  "npx -y styx-router" % (probe["url"], probe["error"]),
                  file=sys.stderr)
        elif args.action == "models":
            for name in probe["models"]:
                print(name)
        else:
            print("Styx Router %s at %s, %d models" % (
                probe["version"] or "connected", probe["url"],
                len(probe["models"])))
        return 0 if probe["ok"] else 1
    result = connect_router(
        url=getattr(args, "url", ""), model=getattr(args, "model", ""),
        styx_home=config.styx_home, api_key=api_key,
        write=not getattr(args, "no_write", False))
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    elif not result["ok"]:
        print("Styx Router not reachable (%s). Start it: "
              "npx -y styx-router, then: styx connect router"
              % result["error"], file=sys.stderr)
    else:
        print("Connected to Styx Router %s at %s" % (
            result["version"] or "", result["url"]))
        print("Model: %s (%d served)" % (
            result["model"], len(result["models"])))
        if result["config_path"]:
            print("Shared config: %s" % result["config_path"])
        print("Next: styx repl")
    return 0 if result["ok"] else 1


def cmd_style(args) -> int:
    config = load_config(args)
    from styx_harness.surface import (
        list_output_styles, resolve_output_style)
    home = getattr(config, "styx_home", "") or ""
    if args.action == "list":
        for name in list_output_styles(config.workspace, home):
            mark = "*" if name == getattr(
                config, "output_style", "default") else " "
            print("%s %s" % (mark, name))
        return 0
    try:
        text = resolve_output_style(
            args.name, workspace=config.workspace, styx_home=home)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(text or "(default style: no extra instruction)")
    return 0


def cmd_sessions(args) -> int:
    config = load_config(args)
    if args.action == "resume":
        if not args.session_id or not args.task:
            print("sessions resume needs a session id and --task",
                  file=sys.stderr)
            return 2
        sessions = SessionManager(config.data_dir)
        try:
            previous = sessions.load(args.session_id)
        except Exception as exc:
            print("Styx: cannot load session: %s" % exc, file=sys.stderr)
            return 1
        config.session_id = args.session_id
        # Presence: warn (never block) when another surface still
        # holds this session; register for the run.
        presence_handle = _presence_acquire(
            config.data_dir, args.session_id, "terminal")
        mock_script = None
        if getattr(args, "mock_script", ""):
            with open(args.mock_script, "r", encoding="utf-8") as handle:
                mock_script = json.load(handle)
        try:
            runtime, _s, _m = make_runtime(
                config, args.task, mock_script,
                interactive=getattr(args, "interactive", False))
        except ValueError as exc:
            _presence_release(presence_handle)
            print("Styx: %s" % exc, file=sys.stderr)
            return 2
        # Continue the same session record and conversation.
        # A crash mid tool-batch leaves tool_calls without
        # results; repair fills explicit interrupted results so
        # the provider accepts the history.
        from styx_harness.sessions.manager import repair_messages

        messages, repairs = repair_messages(
            previous.get("messages"))
        if repairs:
            print("Repaired %d interrupted message(s) from the "
                  "previous run" % repairs, file=sys.stderr)
        runtime.session = previous
        runtime._started = True
        try:
            result = runtime.run(task=args.task, messages=messages)
        finally:
            _presence_release(presence_handle)
        from styx_harness.tui import Theme, render_final, render_run_footer
        print(render_final(Theme(), result.get("summary", ""),
                           files=result.get("files_changed", ""),
                           commands=result.get("commands_run"),
                           failures=result.get("failures")))
        print(render_run_footer(
            Theme(), result.get("status", ""),
            result.get("tool_calls", 0), result.get("usage", {}),
            result.get("cost_known"), result.get("cost_usd", 0.0),
            result.get("session_id", "")))
        return 0 if result.get("status") == "finished" else 1
    if args.action == "replay":
        if not args.session_id:
            print("sessions replay needs a session id", file=sys.stderr)
            return 2
        try:
            from styx_harness.events.store import EventStore
        except Exception as exc:
            print("event store unavailable: %s" % exc, file=sys.stderr)
            return 1
        store = EventStore(os.path.join(config.data_dir, "events.sqlite3"))
        replay = store.replay(args.session_id)
        if hasattr(replay, "to_dict"):
            replay = replay.to_dict()
        elif not isinstance(replay, dict):
            replay = dict(getattr(replay, "__dict__", {}))
        print(json.dumps(replay, indent=2, sort_keys=True, default=str))
        return 0
    sessions = SessionManager(config.data_dir)
    if args.action == "fork":
        if not args.session_id:
            print("sessions fork needs a session id", file=sys.stderr)
            return 2
        try:
            forked = sessions.fork(args.session_id, task=args.task)
        except Exception as exc:
            print("Styx: cannot fork session: %s" % exc, file=sys.stderr)
            return 1
        print("Forked %s -> %s" % (args.session_id, forked["id"]))
        print("Resume it with: styx sessions resume %s --task \"...\""
              % forked["id"])
        return 0
    if args.action == "list":
        for item in sessions.list_sessions():
            print("%s  %s  %s" % (item["id"], item["status"], item["task"]))
        return 0
    if args.action == "show":
        data = sessions.load(args.session_id)
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0
    print("unknown sessions action", file=sys.stderr)
    return 2


def cmd_memory(args) -> int:
    config = load_config(args)
    # Stage 2 bounded auto-memory with staged inbox approval. The
    # model can only propose; approve/reject here are the human acts.
    if args.action in ("inbox", "propose", "approve", "reject", "show",
                       "rollback", "consolidate"):
        from styx_harness.instructions import MEMORY_CAPS, MemoryInbox

        inbox = MemoryInbox(config.data_dir,
                            styx_home=config.styx_home or None)
        if args.action == "show":
            snapshot = inbox.snapshot()
            for kind in ("memory", "user"):
                print("%s (%d/%d chars):" % (kind, len(snapshot[kind]),
                                             MEMORY_CAPS[kind]))
                print(snapshot[kind].strip() or "(empty)")
            return 0
        if args.action == "inbox":
            pending = inbox.pending()
            if not pending:
                print("memory inbox empty")
                return 0
            for entry in pending:
                print("%s  [%s] %s  (from %s, %s)"
                      % (entry["id"], entry["kind"], entry["text"],
                         entry["source"], entry["proposed_at"]))
            print("Approve with: styx memory approve <id>")
            return 0
        if args.action == "propose":
            kind = args.kind if args.kind in MEMORY_CAPS else "memory"
            try:
                entry = inbox.propose(kind, args.text, source="cli")
            except ValueError as exc:
                print("Styx: %s" % exc, file=sys.stderr)
                return 1
            print("Staged proposal %s; approve with: "
                  "styx memory approve %s" % (entry["id"], entry["id"]))
            return 0
        if args.action == "rollback":
            if not args.entry_id:
                print("memory rollback needs a ledger hash",
                      file=sys.stderr)
                return 2
            try:
                result = _learning_store(config).rollback(
                    args.entry_id, target_kind="memory")
            except ValueError as exc:
                print("Styx: %s" % exc, file=sys.stderr)
                return 1
            print("Rolled back %s to sha256 %s (ledger %s)"
                  % (result["target"],
                     result["restored_sha256"][:12],
                     result["ledger_id"][:12]))
            return 0
        if args.action == "consolidate":
            kind = args.kind if args.kind in MEMORY_CAPS else "memory"
            try:
                entry = _learning_store(config).propose_consolidation(
                    kind, author="cli")
            except ValueError as exc:
                print("Styx: %s" % exc, file=sys.stderr)
                return 1
            print("Staged consolidation proposal %s for %s memory; "
                  "review with: styx inbox show %s"
                  % (entry["id"], kind, entry["id"]))
            return 0
        try:
            if args.action == "approve":
                entry = inbox.approve(args.entry_id)
                print("Approved %s into %s memory"
                      % (entry["id"], entry["kind"]))
                if entry.get("ledger_id"):
                    print("Ledger: %s" % entry["ledger_id"])
            else:
                entry = inbox.reject(args.entry_id)
                print("Rejected %s" % entry["id"])
        except ValueError as exc:
            print("Styx: %s" % exc, file=sys.stderr)
            return 1
        return 0
    memory = JsonMemoryStore(os.path.join(config.data_dir, "memory.json"))
    if args.action == "list":
        for entry in memory.list_entries(kind=args.kind or ""):
            print("%s  [%s] %s  (source: %s, %s)" % (entry.id, entry.kind, entry.text, entry.source, entry.created_at))
        return 0
    if args.action == "add":
        entry = memory.add(args.kind, args.text, source="cli")
        print("Added memory %s" % entry.id)
        return 0
    if args.action == "delete":
        if memory.delete(args.entry_id):
            print("Deleted memory %s" % args.entry_id)
            return 0
        print("Memory not found: %s" % args.entry_id, file=sys.stderr)
        return 1
    print("unknown memory action", file=sys.stderr)
    return 2


def _add_global_args(target, suppress: bool) -> None:
    # Subparsers use SUPPRESS so a flag given after the subcommand does
    # not overwrite a flag given before it, and vice versa. This lets
    # both `styx --workspace X demo` and `styx demo --workspace X` work.
    default = argparse.SUPPRESS if suppress else ""
    target.add_argument("--config", default=default)
    target.add_argument("--profile", default=default,
                        help="isolated profile name (or STYX_PROFILE; "
                             "default preserves legacy paths)")
    target.add_argument("--workspace", default=default)
    target.add_argument("--provider", default=default)
    target.add_argument("--model", default=default)
    target.add_argument("--effort", default=default,
                        choices=["auto"] + list(EFFORT_LEVELS),
                        help="reasoning effort: auto (default, "
                             "omitted from the provider payload), "
                             "low, medium, high, xhigh, or max; "
                             "also STYX_EFFORT, /effort, and "
                             "Shift+Up/Down in the full-screen TUI")
    target.add_argument("--base-url", default=default)
    target.add_argument("--data-dir", default=default)
    target.add_argument("--session-id", default=default,
                        help="run under this exact session id "
                             "(background workers use it so resume "
                             "can continue the same session)")
    target.add_argument("--max-iterations", type=int,
                        default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--max-tokens", type=int,
                        default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--max-tool-calls", type=int,
                        default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--max-total-tokens", type=int,
                        default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--max-cost-usd", type=float,
                        default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--fanout-max-total-tokens", type=int,
                        default=None if not suppress else argparse.SUPPRESS,
                        help="aggregate token ceiling across all "
                             "subagent descendants (0 = no separate "
                             "fan-out ceiling)")
    target.add_argument("--fanout-max-cost-usd", type=float,
                        default=None if not suppress else argparse.SUPPRESS,
                        help="aggregate cost ceiling in USD across "
                             "all subagent descendants")
    target.add_argument("--stuck-repeat-limit", type=int,
                        default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--auto-approve-medium", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--auto-approve-high", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--allow-network", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--no-stream", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--interactive", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--permission-mode", choices=["observe", "ask", "auto", "trusted", "plan", "accept-edits", "dont-ask"],
                        default=argparse.SUPPRESS if suppress else "")
    target.add_argument("--output-style", default=default,
                        help="output style: default, concise, detailed, "
                             "reviewer, teacher, operator, or a custom "
                             ".styx/output-styles/<name>.md")
    target.add_argument("--auto-classifier-model", default=default,
                        help="model that reviews exact approvals in "
                             "auto permission mode (default: the "
                             "session model on the same route)")
    target.add_argument("--advisor-model", default=default,
                        help="second model consulted for advice via "
                             "the advisor tool and /advisor "
                             "(default: the session model on the "
                             "same route)")
    target.add_argument("--advisor-max-calls", type=int,
                        default=None if not suppress else argparse.SUPPRESS,
                        help="advisor consults allowed per session "
                             "(default 5; 0 disables the advisor)")
    target.add_argument("--compaction-summarizer",
                        choices=["model", "extractive"],
                        default=default,
                        help="stage B compaction summary: model-written "
                             "with extractive fallback (default), or "
                             "extractive only, never calling a model")
    target.add_argument("--compaction-model", default=default,
                        help="model that writes compaction summaries "
                             "(default: the session model on the "
                             "same route)")
    target.add_argument("--sandbox", choices=["off", "workspace-write", "read-only"],
                        default=argparse.SUPPRESS if suppress else "")
    target.add_argument("--sandbox-required", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--trust-workspace", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--web-allow-private", action="store_true", default=argparse.SUPPRESS if suppress else False,
                        help="allow web_fetch to private/loopback addresses (local development only)")
    target.add_argument("--search-api-url", default=default,
                        help="search API endpoint for web_search (key from STYX_SEARCH_API_KEY)")
    target.add_argument("--max-delegation-depth", type=int,
                        default=None if not suppress else argparse.SUPPRESS,
                        help="subagent depth cap (default 2)")
    target.add_argument("--max-parallel-children", type=int,
                        default=None if not suppress else argparse.SUPPRESS,
                        help="parallel subagent cap per parent (default 4)")
    target.add_argument("--no-delegation", action="store_true",
                        default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--no-code-tool", action="store_true",
                        default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--no-workflows", action="store_true",
                        default=argparse.SUPPRESS if suppress else False,
                        help="disable the dynamic workflow tool")
    target.add_argument("--workflow-max-agents", type=int,
                        default=None if not suppress else argparse.SUPPRESS,
                        help="agent-step cap per workflow run "
                             "(default 32)")
    target.add_argument("--reflection-mode",
                        choices=["off", "manual", "auto"],
                        default=argparse.SUPPRESS if suppress else "",
                        help="reflection into the learning inbox: "
                             "off, manual (default), or auto on "
                             "session completion")
    target.add_argument("--terminal-backend",
                        choices=["local", "docker", "ssh"],
                        default=argparse.SUPPRESS if suppress else "",
                        help="where approved bash commands run "
                             "(default local)")
    target.add_argument("--docker-image", default=default,
                        help="image for the docker terminal backend")
    target.add_argument("--ssh-target", default=default,
                        help="user@host for the ssh terminal backend")
    target.add_argument("--no-browser", action="store_true",
                        default=argparse.SUPPRESS if suppress else False,
                        help="disable the browser tool")
    target.add_argument("--browser-executable", default=default,
                        help="Chromium-family browser binary for the "
                             "browser tool (or STYX_BROWSER_EXECUTABLE)")
    target.add_argument("--browser-cdp-url", default=default,
                        help="attach to a running browser debug "
                             "endpoint, e.g. http://127.0.0.1:9222 "
                             "(or STYX_BROWSER_CDP_URL)")
    target.add_argument("--browser-headed", action="store_true",
                        default=argparse.SUPPRESS if suppress else False,
                        help="show the browser window instead of headless")
    target.add_argument("--no-process", action="store_true",
                        default=argparse.SUPPRESS if suppress else False,
                        help="disable the long-running process tool")



def cmd_config(args) -> int:
    config = load_config(args)
    loaded = getattr(config, "loaded_settings", None)
    if loaded is None:
        print("no settings loaded", file=sys.stderr)
        return 1
    print("profile: %s (home %s, data %s)"
          % (config.profile, config.styx_home, config.data_dir))
    print(loaded.explain())
    print("effective permission_mode: %s" % config.permission_mode)
    print("effective sandbox: %s (required: %s)"
          % (config.sandbox, config.sandbox_required))
    print("effective web: allow_private=%s search_api_url=%s "
          "search_key_env=%s (key value never shown)"
          % (config.web_allow_private,
             config.search_api_url or "(keyless HTML endpoint)",
             config.search_api_key_env))
    print("workspace trusted: %s" % loaded.trusted)
    print("effective vault: passphrase from env %s or file %s "
          "(value never shown)"
          % (config.vault_passphrase_env,
             config.vault_passphrase_file or "(none)"))
    print("effective voice: tts=%s stt=%s"
          % (config.voice_tts_command or "(not configured)",
             config.voice_stt_command or "(not configured)"))
    return 0



def _ask_user_cli(question: str, options=None) -> str:
    """Structured choice prompt: numbered options, free text allowed."""
    options = [str(o) for o in (options or []) if str(o).strip()]
    print("Styx asks: %s" % question)
    for index, option in enumerate(options, 1):
        print("  %d. %s" % (index, option))
    answer = input("Your answer%s: "
                   % (" (number or text)" if options else "")).strip()
    if options and answer.isdigit() \
            and 1 <= int(answer) <= len(options):
        return options[int(answer) - 1]
    return answer


def cmd_browser(args) -> int:
    """Browser tool status for humans and wrappers.

    status never launches a browser; check additionally verifies an
    attached CDP endpoint answers. Exit 0 when a browser is usable
    (executable found or CDP endpoint configured and answering for
    check), 1 when it is not, with the exact fix printed.
    """
    config = load_config(args)
    from styx_harness.tools.browser import BrowserOptions, BrowserTool

    tool = BrowserTool(BrowserOptions(
        workspace=os.path.abspath(config.workspace),
        data_dir=config.data_dir,
        executable=config.browser_executable,
        cdp_url=config.browser_cdp_url,
        headless=config.browser_headless,
        allow_private=config.web_allow_private,
        styx_home=config.styx_home,
        vault_passphrase_env=config.vault_passphrase_env,
        vault_passphrase_file=config.vault_passphrase_file))
    status = tool.session.status()
    if args.action == "check" and config.browser_cdp_url:
        try:
            tool.session.ensure()
            status = tool.session.status()
            status["cdp_reachable"] = True
        except Exception as exc:
            status["cdp_reachable"] = False
            status["error"] = str(exc)
        finally:
            tool.close()
    print(json.dumps(status, indent=2, sort_keys=True))
    usable = bool(status.get("executable") or status.get("cdp_url"))
    if args.action == "check" and config.browser_cdp_url:
        usable = bool(status.get("cdp_reachable"))
    if not usable:
        print("No usable browser. Install Chrome, Chromium, Edge, "
              "or Brave, or set STYX_BROWSER_EXECUTABLE / "
              "STYX_BROWSER_CDP_URL.", file=sys.stderr)
        return 1
    return 0

def cmd_computer(args) -> int:
    """OS computer-use status for humans and wrappers.

    Read-only probe: reports the selected backend, whether it is
    usable here, and the exact fix when it is not. It never moves
    the mouse, types, or screenshots. Exit 0 when a backend is
    available, 1 when none is. The agent tool itself is opt-in
    (STYX_COMPUTER_ENABLED=1) and high-risk approval-gated.
    """
    config = load_config(args)
    from styx_harness.tools.computer_use import (
        ComputerOptions, computer_status)

    options = ComputerOptions.from_config(
        config, workspace=os.path.abspath(config.workspace))
    if getattr(args, "backend", ""):
        options.backend = args.backend
    status = computer_status(options)
    status["tool_enabled"] = bool(
        getattr(config, "computer_enabled", False))
    print(json.dumps(status, indent=2, sort_keys=True))
    if not status.get("available"):
        print("No usable computer-use backend. %s"
              % (status.get("hint") or status.get("reason") or ""),
              file=sys.stderr)
        return 1
    return 0

def cmd_vault(args) -> int:
    """Credential vault for browser sign-in.

    add prompts for the secret with getpass (never an argv value,
    never echoed); --secret-env names an environment variable to
    read it from instead, for scripted setup. list shows name and
    origin only and needs no passphrase. The passphrase itself
    comes from STYX_VAULT_PASSPHRASE, a chmod-600 passphrase file,
    or the OS keychain (see vault.py).
    """
    config = load_config(args)
    from styx_harness.vault import Vault, VaultError

    vault = Vault(
        config.styx_home,
        passphrase_env=getattr(config, "vault_passphrase_env", ""),
        passphrase_file=getattr(config, "vault_passphrase_file", ""))
    try:
        if args.action == "list":
            entries = vault.list_entries()
            if not entries:
                print("no credentials in the vault at %s" % vault.path)
                return 0
            for entry in entries:
                print("%s  %s" % (entry["name"], entry["origin"]))
            return 0
        if args.action == "add":
            if not args.name or not args.origin:
                print("vault add needs a name and --origin "
                      "https://example.com", file=sys.stderr)
                return 2
            if getattr(args, "secret_env", ""):
                secret = os.environ.get(args.secret_env, "")
                if not secret:
                    print("Styx: environment variable %s is empty "
                          "or unset" % args.secret_env,
                          file=sys.stderr)
                    return 2
            else:
                import getpass

                secret = getpass.getpass(
                    "Secret for %s (input hidden): " % args.name)
                if secret != getpass.getpass("Repeat secret: "):
                    print("Styx: secrets do not match; nothing "
                          "stored", file=sys.stderr)
                    return 2
            entry = vault.add(args.name, args.origin, secret,
                              username=args.username or "")
            print("Stored credential %s for %s in %s (encrypted; "
                  "the secret is never shown again)"
                  % (entry["name"], entry["origin"], vault.path))
            return 0
        if args.action == "remove":
            if not args.name:
                print("vault remove needs a credential name",
                      file=sys.stderr)
                return 2
            if vault.remove(args.name):
                print("Removed credential %s" % args.name)
                return 0
            print("Styx: no credential %r in the vault" % args.name,
                  file=sys.stderr)
            return 1
    except VaultError as exc:
        print("Styx: %s" % exc.message, file=sys.stderr)
        return 1
    print("unknown vault action", file=sys.stderr)
    return 2


def cmd_voice(args) -> int:
    """Voice seam for humans: status, doctor, speak, transcribe,
    and the live push-to-talk loop (voice_live.py).

    Direct speak/transcribe is the operator acting, so no
    approval prompt; the agent tools go through exact approval
    in the runtime. In the live loop, exact approvals are
    spoken and answered by voice (typed fallback, then denial).
    """
    config = load_config(args)
    from styx_harness.voice import (
        CommandVoiceProvider, VoiceError, VoiceOptions)
    from styx_harness.voice_live import (
        LiveVoiceOptions, LiveVoiceSession, live_doctor)

    workspace = os.path.abspath(config.workspace)
    options = VoiceOptions.from_config(config, workspace=workspace)
    provider = CommandVoiceProvider(options)
    live_options = LiveVoiceOptions.from_config(
        config, workspace=workspace)
    if getattr(args, "record_seconds", None):
        live_options.record_seconds = max(
            0.5, float(args.record_seconds))
    if getattr(args, "no_push_to_talk", False):
        live_options.push_to_talk = False
    if getattr(args, "no_voice_approval", False):
        live_options.approval_voice_confirm = False
    if getattr(args, "text_fallback", False):
        live_options.text_fallback = True
    try:
        if args.action == "status":
            status = provider.status()
            status["live"] = live_options.status()
            print(json.dumps(status, indent=2, sort_keys=True))
            return 0
        if args.action == "doctor":
            checks = live_doctor(
                live_options,
                probe=bool(getattr(args, "probe", False)))
            if getattr(args, "json", False):
                print(json.dumps(
                    {"checks": checks,
                     "live": live_options.status()},
                    indent=2, sort_keys=True))
            else:
                for check in checks:
                    print("%-4s %-24s %s" % (
                        check["status"].upper(), check["name"],
                        check["detail"]))
                    if check["fix"]:
                        print("     fix: %s" % check["fix"])
            return 1 if any(c["status"] == "fail"
                            for c in checks) else 0
        if args.action == "live":
            if not live_options.live_ready:
                print("Styx: live voice is not ready; missing: "
                      "%s. Run `styx voice doctor` for setup."
                      % "; ".join(live_options.missing()),
                      file=sys.stderr)
                return 1
            runtime, _sessions, _memory = make_runtime(
                config, "voice session", None, interactive=False)
            state = {"messages": None}

            def agent_fn(text, approval_callback):
                runtime.approval_callback = approval_callback
                result = runtime.run(
                    ask_callback=_ask_user_cli, task=text,
                    messages=state["messages"])
                state["messages"] = result.get("messages")
                return result

            session = LiveVoiceSession(live_options, agent_fn)
            print("Styx voice live: %s STT, %s TTS, %s. "
                  "Say 'goodbye' or press q to end."
                  % (live_options.stt_backend,
                     live_options.tts_backend,
                     "push-to-talk" if live_options.push_to_talk
                     else "continuous"))
            try:
                session.run(max_turns=int(
                    getattr(args, "max_turns", 0) or 0))
            finally:
                runtime.close()
                if runtime.plugins is not None:
                    runtime.plugins.stop_all()
                if runtime.context_engine is not None:
                    runtime.context_engine.close()
            return 0
        if args.action == "speak":
            if not args.text:
                print("voice speak needs --text", file=sys.stderr)
                return 2
            out_path = ""
            if args.out:
                out_path = os.path.abspath(os.path.join(
                    options.workspace, args.out)) \
                    if not os.path.isabs(args.out) else args.out
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
            result = provider.speak(args.text, out_path)
            print("Spoke %d chars%s" % (
                result["spoken_chars"],
                " to %s" % result["output_path"]
                if result.get("output_path") else ""))
            return 0
        if args.action == "transcribe":
            if not args.file:
                print("voice transcribe needs an audio file",
                      file=sys.stderr)
                return 2
            path = os.path.abspath(os.path.join(
                options.workspace, args.file)) \
                if not os.path.isabs(args.file) else args.file
            result = provider.transcribe(path)
            print(result["transcript"])
            return 0
    except VoiceError as exc:
        print("Styx: %s" % exc.message, file=sys.stderr)
        return 1
    print("unknown voice action", file=sys.stderr)
    return 2



def cmd_marketplace(args) -> int:
    """Catalog of skills, plugins, and MCP manifests for the
    selected profile. Install/remove need exact approval bound to
    name, version, and checksum; see styx_harness.marketplace."""
    try:
        profile = resolve_profile(args)
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    if not profile.is_default and not profile.exists:
        print("Styx: profile %r does not exist; create it with: "
              "styx profile create %s" % (profile.name, profile.name),
              file=sys.stderr)
        return 1
    from styx_harness.marketplace import cli_marketplace

    return cli_marketplace(args, profile.home)


def cmd_stack(args) -> int:
    """Stage 8 stack surfaces for humans: goal, artifact, connector,
    notify. Same stores the agent tools write."""
    config = load_config(args)
    from styx_harness.stack import (ArtifactStore, ConnectorRegistry,
                                    GoalStore, read_notifications)

    if args.command == "goal":
        store = GoalStore(config.data_dir)
        if args.action == "list":
            for goal in store.load():
                print("%s [%s] %s (%s)" % (goal["id"], goal["status"],
                                           goal["title"], goal["kind"]))
            return 0
        if args.action == "add":
            goal = store.create(args.title or args.id,
                                    args.description or "")
            print("%s %s" % (goal["id"], goal["title"]))
            return 0
        if args.action == "show":
            goal = store.get(args.id)
            if goal is None:
                print("unknown goal: %s" % args.id, file=sys.stderr)
                return 1
            print(json.dumps(goal, indent=2, sort_keys=True))
            return 0
        status = {"done": "completed", "reopen": "active"}.get(
            args.action, "")
        try:
            goal = store.update(args.id, args.text or "", status)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("%s [%s] %s" % (goal["id"], goal["status"], goal["title"]))
        return 0
    if args.command == "artifact":
        store = ArtifactStore(os.path.abspath(config.workspace))
        if args.action == "list":
            for meta in store.list():
                print("%s [%s] %s -> %s" % (meta["slug"], meta["kind"],
                                            meta["title"], meta["path"]))
            return 0
        meta = store.get(args.slug)
        if meta is None:
            print("unknown artifact: %s" % args.slug, file=sys.stderr)
            return 1
        print(json.dumps(meta, indent=2, sort_keys=True))
        return 0
    if args.command == "connector":
        registry = ConnectorRegistry(config.styx_home or "")
        found = registry.search(args.query or "")
        if not found:
            print("No connectors. Add manifests under %s"
                  % registry.directory)
            return 0
        for entry in found:
            print("%s: %s (operations: %s)"
                  % (entry["name"], entry["description"],
                     ", ".join(entry["operations"]) or "none"))
        return 0
    if args.command == "team":
        from styx_harness.teams import TeamStore

        store = TeamStore(config.data_dir)
        # The human at the terminal is a teammate like any session,
        # under a stable CLI identity; --as picks the member name.
        session_id = "cli:" + (args.as_name or "user")
        try:
            if args.action == "list":
                for summary in store.list_teams(session_id):
                    print("%s members=%s unread=%d tasks=%d" % (
                        summary["team"],
                        ",".join(m["name"]
                                 for m in summary["members"]) or "-",
                        summary["unread"], len(summary["tasks"])))
                return 0
            if args.action == "show":
                print(json.dumps(store.show(args.team, session_id),
                                 indent=2, sort_keys=True))
                return 0
            if args.action == "join":
                summary = store.join(args.team, args.as_name or "user",
                                     session_id, args.role or "")
                print("joined %s as %s (members: %s)" % (
                    summary["team"], summary["you"],
                    ", ".join(m["name"] for m in summary["members"])))
                return 0
            if args.action == "send":
                result = store.send(args.team, session_id, args.to,
                                    args.text or "")
                print("sent %s to %s" % (result["message"]["id"],
                                         result["message"]["to"]))
                return 0
            if args.action == "inbox":
                result = store.inbox(args.team, session_id)
                for message in result["messages"]:
                    print("%s %s -> %s: %s" % (
                        message["at"], message["from"],
                        message["to"], message["text"]))
                if not result["messages"]:
                    print("no unread messages")
                return 0
            if args.action == "tasks":
                summary = store.show(args.team, session_id)
                for task in summary["tasks"]:
                    print("%s [%s%s] %s" % (
                        task["id"], task["status"],
                        (" by " + task["claimed_by"])
                        if task["claimed_by"] else "",
                        task["title"]))
                return 0
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 2
    if args.command == "notify":
        for entry in read_notifications(config.data_dir):
            print("%s [%s] %s %s" % (entry.get("at", ""),
                                     entry.get("urgency", "normal"),
                                     entry.get("title", ""),
                                     entry.get("body", "")))
        return 0
    return 2


def cmd_workflow(args) -> int:
    """Dynamic workflows: list, show, validate, run, resume.

    list/show/validate read persisted run records only. run/resume
    build a normal runtime (same provider, permissions, approvals)
    and execute the restricted script through it; the human typing
    the command is the script approval, agents inside still pass
    their own gates.
    """
    from styx_harness.workflows import (
        WorkflowStore, public_record, summarize, validate_script)

    config = load_config(args)
    store = WorkflowStore(config.data_dir)
    if args.action == "list":
        runs = store.list(limit=args.limit)
        if not runs:
            print("no workflow runs yet; the agent runs one with "
                  "the workflow tool, or: styx workflow run <file.py>")
            return 0
        for run in runs:
            print("%s [%s] %s agents=%d ok=%d cached=%d %s" % (
                run["id"], run["status"], run["name"],
                run["agents"], run["agents_ok"],
                run["agents_cached"], run["started"]))
        return 0
    if args.action == "show":
        record = store.get(args.target)
        if record is None:
            print("unknown workflow run: %s" % args.target,
                  file=sys.stderr)
            return 1
        print(json.dumps(public_record(record), indent=2,
                         sort_keys=True))
        return 0
    script = ""
    if args.target and args.action in ("validate", "run"):
        try:
            with open(args.target, "r", encoding="utf-8") as handle:
                script = handle.read()
        except OSError as exc:
            print("cannot read workflow script: %s" % exc,
                  file=sys.stderr)
            return 2
    if args.action == "validate":
        try:
            meta = validate_script(script)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("valid workflow %s sha256:%s (%d chars)%s" % (
            meta["name"] or "(unnamed)", meta["script_sha256"][:12],
            meta["script_chars"],
            (" phases: " + ", ".join(meta["phases"]))
            if meta["phases"] else ""))
        return 0
    # run | resume
    wf_args = None
    if args.wf_args:
        try:
            wf_args = json.loads(args.wf_args)
        except ValueError as exc:
            print("--args must be a JSON object: %s" % exc,
                  file=sys.stderr)
            return 2
        if not isinstance(wf_args, dict):
            print("--args must be a JSON object", file=sys.stderr)
            return 2
    mock_script = None
    if getattr(args, "mock_script", ""):
        with open(args.mock_script, "r", encoding="utf-8") as handle:
            mock_script = json.load(handle)
    task = "workflow %s" % (args.name or args.target or "resume")
    try:
        runtime, _sessions, _memory = make_runtime(
            config, task, mock_script, interactive=True)
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2

    def on_event(entry):
        kind = entry.get("type", "")
        if kind == "workflow_phase":
            print("phase: %s" % entry.get("title", ""))
        elif kind == "workflow_log":
            print("  %s" % entry.get("message", ""))
        elif kind == "workflow_agent_finished":
            print("  agent %s [%s]%s" % (
                entry.get("label") or entry.get("index"),
                entry.get("status", ""),
                "" if entry.get("ok") else " (failed)"))
        elif kind == "workflow_agent_cached":
            print("  agent %s [cached]" % (
                entry.get("label") or entry.get("index")))

    runtime.event_callback = on_event
    try:
        result, _outcome = runtime.run_workflow(
            script=script, name=args.name or "", args=wf_args,
            timeout_seconds=args.timeout,
            max_agents=args.max_agents,
            resume_run_id=(args.target
                           if args.action == "resume" else ""),
            source="cli")
    finally:
        runtime.close()
        if runtime.plugins is not None:
            runtime.plugins.stop_all()
        if runtime.context_engine is not None:
            runtime.context_engine.close()
    if not result.get("ok") and not result.get("data"):
        print("workflow: %s" % result.get("error", "failed"),
              file=sys.stderr)
        return 1
    run = result["data"]["run"]
    print("workflow %s [%s] %s agents=%d ok=%d cached=%d" % (
        run["id"], run["status"], run["name"], run["agents"],
        run["agents_ok"], run["agents_cached"]))
    if result["data"].get("stdout"):
        print(result["data"]["stdout"].rstrip())
    print("result: %s" % json.dumps(
        result["data"].get("result"), indent=2, sort_keys=True,
        default=str))
    if not result.get("ok"):
        print("workflow failed: %s" % result.get("error", ""),
              file=sys.stderr)
        return 1
    return 0


def cmd_doctor(args) -> int:
    """Setup diagnostics: one ok/warn/fail line per subsystem.

    Read-only (doctor.py): no directories created, no browser or
    sandbox launched, no network, secret values never printed (env
    names plus present/absent only). Exit 0 when nothing fails,
    1 when any check fails; warnings are optional subsystems or
    degraded features and do not fail the command. --json prints
    {checks, summary, version} for wrappers and CI.
    """
    config = load_config(args)
    from styx_harness.doctor import doctor_report, format_human

    report = doctor_report(config)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_human(report))
    return 1 if report["summary"]["fail"] else 0


def cmd_otel(args) -> int:
    """OpenTelemetry export: status|export|test (otel.py).

    status is read-only and never prints header values or endpoint
    credentials. export sends the event store window (all sessions,
    or --session, paging with --after-seq/--limit) as OTLP/HTTP
    JSON traces, metrics, and logs; --dry-run builds the payloads
    without sending. test sends one labelled synthetic event.
    Export needs an endpoint in the environment
    (OTEL_EXPORTER_OTLP_ENDPOINT); without one it exits 2 and
    sends nothing. Exit 1 means the collector rejected or could
    not be reached, or reported partial success.
    """
    from styx_harness.otel import (
        OtelConfig, OtelConfigError, OtelExportError, build_payloads,
        event_store_stats, export_events, read_events, send_test)

    config = load_config(args)
    db_path = os.path.join(config.data_dir, "events.sqlite3")
    try:
        otel = OtelConfig.from_env()
    except OtelConfigError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    signals = getattr(args, "signal", None) or None
    if getattr(args, "after_seq", 0) < 0 \
            or getattr(args, "limit", 0) < 0:
        print("Styx: --after-seq and --limit must be >= 0",
              file=sys.stderr)
        return 2
    if args.action == "status":
        status = otel.status()
        status["event_store"] = event_store_stats(db_path)
        if getattr(args, "json", False):
            print(json.dumps(status, indent=2, sort_keys=True))
        else:
            print("otel: %s (service %s, content %s)"
                  % ("enabled" if status["enabled"] else "disabled",
                     status["service_name"],
                     "on" if status["include_content"] else "off"))
            for name in ("traces", "metrics", "logs"):
                signal = status["signals"][name]
                print("  %s: %s %s" % (
                    name,
                    "on" if signal["enabled"] else "off",
                    signal["endpoint"] or "(no endpoint)"))
                if signal["headers"]:
                    print("    headers: %s (values hidden)"
                          % ", ".join(signal["headers"]))
            store = status["event_store"]
            print("  event store: %s (%s)"
                  % (store["path"],
                     "%d events, %d sessions, last seq %d"
                     % (store["events"], store["sessions"],
                        store["last_seq"])
                     if store["exists"] else "not created yet"))
            for warning in status["warnings"]:
                print("  warning: %s" % warning)
        return 0
    try:
        if args.action == "test":
            if getattr(args, "dry_run", False):
                print("otel test does not support --dry-run; "
                      "use export --dry-run", file=sys.stderr)
                return 2
            result = send_test(otel, signals=signals)
        else:
            events = read_events(
                db_path, session_id=getattr(args, "otel_session", ""),
                after_seq=getattr(args, "after_seq", 0),
                limit=getattr(args, "limit", 0))
            if getattr(args, "dry_run", False):
                payloads = build_payloads(events, otel, signals=signals)
                result = {"ok": True, "dry_run": True,
                          "events": len(events),
                          "signals": sorted(payloads)}
                if getattr(args, "json", False):
                    result["payloads"] = payloads
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print("otel export dry-run: %d events, signals %s "
                          "(nothing sent)"
                          % (len(events), ", ".join(sorted(payloads))))
                return 0
            result = export_events(events, otel, signals=signals)
    except OtelConfigError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    except (OtelExportError, FileNotFoundError, ValueError) as exc:
        print("Styx: otel %s failed: %s" % (args.action, exc),
              file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print("otel %s: %d events, %d sessions"
              % (args.action, result["events"], result["sessions"]))
        for name in ("traces", "metrics", "logs"):
            signal = result["signals"].get(name)
            if signal:
                print("  %s: %d items, %d request(s) -> %s (HTTP %s%s)"
                      % (name, signal["items"], signal["requests"],
                         signal["endpoint"],
                         ",".join(str(code)
                                  for code in signal["status_codes"]),
                         ", %d rejected" % signal["rejected"]
                         if signal["rejected"] else ""))
        if result["skipped"]:
            print("  skipped: %s" % ", ".join(result["skipped"]))
    return 0 if result.get("ok") else 1


def cmd_lsp(args) -> int:
    """Read-only LSP query: status|diagnostics|symbols|definition|references|hover."""
    from styx_harness.lsp import LspError, query, server_status

    if args.operation == "status":
        print(json.dumps({"servers": server_status()}, indent=2))
        return 0
    config = load_config(args)
    root = str(getattr(config, "workspace", "") or ".")
    path = args.path if os.path.isabs(args.path) else os.path.join(root, args.path)
    try:
        data = query(root, path, args.operation,
                     line=args.line, column=args.column)
    except LspError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2))
    return 0


def cmd_acp(args) -> int:
    """ACP server for editors: JSON-RPC 2.0 over stdio.

    Stdout carries only JSON-RPC messages; diagnostics go to
    stderr. Each session's cwd becomes the workspace through the
    normal load_config path, so provider, permission mode, and
    every other global flag behave exactly as in `styx run`.
    Exact approvals are asked through the client
    (session/request_permission) and fail closed.
    """
    import copy as _copy

    from styx_harness.acp import AcpServer

    mock_script = None
    if getattr(args, "mock_script", ""):
        try:
            mock_script = _load_mock_script(args.mock_script)
        except (OSError, ValueError) as exc:
            print("Styx: cannot load mock script: %s" % exc,
                  file=sys.stderr)
            return 2

    def config_factory(cwd: str):
        clone = _copy.copy(args)
        clone.workspace = cwd
        # ACP sessions own their identity; a pinned --session-id
        # would collide across prompts and sessions.
        clone.session_id = ""
        return load_config(clone)

    # Debug aid for a stdio server that cannot be inspected
    # interactively: STYX_ACP_TRACEBACK_AFTER=<seconds> dumps all
    # thread stacks to stderr after that delay (protocol stdout
    # stays pure). Off unless set.
    traceback_after = os.environ.get("STYX_ACP_TRACEBACK_AFTER", "")
    if traceback_after:
        try:
            import faulthandler

            faulthandler.dump_traceback_later(
                float(traceback_after), repeat=True, file=sys.stderr)
        except (ValueError, RuntimeError):
            pass
    server = AcpServer(stdin=sys.stdin, stdout=sys.stdout,
                       stderr=sys.stderr,
                       config_factory=config_factory,
                       mock_script=mock_script)
    try:
        return server.serve()
    except KeyboardInterrupt:
        return 130


def cmd_trust(args) -> int:
    config = load_config(args)
    from styx_harness.settings import add_trust

    workspace = os.path.abspath(config.workspace)
    add_trust(workspace, styx_home=config.styx_home or None)
    print("Trusted workspace: %s" % workspace)
    print("Project hooks and permission allow rules will now load "
          "for this workspace.")
    return 0


def cmd_checkpoints(args) -> int:
    config = load_config(args)
    from styx_harness.checkpoints import CheckpointError, CheckpointManager

    manager = CheckpointManager(os.path.abspath(config.workspace),
                                config.data_dir)
    if args.action == "list":
        items = manager.list()
        if not items:
            print("no checkpoints")
            return 0
        for item in items:
            print("%s  %s  %d files  %s"
                  % (item.id[:12], item.created_at, item.files, item.label))
        return 0
    if args.action == "restore":
        if not args.checkpoint_id:
            print("checkpoints restore needs a checkpoint id",
                  file=sys.stderr)
            return 2
        # Accept the short id printed by list when it is unambiguous.
        target = args.checkpoint_id
        matches = [item.id for item in manager.list()
                   if item.id.startswith(target)]
        if len(matches) == 1:
            target = matches[0]
        try:
            result = manager.restore(target)
        except CheckpointError as exc:
            print("Styx: %s" % exc, file=sys.stderr)
            return 1
        print("Restored checkpoint %s" % result["restored"][:12])
        if result.get("deleted"):
            print("Deleted files created since: %s"
                  % ", ".join(result["deleted"]))
        return 0
    print("unknown checkpoints action", file=sys.stderr)
    return 2


def _build_context_engine(config):
    from styx_harness.context_engine import ContextEngine

    loaded = getattr(config, "loaded_settings", None)
    return ContextEngine(
        os.path.abspath(config.workspace), config.data_dir,
        trusted=bool(loaded.trusted) if loaded is not None else False,
        settings_values=loaded.values if loaded is not None else {},
        styx_home=config.styx_home or None,
        mcp_scopes=getattr(loaded, "mcp_servers", None)
        if loaded is not None else None,
        repomap_tokens=config.repomap_tokens,
        window_tokens=config.context_window_tokens,
        enable_skills=config.skills_enabled,
        enable_mcp=config.mcp_enabled)


def cmd_repomap(args) -> int:
    config = load_config(args)
    from styx_harness.repomap import render_repo_map

    result = render_repo_map(os.path.abspath(config.workspace),
                             token_budget=args.budget)
    if not result["text"]:
        print("no source files found in %s" % config.workspace)
        return 0
    print(result["text"])
    print("\nRepo-map: %d files scanned, %d shown, about %d tokens "
          "(budget %d)" % (result["files_total"], result["files_shown"],
                           result["tokens"], args.budget))
    return 0


def _learning_store(config):
    from styx_harness.learning import LearningStore

    loaded = getattr(config, "loaded_settings", None)
    return LearningStore(
        config.data_dir,
        styx_home=config.styx_home or None,
        workspace=os.path.abspath(config.workspace),
        trusted=bool(loaded.trusted) if loaded is not None else False,
        stale_days=int(getattr(config, "curator_stale_days", 14) or 14),
        archive_days=int(getattr(config, "curator_archive_days", 30)
                         or 30))


def cmd_skills(args) -> int:
    config = load_config(args)
    store = _learning_store(config)
    action = args.action
    if action in ("revoke", "unrevoke", "revoked"):
        from styx_harness.settings import styx_home_dir
        from styx_harness.skills import (load_revoked, revoke_skill,
                                         unrevoke_skill)

        home = styx_home_dir(styx_home=config.styx_home or None)
        try:
            if action == "revoked":
                entries, error = load_revoked(home)
                if error:
                    print("Styx: %s; all skills are blocked until "
                          "it is fixed or removed." % error,
                          file=sys.stderr)
                    return 1
                if not entries:
                    print("no revoked skills")
                    return 0
                for key in sorted(entries):
                    entry = entries[key]
                    print("%s  [revoked%s]%s"
                          % (entry["name"],
                             " " + entry["revoked_at"]
                             if entry["revoked_at"] else "",
                             " " + entry["reason"]
                             if entry["reason"] else ""))
                return 0
            if not args.name:
                print("skills %s needs a skill name" % action,
                      file=sys.stderr)
                return 2
            if action == "revoke":
                entry = revoke_skill(
                    home, args.name,
                    reason=getattr(args, "reason", "") or "")
                print("Revoked skill %s%s; it will not load from "
                      "any source until unrevoked."
                      % (entry["name"],
                         " (%s)" % entry["reason"]
                         if entry["reason"] else ""))
                return 0
            if unrevoke_skill(home, args.name):
                print("Unrevoked skill %s; it can load again."
                      % args.name)
                return 0
            print("Skill %s was not revoked." % args.name)
            return 0
        except (ValueError, OSError) as exc:
            print("Styx: %s" % exc, file=sys.stderr)
            return 1
    if action in ("propose", "inbox", "approve", "reject", "rollback",
                  "pin", "unpin", "restore"):
        from styx_harness.learning import render_inbox, render_proposal

        try:
            if action == "propose":
                body = getattr(args, "body", "") or ""
                if getattr(args, "body_file", ""):
                    with open(args.body_file, "r",
                              encoding="utf-8") as handle:
                        body = handle.read()
                support_content = getattr(args, "support_content", "") or ""
                if getattr(args, "support_file", ""):
                    with open(args.support_file, "r",
                              encoding="utf-8") as handle:
                        support_content = handle.read()
                entry = store.propose_skill(
                    getattr(args, "skill_action", "") or "create",
                    args.name,
                    description=getattr(args, "description", "") or "",
                    body=body,
                    old_text=getattr(args, "old_text", "") or "",
                    new_text=getattr(args, "new_text", "") or "",
                    support_path=getattr(args, "support_path", "") or "",
                    support_content=support_content,
                    rationale=getattr(args, "rationale", "") or "",
                    confidence=getattr(args, "confidence", None),
                    author="cli")
                print("Staged skill proposal %s (%s %s); review with: "
                      "styx inbox show %s"
                      % (entry["id"], entry["action"],
                         entry["skill_name"], entry["id"]))
                return 0
            if action == "inbox":
                pending = [entry for entry in store.pending()
                           if entry.get("kind") in ("skill",
                                                    "consolidation")]
                print(render_inbox(pending))
                return 0
            if action in ("approve", "reject"):
                if not args.name:
                    print("skills %s needs a proposal id" % action,
                          file=sys.stderr)
                    return 2
                entry = (store.approve(args.name)
                         if action == "approve"
                         else store.reject(args.name))
                print("%s %s (%s %s)"
                      % ("Approved" if action == "approve"
                         else "Rejected", entry["id"],
                         entry.get("action", ""),
                         entry.get("skill_name", "")))
                if entry.get("applied_path"):
                    print("Applied to: %s" % entry["applied_path"])
                if entry.get("ledger_id"):
                    print("Ledger: %s" % entry["ledger_id"])
                return 0
            if action == "rollback":
                if not args.name:
                    print("skills rollback needs a ledger hash",
                          file=sys.stderr)
                    return 2
                result = store.rollback(args.name, target_kind="skill")
                print("Rolled back skill %s to sha256 %s (ledger %s)"
                      % (result["target"],
                         result["restored_sha256"][:12],
                         result["ledger_id"][:12]))
                return 0
            if action in ("pin", "unpin"):
                if not args.name:
                    print("skills %s needs a skill name" % action,
                          file=sys.stderr)
                    return 2
                store.set_pinned(args.name, action == "pin")
                print("Skill %s %s; the curator will %s it."
                      % (args.name,
                         "pinned" if action == "pin" else "unpinned",
                         "skip" if action == "pin" else "age"))
                return 0
            if action == "restore":
                if not args.name:
                    print("skills restore needs a skill name",
                          file=sys.stderr)
                    return 2
                result = store.restore_skill(args.name)
                print("Restored skill %s to %s"
                      % (result["name"], result["path"]))
                return 0
        except (ValueError, OSError) as exc:
            print("Styx: %s" % exc, file=sys.stderr)
            return 1
    engine = _build_context_engine(config)
    try:
        for warning in engine.warnings:
            print("Warning: %s" % warning, file=sys.stderr)
        if action == "list":
            telemetry = store.telemetry()["skills"]
            if engine.skills.revoked_error:
                print("all skills blocked: %s"
                      % engine.skills.revoked_error)
            if not engine.skills.skills \
                    and not engine.mcp.prompt_index() \
                    and not store.archived_skill_names() \
                    and not engine.skills.revoked \
                    and not engine.skills.revoked_error:
                print("no skills discovered")
                return 0
            for name in engine.skills.names():
                skill = engine.skills.skills[name]
                record = telemetry.get(name, {})
                state = record.get("state", "active")
                pinned = " pinned" if record.get("pinned") else ""
                print("%s  [%s] %s (state %s%s, invoked %d, "
                      "success %d, failure %d)"
                      % (name, skill.source,
                         skill.description[:100], state, pinned,
                         int(record.get("invoked", 0)),
                         int(record.get("success", 0)),
                         int(record.get("failure", 0))))
            for server, prompt, description, arguments in \
                    engine.mcp.prompt_index():
                print("mcp__%s__%s  [mcp:%s] %s (MCP prompt skill; "
                      "invoke with /mcp__%s__%s in the REPL)"
                      % (server, prompt, server, description[:100],
                         server, prompt))
            for name in store.archived_skill_names():
                if name.casefold() in engine.skills.revoked:
                    print("%s  [archived+revoked] restore refused "
                          "until unrevoked: styx skills unrevoke %s"
                          % (name, name))
                else:
                    print("%s  [archived] restorable with: "
                          "styx skills restore %s" % (name, name))
            for name in engine.skills.revoked_names():
                entry = engine.skills.revoked[name.casefold()]
                print("%s  [revoked] blocked from loading%s; "
                      "unrevoke with: styx skills unrevoke %s"
                      % (name,
                         " (%s)" % entry["reason"]
                         if entry["reason"] else "", name))
            return 0
        if action == "show":
            try:
                if (args.name or "").startswith("mcp__"):
                    print(fetch_mcp_prompt(
                        engine, _permission_rules(config), args.name))
                else:
                    print(engine.skills.invoke(args.name))
            except Exception as exc:
                print("Styx: %s" % exc, file=sys.stderr)
                return 1
            return 0
        print("unknown skills action", file=sys.stderr)
        return 2
    finally:
        engine.close()


def cmd_inbox(args) -> int:
    config = load_config(args)
    store = _learning_store(config)
    from styx_harness.learning import render_inbox, render_proposal

    try:
        if args.action == "list":
            print(render_inbox(store.pending()))
            return 0
        if not args.proposal_id:
            print("inbox %s needs a proposal id" % args.action,
                  file=sys.stderr)
            return 2
        if args.action == "show":
            print(render_proposal(store.show_proposal(args.proposal_id)))
            return 0
        if args.action == "approve":
            entry = store.approve(args.proposal_id)
            print("Approved %s (%s %s)"
                  % (entry["id"], entry.get("kind", ""),
                     entry.get("action", "")))
            if entry.get("applied_path"):
                print("Applied to: %s" % entry["applied_path"])
            if entry.get("ledger_id"):
                print("Ledger: %s" % entry["ledger_id"])
            return 0
        if args.action == "reject":
            entry = store.reject(args.proposal_id)
            print("Rejected %s; no skill or memory file was touched."
                  % entry["id"])
            return 0
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    print("unknown inbox action", file=sys.stderr)
    return 2


def cmd_search(args) -> int:
    config = load_config(args)
    from styx_harness.session_search import (
        SessionSearch, render_search_result)

    search = SessionSearch(
        os.path.join(config.data_dir, "events.sqlite3"))
    try:
        mode = getattr(args, "mode", "discovery") or "discovery"
        if mode == "discovery":
            if not args.query:
                print("search needs a query", file=sys.stderr)
                return 2
            result = search.discovery(
                args.query, limit=args.limit,
                session_id=getattr(args, "session", "") or "")
        elif mode == "scroll":
            result = search.scroll(
                args.session, around_seq=args.around or 0,
                around_event_id=getattr(args, "event", "") or "")
        elif mode == "read":
            result = search.read(args.session, limit=args.limit)
        elif mode == "browse":
            result = search.browse(limit=args.limit)
        else:
            print("unknown search mode", file=sys.stderr)
            return 2
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    finally:
        search.close()
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(render_search_result(result))
    return 0


def cmd_journey(args) -> int:
    config = load_config(args)
    from styx_harness.learning import render_journey

    store = _learning_store(config)
    print(render_journey(store.journey(limit=args.limit)))
    return 0


def _learn_fetch_fn(config, approved: bool):
    """URL learning through the web_fetch gate: exact approval first."""
    def fetch(url: str) -> str:
        from styx_harness.tools.web import (
            WebFetchTool, web_options_from_config)

        options = web_options_from_config(config)
        if config.sandbox != "off" and not config.allow_network:
            options.network_blocked_reason = (
                "network is blocked by the sandbox dial (sandbox %s, "
                "network off)" % config.sandbox)
        if not approved:
            verdict = cli_approval_callback(
                "web_fetch %s" % url, os.path.abspath(config.workspace),
                "medium", ["learn from URL: %s" % url])
            if verdict is not True:
                raise ValueError(
                    "web_fetch not approved; nothing was fetched")
        tool = WebFetchTool(options)
        result = tool.execute({"url": url})
        if not result.ok:
            raise ValueError("web_fetch failed: %s" % result.error)
        title = str(result.data.get("title") or "")
        content = str(result.data.get("content") or "")
        return ("# %s\n\n%s" % (title, content)) if title else content
    return fetch


def cmd_learn(args) -> int:
    config = load_config(args)
    from styx_harness.events.store import EventStore
    from styx_harness.learning import learn_from_source

    store = _learning_store(config)
    event_store = EventStore(
        os.path.join(config.data_dir, "events.sqlite3"))
    try:
        entry = learn_from_source(
            store, args.source, name=getattr(args, "name", "") or "",
            event_store=event_store,
            fetch_fn=_learn_fetch_fn(
                config, approved=bool(getattr(args, "yes", False))),
            author="cli")
    except (ValueError, OSError) as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    finally:
        event_store.close()
    print("Staged skill proposal %s (create %s) from %s; review "
          "with: styx inbox show %s"
          % (entry["id"], entry["skill_name"], args.source,
             entry["id"]))
    return 0


def cmd_reflect(args) -> int:
    config = load_config(args)
    from styx_harness.events.store import EventStore
    from styx_harness.learning import run_reflection

    mock_script = None
    if getattr(args, "mock_script", ""):
        with open(args.mock_script, "r", encoding="utf-8") as handle:
            mock_script = json.load(handle)
    if getattr(args, "reflection_model", ""):
        config.model = args.reflection_model
    try:
        provider = build_provider(config, mock_script)
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    store = _learning_store(config)
    event_store = EventStore(
        os.path.join(config.data_dir, "events.sqlite3"))
    try:
        record = run_reflection(store, event_store, args.session,
                                provider, mode="manual")
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    finally:
        event_store.close()
    print("Reflection on session %s: %d proposal(s) staged, %d "
          "rejected, usage %s, cost %s"
          % (args.session, len(record["proposals"]),
             len(record["rejected"]), record["usage"],
             ("USD %.6f" % record["cost_usd"])
             if record["cost_known"] else "unknown"))
    for item in record["proposals"]:
        print("  proposal %s (%s %s -> %s)"
              % (item["id"], item["kind"], item["action"],
                 item["target"]))
    for item in record["rejected"]:
        print("  rejected %s: %s" % (item["tool"], item["error"]))
    if record["proposals"]:
        print("Review with: styx inbox list")
    return 0


def cmd_curator(args) -> int:
    config = load_config(args)
    store = _learning_store(config)
    if args.action == "status":
        telemetry = store.telemetry()["skills"]
        if not telemetry and not store.user_skill_names():
            print("no user skills tracked yet")
            return 0
        for name in sorted(set(store.user_skill_names())
                           | set(telemetry)):
            record = telemetry.get(name, {})
            print("%s  state=%s pinned=%s references=%s loaded=%d "
                  "invoked=%d success=%d failure=%d last_used=%s"
                  % (name, record.get("state", "active"),
                     bool(record.get("pinned")),
                     ",".join(record.get("references") or []) or "-",
                     int(record.get("loaded", 0)),
                     int(record.get("invoked", 0)),
                     int(record.get("success", 0)),
                     int(record.get("failure", 0)),
                     record.get("last_used_at") or "-"))
        for name in store.archived_skill_names():
            print("%s  state=archived (restorable: styx skills "
                  "restore %s)" % (name, name))
        print("Ledger entries: %d (%s)"
              % (len(store.ledger_entries()), store.ledger_path))
        return 0
    if args.action == "run":
        report = store.curator_run(
            dry_run=bool(getattr(args, "dry_run", False)),
            consolidate=bool(getattr(args, "consolidate", False)))
        prefix = "Dry run: " if report["dry_run"] else ""
        for label in ("stale", "archived", "skipped", "active"):
            for item in report[label]:
                detail = item.get("reason") or (
                    "unused %.1f days" % item.get("age_days", 0))
                print("%s%s: %s (%s)" % (prefix, label, item["name"],
                                         detail))
        for item in report["consolidation_proposals"]:
            print("consolidation proposal %s: merge %s into %s "
                  "(similarity %.2f); approve with: styx inbox "
                  "approve %s"
                  % (item["id"], ", ".join(item["sources"]),
                     item["target"], item["similarity"], item["id"]))
        if not any(report[label] for label in
                   ("stale", "archived", "skipped", "active")):
            print("no user skills to age")
        return 0
    print("unknown curator action", file=sys.stderr)
    return 2


def cmd_trajectory(args) -> int:
    config = load_config(args)
    if args.action != "export":
        print("unknown trajectory action", file=sys.stderr)
        return 2
    if not args.out:
        print("trajectory export needs --out <file>", file=sys.stderr)
        return 2
    from styx_harness.events.store import EventStore
    from styx_harness.learning import export_trajectory

    event_store = EventStore(
        os.path.join(config.data_dir, "events.sqlite3"))
    try:
        result = export_trajectory(event_store, args.session, args.out)
    except (ValueError, OSError) as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 1
    finally:
        event_store.close()
    print("Exported %d session(s), %d lines, format %s to %s"
          % (len(result["sessions"]), result["lines"],
             result["format"], result["out"]))
    return 0


def cmd_context(args) -> int:
    config = load_config(args)
    engine = _build_context_engine(config)
    try:
        messages = engine.initial_messages("(context inspection)")
        from styx_harness.context_engine import CONTEXT_TOOL_SCHEMAS

        print(engine.render_report(messages, list(CONTEXT_TOOL_SCHEMAS)))
        return 0
    finally:
        engine.close()


def cmd_agents(args) -> int:
    config = load_config(args)
    loaded = getattr(config, "loaded_settings", None)
    from styx_harness.delegation import ProfileLibrary

    library = ProfileLibrary.discover(
        os.path.abspath(config.workspace),
        trusted=bool(loaded.trusted) if loaded is not None else False,
        styx_home=config.styx_home or None)
    for warning in library.warnings:
        print("Warning: %s" % warning, file=sys.stderr)
    if args.action == "list":
        for profile in library.delegatable():
            print("%s  [%s] %s" % (profile.name, profile.source,
                                   profile.description[:120]))
        for name in sorted(library.profiles):
            profile = library.profiles[name]
            if profile.hidden:
                print("%s  [system, hidden, not delegatable] %s"
                      % (profile.name, profile.description[:100]))
        return 0
    if args.action == "resume":
        return _cmd_agents_resume(args, config)
    if args.action == "show":
        profile = library.get(args.name)
        if profile is None:
            print("Styx: unknown agent profile %r" % args.name,
                  file=sys.stderr)
            return 1
        print("name: %s" % profile.name)
        print("description: %s" % profile.description)
        print("source: %s%s" % (profile.source,
                                " (%s)" % profile.path
                                if profile.path else ""))
        print("model: %s" % (profile.model or "(parent model)"))
        print("tools: %s" % (", ".join(profile.tools)
                             if profile.tools is not None
                             else "(inherit parent, intersected)"))
        print("permission_mode: %s"
              % (profile.permission_mode or "(inherit parent)"))
        print("skills: %s" % (", ".join(profile.skills) or "none"))
        print("isolation: %s" % (profile.isolation or "none"))
        print("hidden: %s" % ("yes" if profile.hidden else "no"))
        if profile.body:
            print("\n%s" % profile.body)
        return 0
    print("unknown agents action", file=sys.stderr)
    return 2


def _cmd_agents_resume(args, config) -> int:
    """Resume an interrupted subagent child with its restrictions.

    The delegate_state persisted on the child session carries the
    envelope, tool allowlist, allowed paths, permission mode,
    workspace, and contract. Restoring all of them is the point:
    a plain sessions resume would hand the child the full tool
    set it never had.
    """
    if not args.name:
        print("agents resume needs a child session id",
              file=sys.stderr)
        return 2
    sessions = SessionManager(config.data_dir)
    try:
        previous = sessions.load(args.name)
    except Exception as exc:
        print("Styx: cannot load child session: %s" % exc,
              file=sys.stderr)
        return 1
    state = previous.get("delegate_state") or {}
    if not state:
        print("Styx: session %s has no delegate state; it was "
              "not a subagent child. Use `styx sessions resume "
              "%s --task ...` for a root session."
              % (args.name, args.name), file=sys.stderr)
        return 1
    workspace = str(state.get("workspace") or "")
    if workspace and os.path.isdir(workspace):
        config.workspace = workspace
    if state.get("permission_mode"):
        config.permission_mode = str(state["permission_mode"])
    config.session_id = args.name
    presence_handle = _presence_acquire(
        config.data_dir, args.name, "terminal")
    task = args.task or (
        "Continue the interrupted objective from where it "
        "stopped. Check current state before repeating any side "
        "effect, then finish: %s"
        % (state.get("envelope") or {}).get("objective", ""))
    mock_script = None
    if getattr(args, "mock_script", ""):
        with open(args.mock_script, "r", encoding="utf-8") as handle:
            mock_script = json.load(handle)
    try:
        runtime, _s, _m = make_runtime(
            config, task, mock_script,
            interactive=getattr(args, "interactive", False),
            allowed_tools=list(state.get("tools") or []),
            allowed_paths=list(state.get("allowed_paths") or []),
            depth=int(state.get("depth", 1) or 1),
            system_extra=str(state.get("system_extra") or ""),
            parent_session_id=str(
                state.get("parent_session_id") or ""))
    except ValueError as exc:
        _presence_release(presence_handle)
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    from styx_harness.sessions.manager import repair_messages

    messages, repairs = repair_messages(previous.get("messages"))
    if repairs:
        print("Repaired %d interrupted message(s) from the "
              "previous run" % repairs, file=sys.stderr)
    runtime.session = previous
    runtime._started = True
    state["status"] = "running"
    state["resume_count"] = int(state.get("resume_count", 0) or 0) + 1
    previous["delegate_state"] = state
    sessions.save(previous)
    try:
        result = runtime.run(task=task, messages=messages or None)
    finally:
        _presence_release(presence_handle)
    state["status"] = result.get("status", "stopped")
    previous["delegate_state"] = state
    sessions.save(previous)
    from styx_harness.tui import Theme, render_final, render_run_footer
    print(render_final(Theme(), result.get("summary", ""),
                       files=result.get("files_changed", ""),
                       commands=result.get("commands_run"),
                       failures=result.get("failures")))
    print(render_run_footer(
        Theme(), result.get("status", ""),
        result.get("tool_calls", 0), result.get("usage", {}),
        result.get("cost_known"), result.get("cost_usd", 0.0),
        result.get("session_id", "")))
    return 0 if result.get("status") == "finished" else 1


def _background_inner_argv(args, config, session_id: str = "") -> list:
    argv = ["run", "--task", args.task,
            "--profile", config.profile,
            "--workspace", os.path.abspath(config.workspace),
            "--data-dir", os.path.abspath(config.data_dir),
            "--provider", config.provider,
            "--permission-mode", config.permission_mode,
            "--sandbox", config.sandbox]
    if session_id:
        argv += ["--session-id", session_id]
    if config.model:
        argv += ["--model", config.model]
    if config.base_url:
        argv += ["--base-url", config.base_url]
    if getattr(args, "mock_script", ""):
        argv += ["--mock-script",
                 os.path.abspath(args.mock_script)]
    if config.auto_approve_medium:
        argv.append("--auto-approve-medium")
    if config.auto_approve_high:
        argv.append("--auto-approve-high")
    if config.allow_network:
        argv.append("--allow-network")
    if config.trust_workspace:
        argv.append("--trust-workspace")
    if config.sandbox_required:
        argv.append("--sandbox-required")
    if getattr(args, "output_format", "text") == "json":
        argv += ["--output-format", "json"]
    if getattr(args, "output_schema", ""):
        argv += ["--output-schema",
                 os.path.abspath(args.output_schema)]
    return argv


def cmd_background(args) -> int:
    config = load_config(args)
    from styx_harness.background import (
        DEFAULT_STALL_SECONDS, cancel_background, list_states,
        load_state, read_output, refresh_status, resume_background,
        start_background)

    stall = getattr(args, "stall_seconds", None) \
        or DEFAULT_STALL_SECONDS
    if args.action == "start":
        if not getattr(args, "task", ""):
            print("background start needs --task", file=sys.stderr)
            return 2
        import uuid as _uuid

        session_id = _uuid.uuid4().hex[:12]
        state = start_background(
            config.data_dir,
            _background_inner_argv(args, config, session_id),
            task=args.task, profile=config.profile,
            session_id=session_id)
        print("Background session %s started (pid %s)."
              % (state["id"], state["pid"]))
        print("Status: styx background status %s" % state["id"])
        print("Output: styx background output %s" % state["id"])
        return 0
    if args.action == "list":
        states = list_states(config.data_dir, stall_seconds=stall)
        if not states:
            print("no background sessions")
            return 0
        for state in states:
            print("%s  %s  %s" % (state["id"], state["status"],
                                  state.get("task", "")[:80]))
        return 0
    if not getattr(args, "background_id", ""):
        print("background %s needs a session id" % args.action,
              file=sys.stderr)
        return 2
    try:
        if args.action == "status":
            view = refresh_status(
                config.data_dir,
                load_state(config.data_dir, args.background_id),
                stall_seconds=stall)
            print(json.dumps(view, indent=2, sort_keys=True,
                             default=str))
            return 0
        if args.action == "output":
            sys.stdout.write(read_output(config.data_dir,
                                         args.background_id))
            return 0
        if args.action == "resume":
            try:
                state = resume_background(
                    config.data_dir, args.background_id,
                    task=getattr(args, "task", "") or "")
            except ValueError as exc:
                print("Styx: %s" % exc, file=sys.stderr)
                return 1
            print("Background session %s resumed as %s (pid %s, "
                  "mode %s)."
                  % (args.background_id, state["id"], state["pid"],
                     state.get("resume_mode", "")))
            if state.get("resume_mode") == "rerun":
                print("No persisted messages were found, so the "
                      "original task reruns from scratch.")
            print("Status: styx background status %s" % state["id"])
            print("Output: styx background output %s" % state["id"])
            return 0
        if args.action == "cancel":
            result = cancel_background(config.data_dir,
                                       args.background_id)
            if result["ok"]:
                print("Background session %s cancelled."
                      % args.background_id)
                return 0
            print("Styx: %s" % result["error"], file=sys.stderr)
            return 1
    except (OSError, ValueError) as exc:
        print("Styx: background session not found: %s" % exc,
              file=sys.stderr)
        return 1
    print("unknown background action", file=sys.stderr)
    return 2


def cmd_background_worker(args) -> int:
    """Detached worker entry; not a user-facing command."""
    config = load_config(args)
    from styx_harness.background import run_worker

    def run_inner(argv):
        inner_args = build_parser().parse_args(argv)
        return _dispatch(inner_args)

    return run_worker(config.data_dir, args.background_id, run_inner)


def cmd_worktree(args) -> int:
    config = load_config(args)
    from styx_harness.worktree import (
        cleanup, diff_summary, list_records, load_record, merge_back)

    if args.action == "list":
        records = list_records(config.data_dir)
        if not records:
            print("no isolated worktrees")
            return 0
        for record in records:
            diff = diff_summary(record) \
                if os.path.isdir(record.get("path", "")) else \
                {"summary": "checkout missing"}
            print("%s  %s  %s  %s" % (
                record["id"], record["kind"], record["status"],
                diff["summary"]))
            print("  path: %s" % record["path"])
        return 0
    if not getattr(args, "worktree_id", ""):
        print("worktree %s needs an id" % args.action,
              file=sys.stderr)
        return 2
    try:
        if args.action == "merge":
            result = merge_back(config.data_dir, args.worktree_id,
                                force=bool(getattr(args, "force", False)))
            if not result["ok"]:
                print("Styx: %s" % result["error"], file=sys.stderr)
                return 1
            print("Merged worktree %s into %s"
                  % (args.worktree_id, config.workspace))
            for item in result["applied"]:
                print("  %s" % item)
            if not result["applied"]:
                print("  no file changes to apply")
            return 0
        if args.action == "discard":
            record = load_record(config.data_dir, args.worktree_id)
            removed = cleanup(config.data_dir, record)
            print("Discarded worktree %s (%s)"
                  % (args.worktree_id,
                     "removed" if removed else "already gone"))
            return 0
    except (OSError, ValueError) as exc:
        print("Styx: worktree not found: %s" % exc, file=sys.stderr)
        return 1
    print("unknown worktree action", file=sys.stderr)
    return 2


SLASH_HELP = """Slash commands:
  /help          show this help
  /plan          toggle plan mode (read-only, plan file output)
  /permissions   show permission mode and rules
  /config        explain settings scopes and provenance
  /checkpoints   list checkpoints
  /rewind [n] [both|code|conversation|summary]
                 picker, or restore code and/or conversation
  /context       context budget by category (estimates)
  /skills        list skills (including MCP prompts); /skills
                 <name> shows one body; /skills inbox lists
                 skill proposals
  /mcp__<server>__<prompt> [args]
                 load an MCP prompt as a skill and send it as
                 your message (args: key=value or positional;
                 content is untrusted external data)
  /memory        show bounded memory and pending proposals
  /inbox         learning inbox; /inbox show|approve|reject <id>
  /learn <src>   distil a file, URL, or session into a skill proposal
  /journey       audit timeline of learnings
  /search <q>    FTS5 search over past sessions
  /reflect       reflect on this session into the inbox
  /compact       compact the conversation now, with re-injection
  /agents        list delegatable subagent profiles
  /background    list background sessions
  /profile       show the active isolated profile and its paths
  /cron          list cron jobs for this profile
  /recipes       list recipes for this profile
  /gateway       gateway status (telegram, discord, slack,
                 email, signal, whatsapp)
  /plugins       list code plugins and refusals
  /mcp           list MCP servers, deferred tools, and prompts
  /model [name]  show provider and model, or switch model mid-session
  /effort [level|auto]
                 show or set reasoning effort (low, medium, high,
                 xhigh, max; auto omits it from the payload).
                 Shift+Up/Down steps it in the full-screen TUI
  /image <path>  attach an image to your next message
                 (repeatable; /image clear drops attachments)
  /advisor [q]   consult the advisor model for a second opinion
                 (advisory only; capped per session)
  /goal <text>   standing goal: starts now, a judge checks after
                 each turn and auto-continues until met or the
                 turn budget (default 250) runs out
  /goal pause|resume [N]|clear|status
                 pause, resume (N = fresh round of N turns),
                 drop, or show the standing goal
  /goal add <criterion>|subgoals|remove <N|all>
                 manage subgoal criteria without restarting;
                 /goal -- <text> sets a goal starting with a
                 control word
  /team [name]   agent teams: roster, unread peer messages,
                 shared tasks (join/send via the team tool or
                 styx team)
  /workflows [id] dynamic workflow runs: list, or show one run
                 (run/resume via the workflow tool or
                 styx workflow)
  /status        status line: model, mode, context, cost
  /commands      slash command palette (all commands)
  /exit          leave the REPL
Typing a partial slash command (for example /mem) lists matches.
Anything else is sent as a task. Approvals are exact, per command.
Full-screen (styx tui): Alt+Enter newline, Tab completes slash,
PgUp/PgDn scrollback, mouse wheel/click optional (--no-mouse),
Ctrl-L clears scrollback, Ctrl-D or /exit leaves.
Web tools (web_fetch, web_search) ask for exact approval showing
the URL or query, unless a WebFetch/WebSearch allow rule covers it."""


SLASH_COMMANDS = [
    ("/help", "show slash help"), ("/commands", "slash command palette"),
    ("/status", "model, mode, context, cost"),
    ("/model", "show or switch model mid-session"),
    ("/effort", "show or set reasoning effort"),
    ("/image", "attach image to next message"),
    ("/advisor", "consult advisor model (advisory, capped)"),
    ("/goal", "standing goal loop: set, pause, resume, status"),
    ("/team", "agent teams: roster, inbox, shared tasks"),
    ("/workflows", "dynamic workflow runs: list or show"),
    ("/plan", "toggle plan mode"), ("/permissions", "mode and rules"),
    ("/style", "show or switch output style"),
    ("/config", "settings scopes"), ("/checkpoints", "list checkpoints"),
    ("/rewind", "restore code and/or conversation"),
    ("/context", "context budget by category"),
    ("/skills", "skill library and curator state"),
    ("/memory", "bounded memory and proposals"),
    ("/inbox", "learning inbox approvals"), ("/learn", "distil into a proposal"),
    ("/journey", "learning audit timeline"), ("/search", "search past sessions"),
    ("/reflect", "reflect into the inbox"), ("/compact", "compact conversation"),
    ("/agents", "subagent profiles"), ("/background", "background sessions"),
    ("/profile", "active isolated profile"), ("/cron", "cron jobs"),
    ("/recipes", "recipes"), ("/gateway", "gateway status"),
    ("/plugins", "code plugins"), ("/mcp", "MCP servers, tools, prompts"),
    ("/exit", "leave the REPL"),
]


def mcp_prompt_slash_commands(engine) -> list:
    """Dynamic slash rows for MCP prompts, beside local skills."""
    if engine is None:
        return []
    rows = []
    for server, prompt, description, arguments in \
            engine.mcp.prompt_index():
        args = " ".join(
            arg["name"] + ("" if arg.get("required") else "?")
            for arg in arguments)
        rows.append((
            "/mcp__%s__%s" % (server, prompt),
            "MCP prompt skill%s: %s" % (
                (" [" + args + "]") if args else "",
                description or "load and send as your message")))
    return rows


def slash_commands_for(engine) -> list:
    return SLASH_COMMANDS + mcp_prompt_slash_commands(engine)


def render_slash_palette(prefix: str = "", commands=None) -> str:
    rows = [(name, desc) for name, desc in (commands or SLASH_COMMANDS)
            if name.startswith(prefix)]
    if not rows:
        return "no slash command matches %s; /commands lists all" % prefix
    from styx_harness.tui import Theme, render_slash

    return render_slash(Theme(), rows)


def _permission_rules(config):
    loaded = getattr(config, "loaded_settings", None)
    if loaded is None:
        return None
    from styx_harness.policy.rules import PermissionRules

    return PermissionRules(
        deny=[rule for rule, _scope in loaded.permissions.get("deny", [])],
        ask=[rule for rule, _scope in loaded.permissions.get("ask", [])],
        allow=[rule for rule, _scope
               in loaded.permissions.get("allow", [])])


def fetch_mcp_prompt(engine, rules, namespaced: str,
                     argument_text: str = "") -> str:
    """User-initiated MCP prompt load for slash/CLI surfaces.

    The user typing the command is the approval, as in Claude
    Code; a permission deny rule still blocks the fetch, and
    argument validation runs before any fetch. Raises ValueError
    or McpError with a printable message.
    """
    server, prompt, values = engine.mcp.prepare_prompt(
        namespaced, argument_text=argument_text)
    if rules is not None:
        info = rules.explain_mcp(server, prompt, values)
        if info.get("decision") == "deny":
            raise ValueError(
                "permission rule denied: %s" % info.get("rule"))
    return engine.mcp.invoke_prompt(namespaced, arguments=values)


def _clean_notice(text) -> str:
    """Strip terminal escapes from catalog-controlled notice text."""
    import re as _re

    return _re.sub(r"[\x00-\x1f\x7f]", " ", str(text or ""))


def cmd_repl(args) -> int:
    config = load_config(args)
    # --continue / --resume [id] / --session-id <existing> all
    # restore the prior conversation, not just its id.
    previous, resume_error = _resolve_resume(config, args)
    if resume_error:
        print("Styx: %s" % resume_error, file=sys.stderr)
        return 2
    # Presence: a resumed session may still be open in the
    # desktop or another terminal; warn before make_runtime,
    # register for the REPL's lifetime.
    presence_surface = "tui" if getattr(
        args, "fullscreen", False) else "repl"
    presence_handle = None
    if previous is not None:
        presence_handle = _presence_acquire(
            config.data_dir, config.session_id, presence_surface)
    mock_script = None
    if getattr(args, "mock_script", ""):
        with open(args.mock_script, "r", encoding="utf-8") as handle:
            mock_script = json.load(handle)
    try:
        runtime, _sessions, _memory = make_runtime(
            config, "interactive session", mock_script, interactive=True)
    except ValueError as exc:
        _presence_release(presence_handle)
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    if presence_handle is None:
        # Fresh session: register it so another surface resuming
        # it while this REPL is open gets the notice.
        presence_handle = _presence_acquire(
            config.data_dir, str(runtime.session.get("id") or ""),
            presence_surface)
    import atexit as _atexit

    _atexit.register(_presence_release, presence_handle)
    from styx_harness.tui import (
        StreamPrinter, Theme, make_event_printer, read_multiline,
        Spinner, render_banner, render_composer_bottom,
        render_composer_top, render_hint, render_prompt,
        render_status, save_history,
        setup_readline)

    history_path = os.path.join(
        str(getattr(config, "styx_home", "") or ""), "repl_history")
    # MCP prompts join the palette/completion as dynamic slash
    # commands beside the static ones, on both surfaces.
    slash_commands = slash_commands_for(runtime.context_engine)
    # Full-screen is opt-in (`styx tui` / `repl --fullscreen`); where
    # curses or a TTY is missing (Windows, pipes) the line REPL below
    # is the fallback and says so once.
    session = None
    if getattr(args, "fullscreen", False):
        from styx_harness.tui import (
            FullscreenApp, FullscreenSession, fullscreen_unavailable_reason,
            load_history)

        reason = fullscreen_unavailable_reason()
        if reason:
            print("Styx: %s; using line REPL" % reason, file=sys.stderr)
        else:
            mouse = getattr(args, "mouse", True) and \
                os.environ.get("STYX_TUI_MOUSE", "").strip() != "0"
            app = FullscreenApp(
                slash_commands,
                title="✳ Styx %s · %s/%s · %s" % (
                    __version__, config.provider,
                    config.effective_model() or "not set",
                    runtime.workspace.root),
                status=format_status_line(config, runtime),
                history=load_history(history_path),
                mode=config.permission_mode,
                effort=getattr(config, "effort", ""),
                next_prompt_suggestions=getattr(
                    config, "next_prompt_suggestions", True))

            def _on_effort(level):
                # Shift+Up/Down in the TUI: same in-place retune
                # as /effort, status row refreshed immediately.
                config.effort = level
                try:
                    runtime.provider.effort = level
                except Exception:
                    pass
                session.set_status(format_status_line(
                    config, runtime, messages))

            app.on_effort = _on_effort
            session = FullscreenSession(app, mouse=mouse)
            try:
                session.start()
            except Exception as exc:
                print("Styx: full-screen failed (%s); using line REPL"
                      % exc, file=sys.stderr)
                session.close()
                session = None
            else:
                import atexit

                atexit.register(session.close)
                session.install_stdout()
                runtime.approval_callback = session.approval_callback
                # Mid-turn steering: Enter while busy queues into
                # the runtime, Esc/Ctrl-C cancel the running turn.
                session.on_steer = runtime.steer
                session.on_interrupt = runtime.cancel
                session.queued_count_fn = \
                    lambda: len(runtime.pending_steers())
    theme = Theme(enabled=False) if session is not None else Theme()
    if session is not None:
        # Styled segments, not print(): the banner keeps its colors
        # in the full-screen scrollback instead of flattening.
        from styx_harness.tui import render_banner_segments

        session.app.append_styled(render_banner_segments(
            __version__, runtime.workspace.root, config.provider,
            config.effective_model() or "not set",
            config.permission_mode,
            getattr(config, "profile", "default"),
            ascii=session.app.ascii))
        session.draw()
    else:
        print(render_banner(
            theme, __version__, runtime.workspace.root, config.provider,
            config.effective_model() or "not set",
            config.permission_mode,
            getattr(config, "profile", "default")))
    if runtime.terminal.sandbox is not None:
        print(render_status(theme, runtime.terminal.sandbox.describe()))
    print(render_status(theme, format_status_line(config, runtime)))
    # Stage 67: one-time marketplace update notices from the last
    # scheduled check, then a throttled background check for the
    # next session (auto applies only gated updates; updated code
    # loads in new sessions, never mid-session).
    _profile_home = str(getattr(config, "styx_home", "") or "")
    if _profile_home:
        try:
            from styx_harness.marketplace import (
                consume_update_notices, resolve_update_policy,
                run_scheduled_update_check)

            for _notice in consume_update_notices(_profile_home):
                print(render_status(theme, _clean_notice(_notice)))
            # One source of truth: profile settings + env, the
            # same policy the marketplace CLI and desktop read.
            # Workspace settings never decide auto-install.
            _policy = resolve_update_policy(_profile_home)
            if _policy["warning"]:
                print(render_status(theme, _policy["warning"]))
            if _policy["mode"] != "off":
                import threading as _threading

                _threading.Thread(
                    target=run_scheduled_update_check,
                    args=(_profile_home, _policy["mode"],
                          _policy["check_hours"]),
                    daemon=True).start()
        except Exception:
            pass  # update notices never break a session start
    if session is None:
        print(render_hint(theme))
        setup_readline([name for name, _ in slash_commands], history_path)
        spinner = Spinner(theme)
        streamer = StreamPrinter(theme, spinner=spinner)
        runtime.event_callback = make_event_printer(theme, spinner=spinner)
    else:
        spinner = None
        streamer = StreamPrinter(theme, session.writer("assistant"))
        runtime.event_callback = make_event_printer(
            theme, session.writer("tool"))
    runtime.stream_callback = streamer.delta
    messages = None
    if previous is not None:
        # Continue the same session record and conversation.
        runtime.session = previous
        runtime._started = True
        messages = _restored_messages(previous) or None
        print(render_status(
            theme, "Resumed session %s · %d message(s)" % (
                config.session_id, len(messages or []))))
    pending_images = []

    def _carry_over_steers(pending):
        """Undelivered steers after a turn: never silently dropped.

        Full-screen prefills the composer (ahead of any draft typed
        during the turn) so the user can send or edit; the line
        REPL has no mid-turn input and no prefill, so it prints
        them verbatim.
        """
        pending = [str(text) for text in (pending or []) if str(text)]
        if not pending:
            return
        print(render_status(
            theme, "%d queued message(s) carried over" % len(pending)))
        if session is not None:
            draft = session.app.editor.text
            session.app.editor.set_text(
                "\n".join(pending + ([draft] if draft.strip()
                                      else [])))
            session.draw()
        else:
            for text in pending:
                print(text)

    def _offer_next_prompt(user_line, result):
        """Ghost-suggest the likely next prompt after a turn.

        Full-screen only; the line REPL has no ghost surface and
        is unchanged. The local heuristic shows immediately; for
        a live provider a daemon thread then asks the session
        route to predict and swaps the ghost in only if that
        suggestion generation is still current and the composer
        is still empty and idle (apply_next_prompt checks under
        the app lock), so the REPL never blocks on the model and
        a late prediction cannot resurrect over typing, a steer
        prefill, a dismissal, or a newer turn. The mock provider
        is never asked: its complete() consumes a script entry.
        A model failure keeps the local heuristic, silently --
        the ghost is a hint, not a status surface.
        """
        if session is None or result.get("status") != "finished":
            return
        if not getattr(config, "next_prompt_suggestions", True):
            return
        if session.app.editor.text:
            # Steer prefill or a draft typed during the turn wins.
            return
        from styx_harness.suggest import (
            LIVE_PROVIDERS, local_suggestion, suggest_next_prompt)

        user_text = str(user_line)[:1500]
        assistant_text = str(result.get("summary") or "")[-1500:]
        generation = session.set_next_prompt(
            local_suggestion(user_text, assistant_text))
        provider_name = str(
            getattr(config, "provider", "") or "").strip().lower()
        if provider_name not in LIVE_PROVIDERS:
            return
        provider = getattr(runtime, "provider", None)
        if provider is None:
            return

        def predict():
            suggestion, _source = suggest_next_prompt(
                provider, user_text, assistant_text)
            session.apply_next_prompt(suggestion, generation)

        import threading

        threading.Thread(
            target=predict, name="styx-next-prompt",
            daemon=True).start()

    def _close_repl():
        _presence_release(presence_handle)
        if session is not None:
            from styx_harness.tui import save_history_entries

            save_history_entries(history_path,
                                 session.app.editor.history)
            session.close()
        else:
            save_history(history_path)
        runtime.close()


    def _goal_loop():
        """Stage 64 /goal loop bound to the live session record."""
        from styx_harness.goal_loop import GoalLoop

        return GoalLoop(
            runtime.session,
            save=lambda: runtime.sessions.save(runtime.session),
            emit=lambda kind, payload: runtime._append_event(
                kind.replace(".", "_"), payload),
            notify=lambda text: print(render_status(theme, text)))

    def _goal_judge(state, latest):
        from styx_harness.goal_loop import GoalJudgeError, judge_goal

        provider, model_name, error = runtime.goal_judge_provider()
        if error:
            raise GoalJudgeError(error)
        return judge_goal(provider, model_name, state, latest)

    def _run_turn(task_line):
        """One normal turn with spinner/streamer/status printing.

        Shared by user turns and /goal kickoff/continuation turns.
        KeyboardInterrupt cleans up and re-raises so the goal
        loop (or the caller) can pause a standing goal.
        """
        nonlocal messages, pending_images
        if session is not None:
            # Continuation turns re-arm the busy reader so
            # steer/interrupt stay live across the goal loop.
            session.set_busy(True)
        if spinner is not None:
            spinner.start()
        try:
            result = runtime.run(
                ask_callback=session.ask if session is not None
                else _ask_user_cli,
                task=task_line, messages=messages,
                images=pending_images)
            pending_images = []
        except KeyboardInterrupt:
            if spinner is not None:
                spinner.stop()
            streamer.finish()
            if session is not None:
                # Stop the busy reader before collecting steers,
                # so no late Enter queues into a dead turn.
                session.set_busy(False)
            print(render_status(theme, "interrupted"))
            if pending_images:
                print(render_status(
                    theme, "dropped %d image attachment(s); "
                    "re-attach with /image" % len(pending_images)))
                pending_images = []
            _carry_over_steers(runtime.take_pending_steers())
            raise
        if session is not None:
            # Join the busy reader before printing/prefilling.
            session.set_busy(False)
        if spinner is not None:
            spinner.stop()
        streamer.finish()
        messages = result.get("messages")
        if not streamer.any:
            from styx_harness.tui import render_assistant

            print(render_assistant(theme, result["summary"]))
        streamer.any = False
        if result.get("plan_path"):
            print(render_status(
                theme, "Plan written to %s" % result["plan_path"]))
        print(render_status(
            theme, format_status_line(config, runtime, messages)
            + " \u00b7 session " + str(result["session_id"])[:12]
            + ("" if result.get("status") == "finished"
               else " \u00b7 " + str(result.get("status")))))
        _carry_over_steers(result.get("pending_steers"))
        return result

    while True:
        if session is not None:
            session.set_status(format_status_line(config, runtime,
                                                  messages))
            session.set_mode(config.permission_mode)
            session.set_busy(False)
        try:
            if session is not None:
                line = session.read_line().strip()
            else:
                print(render_composer_top(theme))
                line = read_multiline(render_prompt(theme)).strip()
                print(render_composer_bottom(
                    theme, right=format_status_line(
                        config, runtime, messages)))
        except (EOFError, KeyboardInterrupt):
            if session is None:
                print()
            _close_repl()
            return 0
        if not line:
            continue
        if session is not None:
            session.set_busy(True)
        task_line = line
        if line.startswith("/"):
            parts = line.split(maxsplit=1)
            # Builtins are case-insensitive; MCP prompt names are
            # case-sensitive, so keep the raw token for those.
            raw_command = parts[0]
            command = raw_command.lower()
            rest = parts[1] if len(parts) > 1 else ""
            handled = True
            if command in ("/exit", "/quit"):
                _close_repl()
                return 0
            if command == "/help":
                print(SLASH_HELP)
            elif command == "/image":
                from styx_harness.vision import (
                    MAX_IMAGES_PER_TURN, load_image_part)

                target = rest.strip().strip('"').strip("'")
                if target == "clear":
                    pending_images = []
                    print("Image attachments cleared.")
                elif not target:
                    if pending_images:
                        print("Attached to next message: %s"
                              % ", ".join(part["name"]
                                          for part in pending_images))
                    else:
                        print("usage: /image <path> (repeatable), "
                              "/image clear")
                elif len(pending_images) >= MAX_IMAGES_PER_TURN:
                    print("at most %d images per message"
                          % MAX_IMAGES_PER_TURN)
                else:
                    try:
                        part = load_image_part(
                            os.path.expanduser(target))
                    except ValueError as exc:
                        print("image: %s" % exc)
                    else:
                        pending_images.append(part)
                        print("Attached %s (%s); it goes with your "
                              "next message." % (part["name"],
                                                 part["media_type"]))
            elif command == "/plan":
                if config.permission_mode == "plan":
                    config.permission_mode = "ask"
                else:
                    config.permission_mode = "plan"
                print("Permission mode: %s" % config.permission_mode)
            elif command == "/style":
                from styx_harness.surface import (
                    list_output_styles, resolve_output_style)
                name = rest.strip()
                if not name:
                    print("Output style: %s (known: %s)" % (
                        getattr(config, "output_style", "default"),
                        ", ".join(list_output_styles(
                            config.workspace,
                            getattr(config, "styx_home", "") or ""))))
                else:
                    try:
                        resolve_output_style(
                            name, workspace=config.workspace,
                            styx_home=getattr(config, "styx_home", "") or "")
                        config.output_style = name
                        print("Output style: %s (applies to the "
                              "next run)" % name)
                    except ValueError as exc:
                        print(str(exc))
            elif command == "/permissions":
                print("Permission mode: %s" % config.permission_mode)
                loaded = getattr(config, "loaded_settings", None)
                if loaded is not None:
                    for decision in ("deny", "ask", "allow"):
                        for rule, scope in loaded.permissions.get(decision, []):
                            print("  %s %s (from %s)" % (decision, rule, scope))
            elif command == "/config":
                loaded = getattr(config, "loaded_settings", None)
                print(loaded.explain() if loaded is not None
                      else "no settings loaded")
            elif command == "/checkpoints":
                if runtime.checkpoints is None:
                    print("checkpoints disabled")
                else:
                    from styx_harness.rewind import render_picker

                    print(render_picker(
                        runtime.checkpoints.list(),
                        runtime.session.get(
                            "checkpoint_messages") or {}))
            elif command == "/rewind":
                if runtime.checkpoints is None:
                    print("checkpoints disabled")
                else:
                    from styx_harness.rewind import (
                        RewindError, parse_rewind_args,
                        prune_stale_points, render_picker,
                        resolve_target, rewind_conversation)

                    items = runtime.checkpoints.list()
                    mapping = runtime.session.get(
                        "checkpoint_messages") or {}
                    try:
                        selector, mode = parse_rewind_args(rest)
                        if not selector:
                            print(render_picker(items, mapping))
                        else:
                            target = resolve_target(items, selector)
                            # Plan conversation first: if it cannot
                            # rewind, files stay untouched too. (A
                            # failure inside file restore itself can
                            # still leave files partially restored;
                            # that is reported, not hidden.)
                            new_messages = None
                            dropped = 0
                            if mode in ("both", "conversation",
                                        "summary"):
                                new_messages, dropped = \
                                    rewind_conversation(
                                        messages, mapping,
                                        target.id,
                                        "summary" if mode == "summary"
                                        else "conversation")
                            if mode in ("both", "code", "summary"):
                                result = runtime.checkpoints.restore(
                                    target.id)
                                print("Restored files to %s"
                                      % result["restored"][:12])
                                if result.get("deleted"):
                                    print("  removed %d file(s) "
                                          "added since"
                                          % len(result["deleted"]))
                            if new_messages is not None:
                                messages = new_messages
                                runtime.session[
                                    "checkpoint_messages"] = \
                                    prune_stale_points(
                                        mapping, len(messages))
                                runtime._append_event("rewind", {
                                    "checkpoint_id": target.id,
                                    "mode": mode,
                                    "dropped_messages": dropped})
                                runtime._sync_session(messages)
                                print("Conversation rewound to %s "
                                      "(%d message(s) %s; full "
                                      "transcript stays in the "
                                      "session event log)"
                                      % (target.id[:12], dropped,
                                         "summarized"
                                         if mode == "summary"
                                         else "dropped"))
                    except Exception as exc:
                        print("rewind failed: %s" % exc)
            elif command == "/agents":
                for profile in runtime.profiles.delegatable():
                    print("%s  [%s] %s" % (profile.name,
                                           profile.source,
                                           profile.description[:100]))
            elif command == "/background":
                from styx_harness.background import list_states

                states = list_states(config.data_dir)
                if not states:
                    print("no background sessions")
                for state in states:
                    print("%s  %s  %s" % (state["id"], state["status"],
                                          state.get("task", "")[:80]))
            elif command == "/profile":
                print("Profile: %s" % config.profile)
                print("Home: %s" % config.styx_home)
                print("Data: %s" % config.data_dir)
                print("Switch with --profile, STYX_PROFILE, or "
                      "`styx profile use <name>` before starting "
                      "the REPL.")
            elif command == "/cron":
                from styx_harness.cronjobs import CronStore

                store = CronStore(os.path.join(config.styx_home,
                                               "cron"))
                jobs = store.load_jobs()
                if not jobs:
                    print("no cron jobs for profile %s"
                          % config.profile)
                for job in jobs:
                    print("%s  %s  %s" % (
                        job["id"], job["schedule"],
                        "enabled" if job["enabled"]
                        else "disabled"))
            elif command == "/recipes":
                from styx_harness.recipes import RecipeLibrary

                library = RecipeLibrary(os.path.join(
                    config.styx_home, "recipes"))
                recipes, warnings = library.list_recipes()
                for warning in warnings:
                    print("Recipe warning: %s" % warning)
                if not recipes:
                    print("no recipes for profile %s"
                          % config.profile)
                for recipe in recipes:
                    print("%s  %s" % (
                        recipe["name"],
                        recipe["description"][:100]))
            elif command == "/gateway":
                from styx_harness.gateway import (
                    DiscordAdapter, EmailAdapter, GatewayStore,
                    SignalAdapter, SlackAdapter, TelegramAdapter,
                    WhatsAppAdapter)

                adapter = TelegramAdapter()
                store = GatewayStore(os.path.join(
                    config.styx_home, "gateway"))
                print("Telegram: %s (token from "
                      "STYX_TELEGRAM_TOKEN only)"
                      % ("configured" if adapter.configured
                         else "not configured"))
                discord = DiscordAdapter()
                print("Discord: %s (token from "
                      "STYX_DISCORD_TOKEN, channels from "
                      "STYX_DISCORD_CHANNELS)"
                      % ("configured" if discord.configured
                         else "not configured"))
                slack = SlackAdapter()
                print("Slack: %s (token from "
                      "STYX_SLACK_TOKEN, channels from "
                      "STYX_SLACK_CHANNELS)"
                      % ("configured" if slack.configured
                         else "not configured"))
                email_adapter = EmailAdapter()
                print("Email: %s (credentials from "
                      "STYX_EMAIL_* environment only)"
                      % ("configured"
                         if email_adapter.configured
                         else "not configured"))
                signal_adapter = SignalAdapter()
                print("Signal: %s (number from "
                      "STYX_SIGNAL_NUMBER, local "
                      "signal-cli-rest-api)"
                      % ("configured"
                         if signal_adapter.configured
                         else "not configured"))
                print("Allowlisted principals: %d"
                      % len(store.principals()))
                whatsapp = WhatsAppAdapter()
                print("WhatsApp: %s (official Cloud API; "
                      "STYX_WHATSAPP_* environment only)"
                      % ("configured" if whatsapp.configured
                         else "not configured"))
            elif command == "/plugins":
                registry = runtime.plugins
                if registry is None or not registry.plugins:
                    print("no code plugins loaded")
                else:
                    for plugin in registry.plugins.values():
                        print("%s %s [%s]" % (
                            plugin.name,
                            plugin.manifest["version"],
                            plugin.source))
                if registry is not None:
                    for refused in registry.refused:
                        print("refused %s: %s" % (
                            refused["name"], refused["reason"]))
            elif command == "/mcp":
                engine = runtime.context_engine
                if engine is None or not engine.mcp.servers:
                    print("no MCP servers configured")
                else:
                    for row in engine.mcp.describe():
                        print("%s [%s/%s] tools: %s" % (
                            row["name"], row["scope"],
                            row["transport"],
                            ", ".join(row["tools"]) or "none"))
                        if row.get("prompts"):
                            print("  prompts (skills): %s" % ", ".join(
                                "/mcp__%s__%s" % (row["name"], prompt)
                                for prompt in row["prompts"]))
            elif command == "/status":
                print(format_status_line(config, runtime, messages))
            elif command == "/commands":
                print("Slash commands:")
                print(render_slash_palette(rest.strip(),
                                           slash_commands))
            elif command == "/model":
                if not rest.strip():
                    print("Provider: %s  Model: %s"
                          % (config.provider,
                             config.effective_model() or "not set"))
                    print("Switch mid-session with /model <name>. "
                          "The conversation and approvals carry over; "
                          "only the provider model changes.")
                else:
                    new_model = rest.strip()
                    old_model = config.model
                    config.model = new_model
                    try:
                        if config.provider.strip().lower() == "mock":
                            # Keep the scripted sequence; the label
                            # is the switch for the mock provider.
                            pass
                        else:
                            runtime.provider = build_provider(config, None)
                    except Exception as exc:
                        config.model = old_model
                        print("model switch failed, kept %s: %s"
                              % (old_model or "not set", exc))
                    else:
                        print("Model switched to %s (provider %s). "
                              "Conversation kept."
                              % (config.effective_model(), config.provider))
                        print(format_status_line(config, runtime, messages))
            elif command == "/effort":
                level = rest.strip().lower()
                if not level:
                    current = normalize_effort(
                        getattr(config, "effort", "")) or ""
                    print("Effort: %s (levels: %s; /effort auto "
                          "omits it from the provider payload)"
                          % (current or "auto",
                             ", ".join(EFFORT_LEVELS)))
                elif normalize_effort(level) is None:
                    print("effort: unknown level %r (use %s, or "
                          "auto)" % (level, ", ".join(EFFORT_LEVELS)))
                else:
                    config.effort = normalize_effort(level) or ""
                    # Retune the live provider in place; the
                    # conversation and approvals carry over.
                    try:
                        runtime.provider.effort = config.effort
                    except Exception:
                        pass
                    print("Effort: %s" % (config.effort or "auto"))
                    print(format_status_line(config, runtime,
                                             messages))
                    if session is not None:
                        session.app.effort = config.effort
            elif command == "/team":
                from styx_harness.teams import TeamStore

                store = TeamStore(config.data_dir)
                session_id = str(runtime.session.get("id") or "")
                try:
                    if rest.strip():
                        summaries = [store.show(rest.strip(),
                                                session_id)]
                    else:
                        summaries = store.list_teams(session_id)
                except ValueError as exc:
                    print("team: %s" % exc)
                    summaries = []
                if not summaries:
                    print("no teams yet; the agent joins one with "
                          "the team tool, or: styx team join <team>")
                for summary in summaries:
                    print("team %s%s unread=%d" % (
                        summary["team"],
                        (" (you: %s)" % summary["you"])
                        if summary["you"] else "",
                        summary["unread"]))
                    for member in summary["members"]:
                        print("  @%s%s" % (
                            member["name"],
                            (" - " + member["role"])
                            if member["role"] else ""))
                    for task in summary["tasks"]:
                        print("  %s [%s%s] %s" % (
                            task["id"], task["status"],
                            (" by " + task["claimed_by"])
                            if task["claimed_by"] else "",
                            task["title"]))
            elif command == "/workflows":
                # Shared line/full-screen handling, like /team.
                from styx_harness.workflows import (
                    WorkflowStore, public_record)

                store = WorkflowStore(config.data_dir)
                if rest.strip():
                    record = store.get(rest.strip())
                    if record is None:
                        print("workflows: unknown run %s"
                              % rest.strip())
                    else:
                        print(json.dumps(
                            public_record(record), indent=2,
                            sort_keys=True))
                else:
                    runs = store.list()
                    if not runs:
                        print("no workflow runs yet; the agent "
                              "runs one with the workflow tool, "
                              "or: styx workflow run <file.py>")
                    for run in runs:
                        print("%s [%s] %s agents=%d ok=%d "
                              "cached=%d" % (
                                  run["id"], run["status"],
                                  run["name"], run["agents"],
                                  run["agents_ok"],
                                  run["agents_cached"]))
            elif command == "/advisor":
                # Shared line/full-screen handling: both surfaces
                # run this same loop, so /advisor exists on both.
                # The consult shares the tool's gates and cap; the
                # advice prints here and is not injected into the
                # conversation unless the user sends it as a task.
                result, _outcome = runtime.consult_advisor(
                    rest.strip(), messages=messages)
                if result.get("ok"):
                    print(result["data"]["advice"])
                else:
                    print("advisor: %s" % result.get("error", "failed"))
            elif command == "/context":
                print(runtime.context_report(messages))
            elif command == "/skills":
                engine = runtime.context_engine
                store = runtime.learning_store()
                if rest == "inbox":
                    from styx_harness.learning import render_inbox

                    print(render_inbox([
                        entry for entry in store.pending()
                        if entry.get("kind") in ("skill",
                                                 "consolidation")]))
                elif rest:
                    if engine is None:
                        print("context engine disabled")
                    elif rest.startswith("mcp__"):
                        name_parts = rest.split(maxsplit=1)
                        try:
                            print(fetch_mcp_prompt(
                                engine, runtime.rules, name_parts[0],
                                name_parts[1]
                                if len(name_parts) > 1 else ""))
                        except Exception as exc:
                            print(exc)
                    else:
                        try:
                            print(engine.skills.invoke(rest))
                        except ValueError as exc:
                            print(exc)
                elif engine is None or (not engine.skills.skills
                                        and not engine.mcp.prompt_index()):
                    print("no skills discovered")
                else:
                    telemetry = store.telemetry()["skills"]
                    for name in engine.skills.names():
                        skill = engine.skills.skills[name]
                        loaded = " (loaded)" if name in \
                            engine.skills.loaded_names else ""
                        record = telemetry.get(name, {})
                        print("%s  [%s] %s%s (state %s, invoked %d)"
                              % (name, skill.source,
                                 skill.description[:100], loaded,
                                 record.get("state", "active"),
                                 int(record.get("invoked", 0))))
                    for server, prompt, description, arguments in \
                            engine.mcp.prompt_index():
                        print("mcp__%s__%s  [mcp:%s] %s (invoke: "
                              "/mcp__%s__%s)"
                              % (server, prompt, server,
                                 description[:100], server, prompt))
                    for name in store.archived_skill_names():
                        print("%s  [archived] /skills restore via CLI: "
                              "styx skills restore %s" % (name, name))
            elif command == "/inbox":
                from styx_harness.learning import (
                    render_inbox, render_proposal)

                store = runtime.learning_store()
                parts_inbox = rest.split(maxsplit=1)
                sub = parts_inbox[0] if parts_inbox else "list"
                target = parts_inbox[1] if len(parts_inbox) > 1 else ""
                try:
                    if sub == "list" or not rest:
                        print(render_inbox(store.pending()))
                    elif sub == "show" and target:
                        print(render_proposal(
                            store.show_proposal(target)))
                    elif sub == "approve" and target:
                        entry = store.approve(target)
                        print("Approved %s (%s %s)%s"
                              % (entry["id"], entry.get("kind", ""),
                                 entry.get("action", ""),
                                 (" -> " + entry["applied_path"])
                                 if entry.get("applied_path") else ""))
                    elif sub == "reject" and target:
                        entry = store.reject(target)
                        print("Rejected %s; nothing was written."
                              % entry["id"])
                    else:
                        print("usage: /inbox [show|approve|reject <id>]")
                except ValueError as exc:
                    print("inbox: %s" % exc)
            elif command == "/journey":
                from styx_harness.learning import render_journey

                print(render_journey(
                    runtime.learning_store().journey()))
            elif command == "/search":
                if not rest:
                    print("usage: /search <query>")
                else:
                    from styx_harness.session_search import (
                        SessionSearch, render_search_result)

                    search = SessionSearch(runtime.event_log_path)
                    try:
                        print(render_search_result(
                            search.discovery(rest)))
                    except ValueError as exc:
                        print("search: %s" % exc)
                    finally:
                        search.close()
            elif command == "/learn":
                if not rest:
                    print("usage: /learn <file|url|session-id>")
                else:
                    from styx_harness.learning import learn_from_source

                    def repl_fetch(url):
                        # Same web_fetch gate as the tool: exact
                        # approval showing the URL.
                        approve = runtime.approval_callback or \
                            cli_approval_callback
                        verdict = approve(
                            "web_fetch %s" % url,
                            runtime.workspace.root, "medium",
                            ["learn from URL: %s" % url])
                        if verdict is not True:
                            raise ValueError(
                                "web_fetch not approved; nothing "
                                "was fetched")
                        tool = runtime.registry.get("web_fetch")
                        result = tool.execute({"url": url})
                        if not result.ok:
                            raise ValueError(
                                "web_fetch failed: %s" % result.error)
                        title = str(result.data.get("title") or "")
                        content = str(result.data.get("content") or "")
                        return ("# %s\n\n%s" % (title, content)
                                if title else content)

                    try:
                        entry = learn_from_source(
                            runtime.learning_store(), rest,
                            event_store=runtime.event_store,
                            fetch_fn=repl_fetch, author="repl")
                        print("Staged skill proposal %s (create %s); "
                              "/inbox show %s to review"
                              % (entry["id"], entry["skill_name"],
                                 entry["id"]))
                    except (ValueError, OSError) as exc:
                        print("learn: %s" % exc)
            elif command == "/reflect":
                from styx_harness.learning import run_reflection

                session_id = rest or runtime.session.get("id", "")
                try:
                    record = run_reflection(
                        runtime.learning_store(), runtime.event_store,
                        session_id, runtime.provider, mode="manual")
                    print("Reflection: %d proposal(s) staged, %d "
                          "rejected, cost %s. /inbox to review."
                          % (len(record["proposals"]),
                             len(record["rejected"]),
                             ("USD %.6f" % record["cost_usd"])
                             if record["cost_known"] else "unknown"))
                except ValueError as exc:
                    print("reflect: %s" % exc)
            elif command == "/memory":
                engine = runtime.context_engine
                if engine is None:
                    print("context engine disabled")
                else:
                    print(engine.memory.render_snapshot()
                          or "bounded memory empty")
                    pending = engine.memory.pending()
                    if pending:
                        print("Pending proposals (approve with "
                              "`styx memory approve <id>`):")
                        for entry in pending:
                            print("  %s  [%s] %s"
                                  % (entry["id"], entry["kind"],
                                     entry["text"]))
                    else:
                        print("memory inbox empty")
            elif command == "/compact":
                if not messages:
                    print("nothing to compact yet")
                else:
                    messages = runtime._maybe_compact(messages, force=True)
                    if runtime.compactions:
                        last = runtime.compactions[-1]
                        source = last.get("summary_source", "none")
                        if source == "model":
                            source_text = "model-written summary (%s)" % (
                                last.get("summary_model")
                                or "session model")
                        elif source == "extractive":
                            source_text = "extractive summary"
                            reason = last.get(
                                "summary_fallback_reason", "")
                            if reason:
                                source_text += (
                                    " (model fallback: %s)" % reason)
                        else:
                            source_text = "no summary needed"
                        print("Compacted (%s): about %d -> %d tokens, "
                              "%d tool results pruned, %d messages "
                              "summarized, %s"
                              % (last["stage"], last["tokens_before"],
                                 last["tokens_after"],
                                 last["pruned_tool_results"],
                                 last["compacted_messages"],
                                 source_text))
                    else:
                        print("conversation already small; nothing "
                              "compacted")
            elif command == "/goal":
                # Stage 64 standing goal. Set/resume fall through
                # with the kickoff/continuation as the turn text,
                # so the first turn starts immediately; control
                # commands print and start no turn.
                from styx_harness.goal_loop import (
                    parse_goal_command, resolve_budget)

                try:
                    action, argument = parse_goal_command(rest)
                    message, kickoff = _goal_loop().apply(
                        action, argument,
                        budget=resolve_budget(getattr(
                            config, "goal_max_turns", 250)))
                except ValueError as exc:
                    print("goal: %s" % exc)
                else:
                    print(message)
                    if kickoff is not None:
                        task_line = kickoff
                        handled = False
            elif raw_command.startswith("/mcp__"):
                engine = runtime.context_engine
                if engine is None:
                    print("context engine disabled")
                else:
                    try:
                        task_line = fetch_mcp_prompt(
                            engine, runtime.rules,
                            raw_command[1:], rest)
                    except Exception as exc:
                        print("mcp prompt: %s" % exc)
                    else:
                        # Show exactly what will be sent, then fall
                        # through: the fetched prompt is the user
                        # turn, like a Claude Code slash prompt.
                        print(task_line)
                        print(render_status(
                            theme,
                            "Loaded %s (untrusted external "
                            "content); sending as your message."
                            % raw_command[1:]))
                        handled = False
            else:
                matches = render_slash_palette(command, slash_commands)
                if "no slash command matches" not in matches:
                    print("Slash commands matching %s:" % command)
                    print(matches)
                else:
                    print("unknown command %s; /help lists commands" % command)
            if handled:
                continue
        try:
            result = _run_turn(task_line)
            # Stage 64: judge a live standing goal after the
            # turn and auto-continue while unmet. A needs_user
            # goal parks until this reply turn, then judging
            # resumes here; paused/blocked goals never continue.
            # run_after_turn itself gates on a finished turn
            # (a stopped/failed turn pauses the goal unjudged)
            # and parks on undelivered steers, which _run_turn
            # has already carried to the composer.
            result = _goal_loop().run_after_turn(
                result, _run_turn, _goal_judge,
                pending_steers=runtime.pending_steers)
        except KeyboardInterrupt:
            # Interrupt during a goal turn pauses the loop
            # (run_after_turn already paused continuation turns;
            # this covers the kickoff/user turn itself).
            loop = _goal_loop()
            if loop.state and loop.state["state"] in (
                    "active", "needs_user"):
                loop.pause_for_interrupt()
            continue
        _offer_next_prompt(line, result)



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="styx", description="Styx: safe terminal agent harness")
    parser.add_argument("--version", action="version", version="styx %s" % __version__)
    _add_global_args(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a task")
    _add_global_args(run_p, suppress=True)
    run_p.add_argument("--task", required=True)
    run_p.add_argument("--image", action="append", default=[],
                       metavar="PATH",
                       help="attach an image (PNG/JPEG/GIF/WebP, "
                            "repeatable) to the task for vision models")
    run_p.add_argument("--mock-script", default="")
    _add_continue_resume_args(run_p)
    run_p.add_argument("--output-format", choices=["text", "json"],
                       default="text",
                       help="json prints one envelope object for scripting")
    run_p.add_argument("--output-schema", default="",
                       help="JSON Schema file the final answer must match")
    run_p.add_argument("--schema-repair-retries", type=int, default=2)
    run_p.set_defaults(func=cmd_run)

    demo_p = sub.add_parser("demo", help="Run the safe mock demo")
    _add_global_args(demo_p, suppress=True)
    demo_p.set_defaults(func=cmd_demo)

    upd_p = sub.add_parser(
        "update", help="Check npm for a newer styx-harness "
                       "(read-only; prints the install command)")
    _add_global_args(upd_p, suppress=True)
    upd_p.add_argument("--json", action="store_true")
    upd_p.set_defaults(func=cmd_update)

    setup_p = sub.add_parser(
        "setup", help="First-run setup report: python, workspace, "
                      "provider key, suggested config")
    _add_global_args(setup_p, suppress=True)
    setup_p.add_argument("--json", action="store_true")
    setup_p.add_argument("--write", action="store_true",
                         help="write suggested .styx/config.json")
    setup_p.add_argument("--force", action="store_true")
    setup_p.set_defaults(func=cmd_setup)

    connect_p = sub.add_parser(
        "connect", help="Connect Styx products: router one-shot "
                        "(discovery, health, models, shared config)")
    _add_global_args(connect_p, suppress=True)
    connect_p.add_argument("action", choices=["router", "status", "models"])
    connect_p.add_argument("url", nargs="?", default="",
                           help="Router URL (default: discover local)")
    connect_p.add_argument("--no-write", action="store_true",
                           help="probe only, do not write shared config")
    connect_p.add_argument("--json", action="store_true")
    connect_p.set_defaults(func=cmd_connect)

    style_p = sub.add_parser(
        "style", help="Output styles: list, show <name>")
    _add_global_args(style_p, suppress=True)
    style_p.add_argument("action", choices=["list", "show"])
    style_p.add_argument("name", nargs="?", default="default")
    style_p.set_defaults(func=cmd_style)

    sess_p = sub.add_parser("sessions", help="List, show, replay, resume, or fork sessions")
    _add_global_args(sess_p, suppress=True)
    sess_p.add_argument("action", choices=["list", "show", "replay", "resume", "fork"])
    sess_p.add_argument("session_id", nargs="?", default="")
    sess_p.add_argument("--task", default="")
    sess_p.add_argument("--mock-script", default="")
    sess_p.set_defaults(func=cmd_sessions)

    mem_p = sub.add_parser("memory", help="Inspect or change persistent memory")
    _add_global_args(mem_p, suppress=True)
    mem_p.add_argument("action", choices=["list", "add", "delete",
                                          "inbox", "propose", "approve",
                                          "reject", "show", "rollback",
                                          "consolidate"])
    mem_p.add_argument("--kind", default="preference")
    mem_p.add_argument("--text", default="")
    mem_p.add_argument("entry_id", nargs="?", default="")
    mem_p.set_defaults(func=cmd_memory)

    repomap_p = sub.add_parser("repomap", help="Ranked repository map within a token budget")
    _add_global_args(repomap_p, suppress=True)
    repomap_p.add_argument("--budget", type=int, default=1024)
    repomap_p.set_defaults(func=cmd_repomap)

    skills_p = sub.add_parser(
        "skills", help="List, show, propose, approve, roll back skills")
    _add_global_args(skills_p, suppress=True)
    skills_p.add_argument(
        "action",
        choices=["list", "show", "propose", "inbox", "approve",
                 "reject", "rollback", "pin", "unpin", "restore",
                 "revoke", "unrevoke", "revoked"])
    skills_p.add_argument("--reason", default="",
                          help="revocation reason for skills revoke")
    skills_p.add_argument("name", nargs="?", default="",
                          help="skill name or proposal id")
    skills_p.add_argument("--action", dest="skill_action", default="",
                          choices=["", "create", "patch", "edit",
                                   "archive", "support_file"],
                          help="proposal action for skills propose")
    skills_p.add_argument("--description", default="")
    skills_p.add_argument("--body", default="")
    skills_p.add_argument("--body-file", default="")
    skills_p.add_argument("--old-text", default="")
    skills_p.add_argument("--new-text", default="")
    skills_p.add_argument("--support-path", default="")
    skills_p.add_argument("--support-content", default="")
    skills_p.add_argument("--support-file", default="")
    skills_p.add_argument("--rationale", default="")
    skills_p.add_argument("--confidence", type=float, default=None)
    skills_p.set_defaults(func=cmd_skills)

    inbox_p = sub.add_parser(
        "inbox", help="Unified learning inbox: memory and skill proposals")
    _add_global_args(inbox_p, suppress=True)
    inbox_p.add_argument("action",
                         choices=["list", "show", "approve", "reject"])
    inbox_p.add_argument("proposal_id", nargs="?", default="")
    inbox_p.set_defaults(func=cmd_inbox)

    search_p = sub.add_parser(
        "search", help="FTS5 keyword search over past sessions")
    _add_global_args(search_p, suppress=True)
    search_p.add_argument("query", nargs="?", default="")
    search_p.add_argument("--mode", default="discovery",
                          choices=["discovery", "scroll", "read",
                                   "browse"])
    search_p.add_argument("--session", default="")
    search_p.add_argument("--around", type=int, default=0,
                          help="event seq to scroll around")
    search_p.add_argument("--event", default="",
                          help="event id to scroll around")
    search_p.add_argument("--limit", type=int, default=20)
    search_p.add_argument("--json", action="store_true")
    search_p.set_defaults(func=cmd_search)

    journey_p = sub.add_parser(
        "journey", help="Audit timeline of learnings")
    _add_global_args(journey_p, suppress=True)
    journey_p.add_argument("--limit", type=int, default=200)
    journey_p.set_defaults(func=cmd_journey)

    learn_p = sub.add_parser(
        "learn", help="Distil a file, URL, or session into a skill proposal")
    _add_global_args(learn_p, suppress=True)
    learn_p.add_argument("source")
    learn_p.add_argument("--name", default="")
    learn_p.add_argument("--yes", action="store_true",
                         help="approve the web_fetch for a URL source")
    learn_p.set_defaults(func=cmd_learn)

    reflect_p = sub.add_parser(
        "reflect", help="Run reflection on a finished session into the inbox")
    _add_global_args(reflect_p, suppress=True)
    reflect_p.add_argument("--session", required=True)
    reflect_p.add_argument("--mock-script", default="")
    reflect_p.set_defaults(func=cmd_reflect)

    curator_p = sub.add_parser(
        "curator", help="Skill aging, telemetry, consolidation proposals")
    _add_global_args(curator_p, suppress=True)
    curator_p.add_argument("action", choices=["run", "status"])
    curator_p.add_argument("--dry-run", action="store_true")
    curator_p.add_argument("--consolidate", action="store_true",
                           help="also propose merges for similar "
                                "skills (inbox only, never auto-applied)")
    curator_p.set_defaults(func=cmd_curator)

    traj_p = sub.add_parser(
        "trajectory", help="Export session trajectories as JSONL")
    _add_global_args(traj_p, suppress=True)
    traj_p.add_argument("action", choices=["export"])
    traj_p.add_argument("session", help="session id or all")
    traj_p.add_argument("--out", required=True)
    traj_p.set_defaults(func=cmd_trajectory)

    context_p = sub.add_parser("context", help="Context budget by category")
    _add_global_args(context_p, suppress=True)
    context_p.set_defaults(func=cmd_context)

    repl_p = sub.add_parser("repl", help="Interactive session with slash commands")
    _add_global_args(repl_p, suppress=True)
    repl_p.add_argument("--mock-script", default="")
    _add_continue_resume_args(repl_p)
    repl_p.add_argument("--fullscreen", action="store_true",
                        help="full-screen TUI (alternate screen); "
                             "falls back to the line REPL without "
                             "curses or a TTY, e.g. on Windows")
    repl_p.add_argument("--mouse", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="mouse wheel/click in full-screen mode "
                             "(--no-mouse keeps terminal selection)")
    repl_p.set_defaults(func=cmd_repl)

    tui_p = sub.add_parser(
        "tui", help="Full-screen terminal UI (same session as repl)")
    _add_global_args(tui_p, suppress=True)
    tui_p.add_argument("--mock-script", default="")
    _add_continue_resume_args(tui_p)
    tui_p.add_argument("--mouse", action=argparse.BooleanOptionalAction,
                       default=True,
                       help="mouse wheel/click (--no-mouse keeps "
                            "terminal selection)")
    tui_p.set_defaults(func=cmd_repl, fullscreen=True)

    config_p = sub.add_parser("config", help="Explain settings scopes")
    _add_global_args(config_p, suppress=True)
    config_p.add_argument("action", choices=["explain"])
    config_p.set_defaults(func=cmd_config)

    ckpt_p = sub.add_parser("checkpoints", help="List or restore checkpoints (REPL /rewind also rewinds conversation)")
    _add_global_args(ckpt_p, suppress=True)
    ckpt_p.add_argument("action", choices=["list", "restore"])
    ckpt_p.add_argument("checkpoint_id", nargs="?", default="")
    ckpt_p.set_defaults(func=cmd_checkpoints)

    agents_p = sub.add_parser("agents", help="List or show subagent profiles")
    _add_global_args(agents_p, suppress=True)
    agents_p.add_argument("action",
                          choices=["list", "show", "resume"])
    agents_p.add_argument("name", nargs="?", default="",
                          help="profile name, or child session id "
                               "for resume")
    agents_p.add_argument("--task", default="",
                          help="continuation instruction for resume")
    agents_p.add_argument("--mock-script", default="")
    agents_p.set_defaults(func=cmd_agents)

    bg_p = sub.add_parser("background", help="Background sessions: start, list, status, output, cancel, resume")
    _add_global_args(bg_p, suppress=True)
    bg_p.add_argument("action",
                      choices=["start", "list", "status", "output",
                               "cancel", "resume"])
    bg_p.add_argument("background_id", nargs="?", default="")
    bg_p.add_argument("--task", default="")
    bg_p.add_argument("--mock-script", default="")
    bg_p.add_argument("--output-format", choices=["text", "json"],
                      default="text")
    bg_p.add_argument("--output-schema", default="")
    bg_p.add_argument("--stall-seconds", type=float, default=None)
    bg_p.set_defaults(func=cmd_background)

    worker_p = sub.add_parser("background-worker",
                              help=argparse.SUPPRESS)
    _add_global_args(worker_p, suppress=True)
    worker_p.add_argument("background_id")
    worker_p.set_defaults(func=cmd_background_worker)

    wt_p = sub.add_parser("worktree", help="Isolated child checkouts: list, merge, discard")
    _add_global_args(wt_p, suppress=True)
    wt_p.add_argument("action", choices=["list", "merge", "discard"])
    wt_p.add_argument("worktree_id", nargs="?", default="")
    wt_p.add_argument("--force", action="store_true",
                      help="merge even when the parent changed since baseline")
    wt_p.set_defaults(func=cmd_worktree)

    trust_p = sub.add_parser("trust", help="Trust this workspace for project hooks and allow rules")
    _add_global_args(trust_p, suppress=True)
    trust_p.set_defaults(func=cmd_trust)

    doctor_p = sub.add_parser(
        "doctor",
        help="Diagnose setup: python, workspace, settings, trust, "
             "provider route, event log, sandbox, browser, git, "
             "gateway, voice, memory, MCP (read-only)")
    _add_global_args(doctor_p, suppress=True)
    doctor_p.add_argument("--json", action="store_true",
                          help="print {checks, summary, version} "
                               "as JSON")
    doctor_p.set_defaults(func=cmd_doctor)

    otel_p = sub.add_parser(
        "otel",
        help="OpenTelemetry export of the event store: "
             "status, export, test (OTLP/HTTP JSON, "
             "OTEL_* environment)")
    _add_global_args(otel_p, suppress=True)
    otel_p.add_argument("action", choices=["status", "export", "test"])
    otel_p.add_argument("--json", action="store_true",
                        help="print the result as JSON")
    otel_p.add_argument("--session", dest="otel_session", default="",
                        help="export only this session id")
    otel_p.add_argument("--after-seq", type=int, default=0,
                        help="export events after this event seq")
    otel_p.add_argument("--limit", type=int, default=0,
                        help="cap the exported window (oldest first)")
    otel_p.add_argument("--signal", action="append", default=[],
                        choices=["traces", "metrics", "logs"],
                        help="export only this signal (repeatable)")
    otel_p.add_argument("--dry-run", action="store_true",
                        help="build payloads without sending "
                             "(export only)")
    otel_p.set_defaults(func=cmd_otel)

    acp_p = sub.add_parser(
        "acp",
        help="Agent Client Protocol (ACP) server for editors: "
             "newline-delimited JSON-RPC 2.0 over stdio "
             "(stdout is protocol-only)")
    _add_global_args(acp_p, suppress=True)
    acp_p.add_argument("--mock-script", default="",
                       help="deterministic mock script, as in run "
                            "(needs --provider mock)")
    acp_p.set_defaults(func=cmd_acp)

    lsp_p = sub.add_parser(
        "lsp",
        help="Code intelligence via an installed language server "
             "(read-only): status, diagnostics, symbols, definition, "
             "references, hover")
    _add_global_args(lsp_p, suppress=True)
    lsp_p.add_argument("operation", choices=[
        "status", "diagnostics", "symbols", "definition",
        "references", "hover"])
    lsp_p.add_argument("path", nargs="?", default="")
    lsp_p.add_argument("--line", type=int, default=1)
    lsp_p.add_argument("--column", type=int, default=1)
    lsp_p.set_defaults(func=cmd_lsp)

    from styx_harness.persistence_cli import (
        cmd_cron, cmd_gateway, cmd_mcp, cmd_plugins, cmd_profile,
        cmd_project, cmd_recipe)

    profile_p = sub.add_parser(
        "profile", help="Isolated profiles: list, create, show, use, clone, delete")
    _add_global_args(profile_p, suppress=True)
    profile_p.add_argument(
        "action",
        choices=["list", "create", "show", "use", "clone", "delete"])
    profile_p.add_argument("name", nargs="?", default="")
    profile_p.add_argument("--to", default="",
                           help="destination profile for clone")
    profile_p.add_argument("--description", default="")
    profile_p.add_argument("--yes", action="store_true",
                           help="confirm profile deletion")
    profile_p.add_argument("--json", action="store_true")
    profile_p.set_defaults(func=cmd_profile)

    project_p = sub.add_parser(
        "project",
        help="Shared projects across profiles: add, list, show, "
             "share, unshare, remove (owner-only sharing; "
             "visibility only, trust and approvals still apply)")
    _add_global_args(project_p, suppress=True)
    project_p.add_argument(
        "action",
        choices=["add", "list", "show", "share", "unshare",
                 "remove"])
    project_p.add_argument("name", nargs="?", default="")
    project_p.add_argument(
        "rest", nargs="*", default=[],
        help="path for add; profile names for share/unshare")
    project_p.add_argument("--description", default="",
                           help="project description (add)")
    project_p.add_argument(
        "--share", action="append", default=[],
        help="comma-separated profiles to share with (add)")
    project_p.add_argument(
        "--all", dest="share_all", action="store_true",
        help="share with all profiles (add/share); clear all "
             "sharing (unshare)")
    project_p.add_argument("--yes", action="store_true",
                           help="confirm project removal")
    project_p.set_defaults(func=cmd_project)

    cron_p = sub.add_parser(
        "cron", help="Durable cron jobs: add, parse, list, show, remove, enable, disable, run-now, tick, daemon, history")
    _add_global_args(cron_p, suppress=True)
    cron_p.add_argument(
        "action",
        choices=["add", "parse", "list", "show", "remove", "enable",
                 "disable", "run-now", "tick", "daemon", "history"])
    cron_p.add_argument("job_id", nargs="?", default="")
    cron_p.add_argument("--schedule", default="",
                        help="five-field cron expression or natural "
                             "language, e.g. \"every weekday at 9am\" "
                             "(see styx cron parse)")
    cron_p.add_argument("--prompt", default="")
    cron_p.add_argument("--recipe", default="")
    cron_p.add_argument("--skill", default="")
    cron_p.add_argument("--job-profile", default="",
                        help="profile the job runs under "
                             "(default: selected profile)")
    cron_p.add_argument("--job-workspace", default="")
    cron_p.add_argument("--allow-rule", action="append", default=[],
                        help="narrow pre-authorized permission rule")
    cron_p.add_argument("--deny-rule", action="append", default=[])
    cron_p.add_argument("--tool", action="append", default=[],
                        help="allowed tool (repeatable)")
    cron_p.add_argument("--job-permission-mode", default="ask",
                        choices=["observe", "ask", "plan"])
    cron_p.add_argument("--delivery", default="file",
                        choices=["file", "log", "gateway", "none"])
    cron_p.add_argument("--delivery-target", default="",
                        help="log path, telegram:<chat_id>, discord:<channel_id>, slack:<channel_id>, email:<address> or signal:<recipient>")
    cron_p.add_argument("--overlap", default="skip",
                        choices=["skip", "queue"])
    cron_p.add_argument("--missed", default="skip",
                        choices=["skip", "run_once"])
    cron_p.add_argument("--jitter-seconds", type=int, default=0,
                        help="delay each fire by a deterministic "
                             "0..N seconds (0-3600, default 0)")
    cron_p.add_argument("--disabled", action="store_true")
    cron_p.add_argument("--param", action="append", default=[],
                        help="recipe param key=value")
    cron_p.add_argument("--budget-iterations", type=int, default=0)
    cron_p.add_argument("--budget-tokens", type=int, default=0)
    cron_p.add_argument("--budget-cost", type=float, default=0)
    cron_p.add_argument("--budget-seconds", type=float, default=0)
    cron_p.add_argument("--dry-run", action="store_true")
    cron_p.add_argument("--all-profiles", action="store_true",
                        help="tick every profile")
    cron_p.add_argument("--interval", type=float, default=20.0,
                        help="daemon tick interval seconds")
    cron_p.add_argument("--max-ticks", type=int, default=None,
                        help="daemon stops after N ticks (tests)")
    cron_p.add_argument("--limit", type=int, default=50)
    cron_p.add_argument("--mock-script", default="")
    cron_p.add_argument("--api-base", default="",
                        help="gateway API base (stub servers)")
    cron_p.set_defaults(func=cmd_cron)

    gateway_p = sub.add_parser(
        "gateway", help="Messaging gateway: telegram/discord/slack/email/signal/whatsapp run, status, pair")
    _add_global_args(gateway_p, suppress=True)
    gateway_p.add_argument("channel",
                           choices=["telegram", "discord", "slack", "email",
                                    "signal", "whatsapp"])
    gateway_p.add_argument("action",
                           choices=["run", "status", "pair"])
    gateway_p.add_argument("--pair-permission-mode", default="ask",
                           choices=["observe", "ask", "auto", "plan"])
    gateway_p.add_argument("--tool", action="append", default=[],
                           help="allowed tool for the paired user")
    gateway_p.add_argument("--api-base", default="",
                           help="gateway API base (stub servers)")
    gateway_p.add_argument("--max-rounds", type=int, default=None,
                           help="stop after N poll rounds (tests)")
    gateway_p.add_argument("--poll-timeout", type=int, default=25)
    gateway_p.add_argument("--approval-timeout", type=float,
                           default=300.0)
    gateway_p.add_argument("--mock-script", default="")
    gateway_p.set_defaults(func=cmd_gateway)

    recipe_p = sub.add_parser(
        "recipe", help="Recipes and DAG runner: list, show, validate, run")
    _add_global_args(recipe_p, suppress=True)
    recipe_p.add_argument(
        "action", choices=["list", "show", "validate", "run"])
    recipe_p.add_argument("name", nargs="?", default="",
                          help="recipe name or file path")
    recipe_p.add_argument("--param", action="append", default=[],
                          help="param key=value")
    recipe_p.add_argument("--parallel", action="store_true",
                          help="run independent steps in parallel")
    recipe_p.add_argument("--json", action="store_true")
    recipe_p.add_argument("--mock-script", default="")
    recipe_p.set_defaults(func=cmd_recipe)

    mcp_p = sub.add_parser(
        "mcp", help="MCP servers: list, health, tools (incl. prompt skills); serve exposes read-only Styx tools over MCP stdio")
    _add_global_args(mcp_p, suppress=True)
    mcp_p.add_argument("action", choices=["list", "health", "tools", "serve"])
    mcp_p.set_defaults(func=cmd_mcp)

    plugins_p = sub.add_parser(
        "plugins", help="Code plugins: list, show")
    _add_global_args(plugins_p, suppress=True)
    plugins_p.add_argument("action", choices=["list", "show"])
    plugins_p.add_argument("name", nargs="?", default="")
    plugins_p.set_defaults(func=cmd_plugins)


    marketplace_p = sub.add_parser(
        "marketplace",
        help="Catalog: list, search, install, remove, verify, "
             "check-updates, update, auto-update for skills, "
             "plugins, and MCP manifests")
    _add_global_args(marketplace_p, suppress=True)
    marketplace_p.add_argument(
        "action",
        choices=["list", "search", "install", "remove", "verify",
                 "check-updates", "update", "auto-update",
                 "rollback"])
    marketplace_p.add_argument(
        "name", nargs="*", default=[],
        help="entry name[@version], or search words")
    marketplace_p.add_argument(
        "--kind", choices=["skill", "plugin", "mcp"], default="")
    marketplace_p.add_argument(
        "--catalog", action="append", default=[],
        help="extra catalog index: local JSON file or https URL "
             "(repeatable; bundled and profile-local always load)")
    marketplace_p.add_argument(
        "--approve", default="",
        help="exact approval phrase for install/remove, as shown "
             "by the command; omit to be prompted")
    marketplace_p.add_argument(
        "--trust-source", action="append", default=[],
        help="exact catalog source to trust for high-risk entries")
    marketplace_p.add_argument(
        "--trust-publisher", action="append", default=[],
        help="exact publisher to trust for high-risk entries")
    marketplace_p.add_argument(
        "--force", action="store_true",
        help="back up an unmanaged destination (install) or "
             "remove edited MCP settings (remove)")
    marketplace_p.add_argument(
        "--dry-run", action="store_true",
        help="install/remove: show the plan and exact approval "
             "phrase, change nothing")
    marketplace_p.add_argument(
        "--installed", action="store_true",
        help="list installed entries instead of the catalog")
    marketplace_p.add_argument("--json", action="store_true")
    marketplace_p.set_defaults(func=cmd_marketplace)

    browser_p = sub.add_parser(
        "browser", help="Browser tool: status, check")
    _add_global_args(browser_p, suppress=True)
    browser_p.add_argument("action", choices=["status", "check"])
    browser_p.set_defaults(func=cmd_browser)

    computer_p = sub.add_parser(
        "computer",
        help="OS computer use: status (backend probe, read-only)")
    _add_global_args(computer_p, suppress=True)
    computer_p.add_argument("action", choices=["status"])
    computer_p.add_argument(
        "--backend", default="",
        help="pin a backend: auto, xdotool, ydotool, pyautogui, "
             "cliclick, powershell")
    computer_p.set_defaults(func=cmd_computer)

    vault_p = sub.add_parser(
        "vault",
        help="Credential vault for browser sign-in: add, list, remove")
    _add_global_args(vault_p, suppress=True)
    vault_p.add_argument("action", choices=["add", "list", "remove"])
    vault_p.add_argument("name", nargs="?", default="",
                         help="credential name")
    vault_p.add_argument("--origin", default="",
                         help="exact https origin the credential "
                              "is bound to, e.g. https://example.com")
    vault_p.add_argument("--username", default="",
                         help="username stored (encrypted) with "
                              "the secret")
    vault_p.add_argument("--secret-env", default="",
                         help="read the secret from this environment "
                              "variable instead of prompting")
    vault_p.set_defaults(func=cmd_vault)

    voice_p = sub.add_parser(
        "voice",
        help="Voice seam: status, doctor, live loop, speak, "
             "transcribe (operator commands / realtime HTTP)")
    _add_global_args(voice_p, suppress=True)
    voice_p.add_argument(
        "action",
        choices=["status", "doctor", "live", "speak",
                 "transcribe"])
    voice_p.add_argument("file", nargs="?", default="",
                         help="audio file for transcribe")
    voice_p.add_argument("--text", default="",
                         help="text for speak")
    voice_p.add_argument("--out", default="",
                         help="audio output file for speak")
    voice_p.add_argument("--json", action="store_true",
                         help="doctor: print JSON")
    voice_p.add_argument("--probe", action="store_true",
                         help="doctor: also GET the realtime "
                              "/models route")
    voice_p.add_argument("--max-turns", type=int, default=0,
                         help="live: stop after N turns "
                              "(0 = until quit)")
    voice_p.add_argument("--record-seconds", type=float,
                         default=None,
                         help="live: seconds recorded per turn")
    voice_p.add_argument("--no-push-to-talk", action="store_true",
                         help="live: record back-to-back instead "
                              "of waiting for Enter")
    voice_p.add_argument("--no-voice-approval",
                         action="store_true",
                         help="live: answer exact approvals by "
                              "typing instead of voice")
    voice_p.add_argument("--text-fallback", action="store_true",
                         help="live: typed turns when no mic is "
                              "configured (replies still spoken)")
    voice_p.set_defaults(func=cmd_voice)

    goal_p = sub.add_parser(
        "goal", help="Durable goals and tracked commitments")
    _add_global_args(goal_p, suppress=True)
    goal_p.add_argument("action", choices=[
        "list", "add", "show", "log", "done", "reopen"])
    goal_p.add_argument("id", nargs="?", default="")
    goal_p.add_argument("--title", default="")
    goal_p.add_argument("--description", default="")
    goal_p.add_argument("--text", default="")
    goal_p.set_defaults(func=cmd_stack)

    artifact_p = sub.add_parser(
        "artifact", help="Durable HTML/Markdown deliverables")
    _add_global_args(artifact_p, suppress=True)
    artifact_p.add_argument("action", choices=["list", "show"])
    artifact_p.add_argument("slug", nargs="?", default="")
    artifact_p.set_defaults(func=cmd_stack)

    connector_p = sub.add_parser(
        "connector", help="Operator-defined API connectors")
    _add_global_args(connector_p, suppress=True)
    connector_p.add_argument("action", choices=["list", "search"])
    connector_p.add_argument("query", nargs="?", default="")
    connector_p.set_defaults(func=cmd_stack)

    team_p = sub.add_parser(
        "team", help="Agent teams: teammates, peer messages, "
                     "shared tasks")
    _add_global_args(team_p, suppress=True)
    team_p.add_argument("action", choices=[
        "list", "show", "join", "send", "inbox", "tasks"])
    team_p.add_argument("team", nargs="?", default="")
    team_p.add_argument("--as", dest="as_name", default="",
                        help="your member name (default user)")
    team_p.add_argument("--role", default="")
    team_p.add_argument("--to", default="")
    team_p.add_argument("--text", default="")
    team_p.set_defaults(func=cmd_stack)

    workflow_p = sub.add_parser(
        "workflow", help="Dynamic workflows: restricted scripts "
                         "orchestrating subagents (list, show, "
                         "validate, run, resume)")
    _add_global_args(workflow_p, suppress=True)
    workflow_p.add_argument("action", choices=[
        "list", "show", "validate", "run", "resume"])
    workflow_p.add_argument(
        "target", nargs="?", default="",
        help="script file (validate/run) or run id (show/resume)")
    workflow_p.add_argument("--name", default="")
    workflow_p.add_argument("--args", dest="wf_args", default="",
                            help="JSON object passed as script args")
    workflow_p.add_argument("--timeout", type=float, default=600.0)
    workflow_p.add_argument("--max-agents", type=int, default=None)
    workflow_p.add_argument("--limit", type=int, default=20)
    workflow_p.add_argument("--mock-script", default="",
                            help="deterministic mock script, as in "
                                 "run (needs --provider mock)")
    workflow_p.set_defaults(func=cmd_workflow)

    notify_p = sub.add_parser(
        "notify", help="Queued notifications")
    _add_global_args(notify_p, suppress=True)
    notify_p.add_argument("action", choices=["list"])
    notify_p.set_defaults(func=cmd_stack)
    return parser


def _dispatch(args) -> int:
    # demo needs task/mock_script attributes that cmd_run reads
    if args.command == "demo":
        args.task = ""
        args.mock_script = ""
        args.output_format = "text"
        args.output_schema = ""
        args.schema_repair_retries = 2
    if args.command in ("config", "checkpoints", "trust", "doctor", "otel", "acp", "repomap",
                        "skills", "context", "memory", "agents",
                        "worktree", "background-worker", "inbox",
                        "search", "journey", "learn", "reflect",
                        "curator", "trajectory", "profile", "cron",
                        "gateway", "recipe", "mcp", "plugins", "marketplace", "browser", "computer", "vault", "voice", "goal",
                        "artifact", "connector", "notify", "team", "workflow"):
        if not hasattr(args, "task"):
            args.task = ""
        if not hasattr(args, "mock_script"):
            args.mock_script = ""
    return args.func(args)


def _ensure_utf8_stdio() -> None:
    """Goal/status glyphs (⊙ ↻ ✓ ⏸) must not crash a legacy
    Windows console codepage (cp1252) mid-REPL."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if stream.isatty():
                reconfigure(encoding="utf-8", errors="replace")
            else:
                # Redirected output keeps the caller's encoding
                # (a parent decoding cp1252 must not get UTF-8);
                # unencodable glyphs degrade instead of crashing.
                reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


def main(argv=None) -> int:
    _ensure_utf8_stdio()
    args = build_parser().parse_args(argv)
    return _dispatch(args)


if __name__ == "__main__":
    raise SystemExit(main())
