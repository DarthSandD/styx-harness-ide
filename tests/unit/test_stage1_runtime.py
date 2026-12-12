"""Stage 1 control plane integration tests.

Covers the study acceptance criteria end to end through the runtime
and CLI: compound-command bypass fails closed, untrusted repo cannot
load hooks or allow rules, plan mode cannot edit, checkpoint restore
files-only works, and a hook can deny a tool with the model seeing
the reason.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.checkpoints import CheckpointManager
from styx_harness.config import StyxConfig
from styx_harness.hooks import HookRunner
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.policy.rules import PermissionRules
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(text="", calls=None):
    return AssistantTurn(text=text, tool_calls=list(calls or []),
                         usage=Usage(),
                         finish_reason="tool_calls" if calls else "stop",
                         model="fake-native")


class FakeProvider:
    name = "fake_native"

    def __init__(self, turns):
        self.turns = list(turns)
        self.index = 0
        self.seen_messages = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_messages.append(copy.deepcopy(messages))
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Done.")
        return copy.deepcopy(current)


def make_runtime(tmp, provider, config_overrides=None, rules=None,
                 hooks=None, checkpoints=False, approval_callback=None):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native")
    for key, value in (config_overrides or {}).items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage 1 test task")
    memory = JsonMemoryStore(os.path.join(data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(data_dir, "audit.jsonl"))
    manager = CheckpointManager(ws_dir, data_dir) if checkpoints else None
    runtime = AgentRuntime(config, provider, workspace, terminal, policy,
                           sessions, memory, audit, session,
                           rules=rules, hooks=hooks, checkpoints=manager)
    if approval_callback is not None:
        runtime.approval_callback = approval_callback
    return runtime, ws_dir, data_dir


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def tool_contents(result):
    return [json.loads(m["content"]) for m in result["messages"]
            if m["role"] == "tool"]


class TestStage1Runtime(unittest.TestCase):
    def test_hook_denies_tool_and_model_sees_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable(
                "PreToolUse", "write",
                lambda payload: {"decision": "deny",
                                 "reason": "writes are frozen today"})
            provider = FakeProvider([
                turn("Writing.", [call("c1", "write", path="a.txt",
                                       content="hello\n")]),
                turn("Understood, writes are frozen."),
            ])
            runtime, ws_dir, _ = make_runtime(tmp, provider, hooks=hooks)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "a.txt")))
            contents = tool_contents(result)
            self.assertEqual(len(contents), 1)
            self.assertFalse(contents[0]["ok"])
            self.assertIn("hook denied: writes are frozen today",
                          contents[0]["error"])
            # The model actually received the reason in its messages.
            seen = json.dumps(provider.seen_messages[-1])
            self.assertIn("writes are frozen today", seen)

    def test_plan_mode_blocks_edit_and_writes_plan_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Editing.", [call("c1", "edit", path="a.txt",
                                       old_text="old", new_text="new")]),
                turn("Plan: 1. read a.txt 2. edit old to new 3. test."),
            ])
            runtime, ws_dir, data_dir = make_runtime(
                tmp, provider, config_overrides={"permission_mode": "plan"})
            write(os.path.join(ws_dir, "a.txt"), "old\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(read(os.path.join(ws_dir, "a.txt")), "old\n")
            contents = tool_contents(result)
            self.assertIn("plan mode", contents[0]["error"])
            self.assertTrue(result["plan_path"])
            self.assertTrue(os.path.exists(result["plan_path"]))
            self.assertIn("Plan:", read(result["plan_path"]))
            # System prompt carries the plan-mode instruction.
            system = provider.seen_messages[0][0]["content"]
            self.assertIn("plan mode", system)

    def test_deny_rule_blocks_bash_and_allow_rule_skips_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            rules = PermissionRules(deny=["Bash(rm:*)"],
                                    allow=["Bash(echo:*)"])
            provider = FakeProvider([
                turn("Trying.", [
                    call("c1", "bash", command="rm a.txt"),
                    call("c2", "bash", command="echo hello"),
                ]),
                turn("Done."),
            ])
            runtime, ws_dir, _ = make_runtime(tmp, provider, rules=rules)
            write(os.path.join(ws_dir, "a.txt"), "keep\n")
            result = runtime.run()
            self.assertTrue(os.path.exists(os.path.join(ws_dir, "a.txt")))
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])
            self.assertIn("permission rule denied", contents[0]["error"])
            self.assertTrue(contents[1]["ok"])

    def test_compound_command_cannot_bypass_allow_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            rules = PermissionRules(allow=["Bash(echo:*)"])
            provider = FakeProvider([
                turn("Trying.", [call(
                    "c1", "bash",
                    command="echo hi && rm a.txt")]),
                turn("Done."),
            ])
            # No approval callback: the rm segment is unmatched, so
            # the compound command must not ride the echo allow rule;
            # it falls to approval and blocks.
            runtime, ws_dir, _ = make_runtime(tmp, provider, rules=rules)
            write(os.path.join(ws_dir, "a.txt"), "keep\n")
            result = runtime.run()
            self.assertTrue(os.path.exists(os.path.join(ws_dir, "a.txt")))
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])

    def test_ask_rule_forces_approval_despite_auto_approve(self):
        with tempfile.TemporaryDirectory() as tmp:
            rules = PermissionRules(ask=["Edit(**)"])
            provider = FakeProvider([
                turn("Editing.", [call("c1", "edit", path="a.txt",
                                       old_text="old", new_text="new")]),
                turn("Done."),
            ])
            asked = []
            runtime, ws_dir, _ = make_runtime(
                tmp, provider, rules=rules,
                approval_callback=lambda *a: asked.append(a) or False)
            write(os.path.join(ws_dir, "a.txt"), "old\n")
            result = runtime.run()
            self.assertEqual(len(asked), 1)
            self.assertEqual(read(os.path.join(ws_dir, "a.txt")), "old\n")
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])

    def test_allow_rule_never_overrides_git_push_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            rules = PermissionRules(allow=["Bash(git:*)"])
            provider = FakeProvider([
                turn("Pushing.", [call("c1", "bash",
                                       command="git push origin main")]),
                turn("Done."),
            ])
            runtime, _ws, _ = make_runtime(tmp, provider, rules=rules)
            result = runtime.run()
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])
            self.assertIn("prohibited", contents[0]["error"])

    def test_checkpoint_created_and_rewind_restores_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Writing.", [call("c1", "write", path="a.txt",
                                       content="version two\n"),
                                  call("c2", "write", path="b.txt",
                                       content="new file\n")]),
                turn("Done."),
            ])
            runtime, ws_dir, data_dir = make_runtime(
                tmp, provider, checkpoints=True)
            write(os.path.join(ws_dir, "a.txt"), "version one\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertGreaterEqual(len(result["checkpoints"]), 1)
            manager = CheckpointManager(ws_dir, data_dir)
            items = manager.list()
            self.assertGreaterEqual(len(items), 1)
            # Oldest checkpoint is session start, before the writes.
            first = items[-1]
            outcome = manager.restore(first.id)
            self.assertEqual(read(os.path.join(ws_dir, "a.txt")),
                             "version one\n")
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "b.txt")))
            self.assertIn("b.txt", outcome["deleted"])


class TestStage1Cli(unittest.TestCase):
    def run_cli(self, args, tmp, stdin=""):
        env = dict(os.environ)
        env["HOME"] = os.path.join(tmp, "home")
        os.makedirs(env["HOME"], exist_ok=True)
        return subprocess.run(
            [sys.executable, "-m", "styx_harness.cli"] + args,
            cwd=REPO, env={**env, "PYTHONPATH": os.path.join(REPO, "src")},
            input=stdin, capture_output=True, text=True, timeout=60)

    def test_config_explain_and_untrusted_project_hooks_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            write(os.path.join(ws, ".styx", "settings.json"), json.dumps({
                "permission_mode": "plan",
                "permissions": {"allow": ["Bash(echo:*)"],
                                "deny": ["Bash(rm:*)"]},
                "hooks": {"PreToolUse": [
                    {"matcher": "write", "command": "exit 2"}]},
            }))
            proc = self.run_cli(
                ["config", "explain", "--workspace", ws,
                 "--data-dir", os.path.join(tmp, "data")], tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("workspace trusted: False", proc.stdout)
            self.assertIn("Bash(rm:*)", proc.stdout)
            # Untrusted: allow rule and hook dropped with warnings.
            self.assertIn("warning", proc.stdout.lower())

    def test_repl_slash_commands_with_mock(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            proc = self.run_cli(
                ["repl", "--workspace", ws, "--provider", "mock",
                 "--data-dir", os.path.join(tmp, "data")], tmp,
                stdin="/help\n/plan\n/plan\n/permissions\n/exit\n")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Slash commands", proc.stdout)
            self.assertIn("Permission mode: plan", proc.stdout)
            self.assertIn("Permission mode: ask", proc.stdout)

    def test_sessions_resume_continues_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            data = os.path.join(tmp, "data")
            os.makedirs(ws)
            first = self.run_cli(
                ["run", "--task", "Demo task", "--workspace", ws,
                 "--provider", "mock", "--data-dir", data], tmp)
            self.assertEqual(first.returncode, 0, first.stderr)
            session_id = ""
            for line in first.stdout.splitlines():
                if line.startswith("Session: "):
                    session_id = line.split("Session: ", 1)[1].strip()
            self.assertTrue(session_id)
            second = self.run_cli(
                ["sessions", "resume", session_id, "--task", "Again",
                 "--workspace", ws, "--provider", "mock",
                 "--data-dir", data], tmp)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn(session_id, second.stdout)


if __name__ == "__main__":
    unittest.main()
