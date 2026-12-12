"""Styx CLI.

Usage:
  styx run --task "Create hello.txt" --workspace ./workspace
  styx repl --workspace ./workspace
  styx demo
  styx sessions list
  styx sessions show <id>
  styx sessions replay <id>
  styx sessions resume <id> --task "continue"
  styx config explain --workspace ./workspace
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
  styx context --workspace ./workspace
  styx agents list | show <name>
  styx background start --task "..." --workspace ./workspace
  styx background list | status <id> | output <id> | cancel <id>
  styx worktree list | merge <id> [--force] | discard <id>
  styx run --task "..." --output-format json
  styx run --task "..." --output-schema schema.json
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
Permission modes: observe, ask, trusted, plan. Sandbox dial:
--sandbox off, workspace-write, or read-only, separate from
approvals. Web tools (web_fetch, web_search) need exact approval
unless a WebFetch(domain) or WebSearch(pattern) allow rule covers
them; private addresses are SSRF-blocked unless --web-allow-private
is given for local development. Search uses STYX_SEARCH_API_URL
plus STYX_SEARCH_API_KEY when set, else a keyless HTML endpoint
that fails honestly when blocked.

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
from styx_harness.config import DEFAULT_BASE_URL, StyxConfig, apply_config_dict, load_config_file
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
        return MockProvider(mock_script)
    if provider in ROUTER_PROVIDERS:
        kwargs = _supported_kwargs(OpenAICompatibleProvider, {
            "stream": config.stream,
            "max_tokens": config.max_tokens,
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


def cli_approval_callback(command_or_key: str, cwd: str, risk: str, reasons: list[str]):
    print("\nApproval required (%s risk)." % risk)
    print("Exact command or key: %s" % command_or_key)
    print("Working directory: %s" % cwd)
    if reasons:
        print("Why: %s" % "; ".join(reasons))
    print("Approving covers this exact command or key only.")
    answer = input("Approve? [yes/no/cancel]: ").strip().lower()
    if answer in ("yes", "y"):
        return True
    if answer in ("cancel", "c"):
        return "cancel"
    return False


def make_runtime(config: StyxConfig, task: str, mock_script: list[dict] | None, interactive: bool):
    workspace = WorkspaceManager(config.workspace)
    loaded = getattr(config, "loaded_settings", None)
    if loaded is None:
        from styx_harness.settings import load_settings

        loaded = load_settings(workspace.root,
                               trust_workspace=config.trust_workspace)
        config.loaded_settings = loaded
    from styx_harness.hooks import HookRunner
    from styx_harness.policy.rules import PermissionRules
    from styx_harness.sandbox import Sandbox

    rules = PermissionRules(
        deny=[rule for rule, _scope in loaded.permissions.get("deny", [])],
        ask=[rule for rule, _scope in loaded.permissions.get("ask", [])],
        allow=[rule for rule, _scope in loaded.permissions.get("allow", [])],
    )
    hooks = HookRunner(loaded.hooks, cwd=workspace.root)
    sandbox = Sandbox(mode=config.sandbox, workspace=workspace.root,
                      allow_network=config.allow_network,
                      required=config.sandbox_required)
    terminal = TerminalTool(workspace, timeout_seconds=config.command_timeout_seconds,
                            max_output_chars=config.max_output_chars,
                            sandbox=sandbox)
    # The runtime approval callback is preferred over the approval
    # manager interactive prompt, so approvals land in the event log.
    approvals = ApprovalManager(auto_approve_low=config.auto_approve_low,
                                auto_approve_medium=config.auto_approve_medium,
                                auto_approve_high=config.auto_approve_high,
                                interactive=False)
    policy = PolicyEngine(workspace.root, approvals, allow_network=config.allow_network)
    sessions = SessionManager(config.data_dir)
    session = sessions.new_session(task, session_id=config.session_id)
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
        enable_mcp=config.mcp_enabled)
    from styx_harness.delegation import ProfileLibrary

    profiles = ProfileLibrary.discover(
        workspace.root, trusted=bool(loaded.trusted))
    for warning in profiles.warnings:
        print("Agents warning: %s" % warning, file=sys.stderr)

    def provider_factory(child_config, profile):
        # A profile model gets its own provider instance; the mock
        # script is one shared sequence, so mock children reuse the
        # parent provider instead of replaying the script.
        if (child_config.provider or "").strip().lower() == "mock":
            return None
        return build_provider(child_config, None)

    runtime = AgentRuntime(config, provider, workspace, terminal, policy, sessions,
                           memory, audit, session, event_store=event_store,
                           rules=rules, hooks=hooks,
                           checkpoints=checkpoints, settings=loaded,
                           context_engine=context_engine,
                           profiles=profiles,
                           provider_factory=provider_factory)
    if interactive:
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
    "STYX_MAX_APPROVALS": "max_approvals",
    "STYX_MAX_SESSION_SECONDS": "max_session_seconds",
    "STYX_COMMAND_TIMEOUT": "command_timeout_seconds",
    "STYX_MAX_OUTPUT_CHARS": "max_output_chars",
    "STYX_MAX_TOOL_CALLS": "max_tool_calls",
    "STYX_MAX_TOTAL_TOKENS": "max_total_tokens",
    "STYX_MAX_COST_USD": "max_cost_usd",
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
    "STYX_SANDBOX": "sandbox",
    "STYX_SANDBOX_REQUIRED": "sandbox_required",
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
}


def load_config(args) -> StyxConfig:
    config = StyxConfig()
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
                               trust_workspace=trust_hint)
        config.loaded_settings = loaded
        values = {k: v for k, v in loaded.values.items()
                  if k not in ("permissions", "hooks")}
        sandbox_value = values.pop("sandbox", None)
        if isinstance(sandbox_value, dict):
            if sandbox_value.get("mode"):
                config.sandbox = str(sandbox_value["mode"])
            if "required" in sandbox_value:
                config.sandbox_required = bool(sandbox_value["required"])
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
    for field_name in ("max_iterations", "max_tokens", "max_tool_calls",
                       "max_total_tokens", "max_cost_usd", "stuck_repeat_limit"):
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
    return config


def cmd_run(args) -> int:
    config = load_config(args)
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
    try:
        runtime, _sessions, _memory = make_runtime(
            config, args.task, mock_script, interactive=args.interactive)
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    if output_format != "json":
        print("Styx: task: %s" % args.task)
        print("Workspace: %s" % runtime.workspace.root)
        print("Provider: %s" % config.provider)
        print("Model: %s" % (config.effective_model() or "not set"))
        print("Permission mode: %s" % config.permission_mode)
        if runtime.terminal.sandbox is not None:
            print(runtime.terminal.sandbox.describe())
    loaded = getattr(config, "loaded_settings", None)
    if loaded is not None:
        for warning in loaded.warnings:
            print("Settings warning: %s" % warning, file=sys.stderr)
    streamed = {"any": False}

    def on_delta(delta: str) -> None:
        streamed["any"] = True
        sys.stdout.write(delta)
        sys.stdout.flush()

    if output_format != "json" and (args.interactive or config.stream):
        runtime.stream_callback = on_delta
    result = runtime.run(
        ask_callback=(lambda q: input("Styx asks: %s\nYour answer: " % q))
        if args.interactive else None)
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
        print()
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
        }
        print(json.dumps(envelope, indent=2, sort_keys=True))
    else:
        print("\n" + result["report"])
        usage = result.get("usage", {})
        print("Usage: %d input, %d output, %d total tokens" % (
            usage.get("input_tokens", 0), usage.get("output_tokens", 0),
            usage.get("total_tokens", 0)))
        if result.get("cost_known"):
            print("Cost: USD %.6f" % result.get("cost_usd", 0.0))
        else:
            print("Cost: unknown")
        print("Session: %s" % result["session_id"])
        print("Event log: %s" % result.get("event_log_path", ""))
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
    if status == "schema_invalid":
        return 3
    return 0 if status == "finished" else 1


def cmd_demo(args) -> int:
    args.task = "Demo: create hello.txt, list the workspace, and verify its contents."
    args.mock_script = None
    # Force mock for the demo, regardless of env provider.
    args.provider = "mock"
    return cmd_run(args)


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
        mock_script = None
        if getattr(args, "mock_script", ""):
            with open(args.mock_script, "r", encoding="utf-8") as handle:
                mock_script = json.load(handle)
        try:
            runtime, _s, _m = make_runtime(
                config, args.task, mock_script,
                interactive=getattr(args, "interactive", False))
        except ValueError as exc:
            print("Styx: %s" % exc, file=sys.stderr)
            return 2
        # Continue the same session record and conversation.
        runtime.session = previous
        runtime._started = True
        result = runtime.run(task=args.task,
                             messages=previous.get("messages"))
        print(result["summary"])
        print("Session: %s  Status: %s"
              % (result["session_id"], result["status"]))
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
    if args.action in ("inbox", "propose", "approve", "reject", "show"):
        from styx_harness.instructions import MEMORY_CAPS, MemoryInbox

        inbox = MemoryInbox(config.data_dir)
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
        try:
            if args.action == "approve":
                entry = inbox.approve(args.entry_id)
                print("Approved %s into %s memory"
                      % (entry["id"], entry["kind"]))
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
    target.add_argument("--workspace", default=default)
    target.add_argument("--provider", default=default)
    target.add_argument("--model", default=default)
    target.add_argument("--base-url", default=default)
    target.add_argument("--data-dir", default=default)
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
    target.add_argument("--stuck-repeat-limit", type=int,
                        default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--auto-approve-medium", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--auto-approve-high", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--allow-network", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--no-stream", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--interactive", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--permission-mode", choices=["observe", "ask", "trusted", "plan"],
                        default=argparse.SUPPRESS if suppress else "")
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



def cmd_config(args) -> int:
    config = load_config(args)
    loaded = getattr(config, "loaded_settings", None)
    if loaded is None:
        print("no settings loaded", file=sys.stderr)
        return 1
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
    return 0


def cmd_trust(args) -> int:
    config = load_config(args)
    from styx_harness.settings import add_trust

    workspace = os.path.abspath(config.workspace)
    add_trust(workspace)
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


def cmd_skills(args) -> int:
    config = load_config(args)
    engine = _build_context_engine(config)
    try:
        for warning in engine.warnings:
            print("Warning: %s" % warning, file=sys.stderr)
        if args.action == "list":
            if not engine.skills.skills:
                print("no skills discovered")
                return 0
            for name in engine.skills.names():
                skill = engine.skills.skills[name]
                print("%s  [%s] %s" % (name, skill.source,
                                       skill.description[:120]))
            return 0
        if args.action == "show":
            try:
                print(engine.skills.invoke(args.name))
            except ValueError as exc:
                print("Styx: %s" % exc, file=sys.stderr)
                return 1
            return 0
        print("unknown skills action", file=sys.stderr)
        return 2
    finally:
        engine.close()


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
        trusted=bool(loaded.trusted) if loaded is not None else False)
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


def _background_inner_argv(args, config) -> list:
    argv = ["run", "--task", args.task,
            "--workspace", os.path.abspath(config.workspace),
            "--data-dir", os.path.abspath(config.data_dir),
            "--provider", config.provider,
            "--permission-mode", config.permission_mode,
            "--sandbox", config.sandbox]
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
        load_state, read_output, refresh_status, start_background)

    stall = getattr(args, "stall_seconds", None) \
        or DEFAULT_STALL_SECONDS
    if args.action == "start":
        if not getattr(args, "task", ""):
            print("background start needs --task", file=sys.stderr)
            return 2
        state = start_background(
            config.data_dir,
            _background_inner_argv(args, config), task=args.task)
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
  /rewind <id>   restore files to a checkpoint
  /context       context budget by category (estimates)
  /skills        list skills (metadata only until invoked)
  /memory        show bounded memory and pending proposals
  /compact       compact the conversation now, with re-injection
  /agents        list delegatable subagent profiles
  /background    list background sessions
  /model         show provider and model
  /exit          leave the REPL
Anything else is sent as a task. Approvals are exact, per command.
Web tools (web_fetch, web_search) ask for exact approval showing
the URL or query, unless a WebFetch/WebSearch allow rule covers it."""


def cmd_repl(args) -> int:
    config = load_config(args)
    mock_script = None
    if getattr(args, "mock_script", ""):
        with open(args.mock_script, "r", encoding="utf-8") as handle:
            mock_script = json.load(handle)
    try:
        runtime, _sessions, _memory = make_runtime(
            config, "interactive session", mock_script, interactive=True)
    except ValueError as exc:
        print("Styx: %s" % exc, file=sys.stderr)
        return 2
    print("Styx REPL. Workspace: %s" % runtime.workspace.root)
    print("Provider: %s  Model: %s  Permission mode: %s"
          % (config.provider, config.effective_model() or "not set",
             config.permission_mode))
    if runtime.terminal.sandbox is not None:
        print(runtime.terminal.sandbox.describe())
    print("Type /help for commands, /exit to leave.")
    messages = None
    while True:
        try:
            line = input("styx> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line.startswith("/"):
            parts = line.split(maxsplit=1)
            command = parts[0].lower()
            rest = parts[1] if len(parts) > 1 else ""
            if command in ("/exit", "/quit"):
                return 0
            if command == "/help":
                print(SLASH_HELP)
            elif command == "/plan":
                if config.permission_mode == "plan":
                    config.permission_mode = "ask"
                else:
                    config.permission_mode = "plan"
                print("Permission mode: %s" % config.permission_mode)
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
                    items = runtime.checkpoints.list()
                    if not items:
                        print("no checkpoints")
                    for item in items:
                        print("%s  %s  %s"
                              % (item.id[:12], item.created_at, item.label))
            elif command == "/rewind":
                if runtime.checkpoints is None or not rest:
                    print("usage: /rewind <checkpoint id>")
                else:
                    matches = [item.id for item in runtime.checkpoints.list()
                               if item.id.startswith(rest)]
                    target = matches[0] if len(matches) == 1 else rest
                    try:
                        result = runtime.checkpoints.restore(target)
                        print("Restored %s" % result["restored"][:12])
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
            elif command == "/model":
                print("Provider: %s  Model: %s"
                      % (config.provider,
                         config.effective_model() or "not set"))
            elif command == "/context":
                print(runtime.context_report(messages))
            elif command == "/skills":
                engine = runtime.context_engine
                if engine is None or not engine.skills.skills:
                    print("no skills discovered")
                else:
                    for name in engine.skills.names():
                        skill = engine.skills.skills[name]
                        loaded = " (loaded)" if name in \
                            engine.skills.loaded_names else ""
                        print("%s  [%s] %s%s"
                              % (name, skill.source,
                                 skill.description[:120], loaded))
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
                        print("Compacted (%s): about %d -> %d tokens, "
                              "%d tool results pruned, %d messages "
                              "summarized"
                              % (last["stage"], last["tokens_before"],
                                 last["tokens_after"],
                                 last["pruned_tool_results"],
                                 last["compacted_messages"]))
                    else:
                        print("conversation already small; nothing "
                              "compacted")
            else:
                print("unknown command %s; /help lists commands" % command)
            continue
        result = runtime.run(
            ask_callback=lambda q: input("Styx asks: %s\nYour answer: " % q),
            task=line, messages=messages)
        messages = result.get("messages")
        print(result["summary"])
        if result.get("plan_path"):
            print("Plan written to %s" % result["plan_path"])
        print("Session: %s  Status: %s"
              % (result["session_id"], result["status"]))



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="styx", description="Styx: safe terminal agent harness")
    parser.add_argument("--version", action="version", version="styx %s" % __version__)
    _add_global_args(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a task")
    _add_global_args(run_p, suppress=True)
    run_p.add_argument("--task", required=True)
    run_p.add_argument("--mock-script", default="")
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

    sess_p = sub.add_parser("sessions", help="List, show, or replay sessions")
    _add_global_args(sess_p, suppress=True)
    sess_p.add_argument("action", choices=["list", "show", "replay", "resume"])
    sess_p.add_argument("session_id", nargs="?", default="")
    sess_p.add_argument("--task", default="")
    sess_p.add_argument("--mock-script", default="")
    sess_p.set_defaults(func=cmd_sessions)

    mem_p = sub.add_parser("memory", help="Inspect or change persistent memory")
    _add_global_args(mem_p, suppress=True)
    mem_p.add_argument("action", choices=["list", "add", "delete",
                                          "inbox", "propose", "approve",
                                          "reject", "show"])
    mem_p.add_argument("--kind", default="preference")
    mem_p.add_argument("--text", default="")
    mem_p.add_argument("entry_id", nargs="?", default="")
    mem_p.set_defaults(func=cmd_memory)

    repomap_p = sub.add_parser("repomap", help="Ranked repository map within a token budget")
    _add_global_args(repomap_p, suppress=True)
    repomap_p.add_argument("--budget", type=int, default=1024)
    repomap_p.set_defaults(func=cmd_repomap)

    skills_p = sub.add_parser("skills", help="List skills or show one body")
    _add_global_args(skills_p, suppress=True)
    skills_p.add_argument("action", choices=["list", "show"])
    skills_p.add_argument("name", nargs="?", default="")
    skills_p.set_defaults(func=cmd_skills)

    context_p = sub.add_parser("context", help="Context budget by category")
    _add_global_args(context_p, suppress=True)
    context_p.set_defaults(func=cmd_context)

    repl_p = sub.add_parser("repl", help="Interactive session with slash commands")
    _add_global_args(repl_p, suppress=True)
    repl_p.add_argument("--mock-script", default="")
    repl_p.set_defaults(func=cmd_repl)

    config_p = sub.add_parser("config", help="Explain settings scopes")
    _add_global_args(config_p, suppress=True)
    config_p.add_argument("action", choices=["explain"])
    config_p.set_defaults(func=cmd_config)

    ckpt_p = sub.add_parser("checkpoints", help="List or restore checkpoints")
    _add_global_args(ckpt_p, suppress=True)
    ckpt_p.add_argument("action", choices=["list", "restore"])
    ckpt_p.add_argument("checkpoint_id", nargs="?", default="")
    ckpt_p.set_defaults(func=cmd_checkpoints)

    agents_p = sub.add_parser("agents", help="List or show subagent profiles")
    _add_global_args(agents_p, suppress=True)
    agents_p.add_argument("action", choices=["list", "show"])
    agents_p.add_argument("name", nargs="?", default="")
    agents_p.set_defaults(func=cmd_agents)

    bg_p = sub.add_parser("background", help="Background sessions: start, list, status, output, cancel")
    _add_global_args(bg_p, suppress=True)
    bg_p.add_argument("action",
                      choices=["start", "list", "status", "output",
                               "cancel"])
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
    return parser


def _dispatch(args) -> int:
    # demo needs task/mock_script attributes that cmd_run reads
    if args.command == "demo":
        args.task = ""
        args.mock_script = ""
        args.output_format = "text"
        args.output_schema = ""
        args.schema_repair_retries = 2
    if args.command in ("config", "checkpoints", "trust", "repomap",
                        "skills", "context", "memory", "agents",
                        "worktree", "background-worker"):
        if not hasattr(args, "task"):
            args.task = ""
        if not hasattr(args, "mock_script"):
            args.mock_script = ""
    return args.func(args)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return _dispatch(args)


if __name__ == "__main__":
    raise SystemExit(main())
