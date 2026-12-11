"""Styx CLI.

Usage:
  styx run --task "Create hello.txt" --workspace ./workspace
  styx demo
  styx sessions list
  styx sessions show <id>
  styx sessions replay <id>
  styx memory list
  styx memory add --kind preference --text "Use plain language"
  styx memory delete <id>
  styx version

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
    terminal = TerminalTool(workspace, timeout_seconds=config.command_timeout_seconds,
                            max_output_chars=config.max_output_chars)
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
    runtime = AgentRuntime(config, provider, workspace, terminal, policy, sessions,
                           memory, audit, session, event_store=event_store)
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
    "STYX_DATA_DIR": "data_dir",
    "STYX_SESSION_ID": "session_id",
}


def load_config(args) -> StyxConfig:
    config = StyxConfig()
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
    return config


def cmd_run(args) -> int:
    config = load_config(args)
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
    print("Styx: task: %s" % args.task)
    print("Workspace: %s" % runtime.workspace.root)
    print("Provider: %s" % config.provider)
    print("Model: %s" % (config.effective_model() or "not set"))
    streamed = {"any": False}

    def on_delta(delta: str) -> None:
        streamed["any"] = True
        sys.stdout.write(delta)
        sys.stdout.flush()

    if args.interactive or config.stream:
        runtime.stream_callback = on_delta
    result = runtime.run(
        ask_callback=(lambda q: input("Styx asks: %s\nYour answer: " % q))
        if args.interactive else None)
    if streamed["any"]:
        print()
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
    # Scriptable contract: only a finished session exits 0. A stopped
    # session (provider error, budget, stuck, cancelled) exits 1 so
    # headless callers and CI can tell failure from success.
    return 0 if result.get("status") == "finished" else 1


def cmd_demo(args) -> int:
    args.task = "Demo: create hello.txt, list the workspace, and verify its contents."
    args.mock_script = None
    # Force mock for the demo, regardless of env provider.
    args.provider = "mock"
    return cmd_run(args)


def cmd_sessions(args) -> int:
    config = load_config(args)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="styx", description="Styx: safe terminal agent harness")
    parser.add_argument("--version", action="version", version="styx %s" % __version__)
    _add_global_args(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run a task")
    _add_global_args(run_p, suppress=True)
    run_p.add_argument("--task", required=True)
    run_p.add_argument("--mock-script", default="")
    run_p.set_defaults(func=cmd_run)

    demo_p = sub.add_parser("demo", help="Run the safe mock demo")
    _add_global_args(demo_p, suppress=True)
    demo_p.set_defaults(func=cmd_demo)

    sess_p = sub.add_parser("sessions", help="List, show, or replay sessions")
    _add_global_args(sess_p, suppress=True)
    sess_p.add_argument("action", choices=["list", "show", "replay"])
    sess_p.add_argument("session_id", nargs="?", default="")
    sess_p.set_defaults(func=cmd_sessions)

    mem_p = sub.add_parser("memory", help="Inspect or change persistent memory")
    _add_global_args(mem_p, suppress=True)
    mem_p.add_argument("action", choices=["list", "add", "delete"])
    mem_p.add_argument("--kind", default="preference")
    mem_p.add_argument("--text", default="")
    mem_p.add_argument("entry_id", nargs="?", default="")
    mem_p.set_defaults(func=cmd_memory)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    # demo needs task/mock_script attributes that cmd_run reads
    if args.command == "demo":
        args.task = ""
        args.mock_script = ""
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
