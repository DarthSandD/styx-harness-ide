"""Styx CLI.

Usage:
  styx run --task "Create hello.txt" --workspace ./workspace --provider mock
  styx demo
  styx sessions list
  styx sessions show <id>
  styx memory list
  styx memory add --kind preference --text "Use plain language"
  styx memory delete <id>
  styx version

The default provider is mock, so `styx demo` and `styx run` work
offline with no credentials. For a real model, use:
  --provider openai_compatible --base-url http://127.0.0.1:20128/v1 \
  --model darren1
with STYX_API_KEY set in the environment if that router needs one.
Styx never invokes a Hermes or Claude binary; the adapter calls the
router over HTTP directly.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# Allow running from a checkout without installing the package.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src"))

from styx_harness import __version__
from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig, apply_config_dict, load_config_file
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.mock import DEMO_SCRIPT, MockProvider
from styx_harness.models.openai_compatible import OpenAICompatibleProvider
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


def build_provider(config: StyxConfig, mock_script: list[dict] | None):
    if config.provider == "mock":
        return MockProvider(mock_script)
    if config.provider in ("openai_compatible", "nine_router", "9router"):
        return OpenAICompatibleProvider(
            base_url=config.base_url or os.environ.get("STYX_BASE_URL", ""),
            model=config.model or os.environ.get("STYX_MODEL", ""),
            api_key=config.api_key(),
        )
    raise ValueError("unknown provider: %s (use mock or openai_compatible)" % config.provider)


def make_runtime(config: StyxConfig, task: str, mock_script: list[dict] | None, interactive: bool):
    workspace = WorkspaceManager(config.workspace)
    terminal = TerminalTool(workspace, timeout_seconds=config.command_timeout_seconds,
                            max_output_chars=config.max_output_chars)
    approvals = ApprovalManager(auto_approve_low=config.auto_approve_low,
                                auto_approve_medium=config.auto_approve_medium,
                                auto_approve_high=config.auto_approve_high,
                                interactive=interactive)
    policy = PolicyEngine(workspace.root, approvals, allow_network=config.allow_network)
    sessions = SessionManager(config.data_dir)
    session = sessions.new_session(task, session_id=config.session_id)
    memory_path = os.path.join(config.data_dir, "memory.json")
    memory = JsonMemoryStore(memory_path)
    audit = AuditLogger(os.path.join(config.data_dir, "audit.jsonl"))
    provider = build_provider(config, mock_script)
    runtime = AgentRuntime(config, provider, workspace, terminal, policy, sessions, memory, audit, session)
    return runtime, sessions, memory


def load_config(args) -> StyxConfig:
    config = StyxConfig.from_env()
    if getattr(args, "config", ""):
        data = load_config_file(args.config)
        config = apply_config_dict(config, data)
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
    if getattr(args, "max_iterations", None) is not None:
        config.max_iterations = args.max_iterations
    if getattr(args, "auto_approve_medium", False):
        config.auto_approve_medium = True
    if getattr(args, "auto_approve_high", False):
        config.auto_approve_high = True
    if getattr(args, "allow_network", False):
        config.allow_network = True
    return config


def cmd_run(args) -> int:
    config = load_config(args)
    mock_script = None
    if args.mock_script:
        with open(args.mock_script, "r", encoding="utf-8") as handle:
            mock_script = json.load(handle)
    runtime, _sessions, _memory = make_runtime(config, args.task, mock_script, interactive=args.interactive)
    print("Styx: task: %s" % args.task)
    print("Workspace: %s" % runtime.workspace.root)
    print("Provider: %s" % config.provider)
    result = runtime.run(ask_callback=(lambda q: input("Styx asks: %s\nYour answer: " % q)) if args.interactive else None)
    print("\n" + result["report"])
    print("Session: %s" % result["session_id"])
    return 0


def cmd_demo(args) -> int:
    args.task = "Demo: create hello.txt, list the workspace, and verify its contents."
    args.mock_script = None
    # Force mock for the demo, regardless of env provider.
    args.provider = "mock"
    return cmd_run(args)


def cmd_sessions(args) -> int:
    config = load_config(args)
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
    target.add_argument("--data-dir", default="./data" if not suppress else argparse.SUPPRESS)
    target.add_argument("--max-iterations", type=int, default=None if not suppress else argparse.SUPPRESS)
    target.add_argument("--auto-approve-medium", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--auto-approve-high", action="store_true", default=argparse.SUPPRESS if suppress else False)
    target.add_argument("--allow-network", action="store_true", default=argparse.SUPPRESS if suppress else False)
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

    sess_p = sub.add_parser("sessions", help="List or show sessions")
    _add_global_args(sess_p, suppress=True)
    sess_p.add_argument("action", choices=["list", "show"])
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
