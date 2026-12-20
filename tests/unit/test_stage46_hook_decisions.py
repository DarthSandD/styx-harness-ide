"""Stage 46: hook updatedInput and permissionDecision.

PreToolUse hooks may replace the tool input
(hookSpecificOutput.updatedInput, last hook wins, later hooks see
the updated input) and steer approval
(hookSpecificOutput.permissionDecision allow/deny/ask, precedence
deny > ask > allow across hooks). The updated input is what the
approval prompt shows and what executes; a hook allow only skips
the approval prompt, never plan/observe blocks, deny permission
rules, or prohibited commands. Command hooks (stdout JSON) and
callable hooks share one parser; malformed values warn, never
crash.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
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


class _TmpDir:
    """TemporaryDirectory that never raises on cleanup (Windows)."""

    def __enter__(self):
        self.path = tempfile.mkdtemp()
        return self.path

    def __exit__(self, *exc):
        shutil.rmtree(self.path, ignore_errors=True)
        return False


_counter = [0]


def command_hook(tmp, payload, exit_code=0, matcher=""):
    _counter[0] += 1
    script = os.path.join(tmp, "hook_%d.py" % _counter[0])
    with open(script, "w", encoding="utf-8") as handle:
        handle.write(
            "import json, sys\n"
            "sys.stdout.write(%r)\n"
            "sys.exit(%d)\n" % (json.dumps(payload), exit_code))
    command = '"%s" "%s"' % (
        sys.executable.replace("\\", "/"), script.replace("\\", "/"))
    return {"matcher": matcher, "command": command}


def specific(**fields):
    body = {"hookEventName": "PreToolUse"}
    body.update(fields)
    return {"hookSpecificOutput": body}


def runner_with(*outputs, event="PreToolUse"):
    runner = HookRunner()
    for output in outputs:
        runner.add_callable(event, "", lambda p, o=output: o)
    return runner


class TestHookDecisionParsing(unittest.TestCase):
    def test_last_updated_input_wins_and_later_hooks_see_it(self):
        seen = []
        runner = HookRunner()
        runner.add_callable("PreToolUse", "", lambda p: specific(
            updatedInput={"path": "first.txt", "content": "1"}))

        def second(payload):
            seen.append(copy.deepcopy(payload.get("tool_input")))
            return specific(
                updatedInput={"path": "second.txt", "content": "2"})

        runner.add_callable("PreToolUse", "", second)
        result = runner.run("PreToolUse", {
            "tool_name": "write",
            "tool_input": {"path": "orig.txt", "content": "0"}})
        self.assertEqual(result.updated_input,
                         {"path": "second.txt", "content": "2"})
        self.assertEqual(seen, [{"path": "first.txt", "content": "1"}])
        self.assertTrue(result.outputs[0]["input_updated"])
        self.assertEqual(result.outputs[0]["updated_input_keys"],
                         ["content", "path"])

    def test_non_object_updated_input_ignored_with_warning(self):
        for bad in ("text", ["x"], 42, None):
            result = runner_with(specific(updatedInput=bad)).run(
                "PreToolUse", {"tool_name": "write"})
            self.assertIsNone(result.updated_input)
            warnings = result.outputs[0].get("warnings", [])
            self.assertTrue(any("updatedInput" in w for w in warnings),
                            bad)

    def test_wrong_event_ignored_with_warning(self):
        runner = HookRunner()
        runner.add_callable("PostToolUse", "", lambda p: {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "permissionDecision": "deny",
                "updatedInput": {"path": "x.txt"}}})
        result = runner.run("PostToolUse", {"tool_name": "write"})
        self.assertEqual(result.decision, "none")
        self.assertEqual(result.permission_decision, "")
        self.assertIsNone(result.updated_input)
        warnings = result.outputs[0].get("warnings", [])
        self.assertTrue(any("permissionDecision" in w
                            for w in warnings))
        self.assertTrue(any("updatedInput" in w for w in warnings))

    def test_invalid_permission_decision_ignored_with_warning(self):
        for bad in ("maybe", "", 42, None, ["allow"]):
            result = runner_with(specific(
                permissionDecision=bad)).run(
                    "PreToolUse", {"tool_name": "write"})
            self.assertEqual(result.decision, "none")
            self.assertEqual(result.permission_decision, "")
            warnings = result.outputs[0].get("warnings", [])
            self.assertTrue(any("permissionDecision" in w
                                for w in warnings), bad)

    def test_precedence_deny_over_ask_over_allow(self):
        allow = specific(permissionDecision="allow")
        ask = specific(permissionDecision="ask",
                       permissionDecisionReason="check first")
        deny = specific(permissionDecision="deny",
                        permissionDecisionReason="never this")
        result = runner_with(allow, ask).run(
            "PreToolUse", {"tool_name": "write"})
        self.assertEqual(result.permission_decision, "ask")
        self.assertEqual(result.permission_reason, "check first")
        result = runner_with(ask, allow).run(
            "PreToolUse", {"tool_name": "write"})
        self.assertEqual(result.permission_decision, "ask")
        result = runner_with(allow, deny).run(
            "PreToolUse", {"tool_name": "write"})
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "never this")
        self.assertEqual(result.permission_decision, "deny")
        result = runner_with(ask, deny).run(
            "PreToolUse", {"tool_name": "write"})
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "never this")

    def test_existing_decision_field_still_works_and_wins(self):
        result = runner_with({"decision": "deny", "reason": "old"}).run(
            "PreToolUse", {"tool_name": "bash"})
        self.assertEqual((result.decision, result.reason),
                         ("deny", "old"))
        result = runner_with(
            dict(specific(permissionDecision="allow"),
                 decision="block", reason="blocked")).run(
                     "PreToolUse", {"tool_name": "bash"})
        self.assertEqual((result.decision, result.reason),
                         ("deny", "blocked"))
        self.assertEqual(result.permission_decision, "")
        result = runner_with({"decision": "allow", "reason": "ok"}).run(
            "PreToolUse", {"tool_name": "bash"})
        self.assertEqual((result.decision, result.reason),
                         ("allow", "ok"))

    def test_exit_2_wins_over_allow_and_updated_input(self):
        with _TmpDir() as tmp:
            runner = HookRunner({"PreToolUse": [command_hook(
                tmp, specific(
                    permissionDecision="allow",
                    updatedInput={"path": "x.txt", "content": "x"}),
                exit_code=2)]}, cwd=tmp)
            result = runner.run("PreToolUse", {"tool_name": "write"})
            self.assertEqual(result.decision, "deny")
            self.assertEqual(result.permission_decision, "")
            self.assertIsNone(result.updated_input)
            # Auditable in the per-hook output, not applied.
            self.assertTrue(result.outputs[0]["input_updated"])
            self.assertEqual(
                result.outputs[0]["permission_decision"], "allow")

    def test_command_hook_parity(self):
        with _TmpDir() as tmp:
            runner = HookRunner({"PreToolUse": [command_hook(
                tmp, specific(
                    permissionDecision="ask",
                    permissionDecisionReason="from command",
                    updatedInput={"path": "cmd.txt",
                                  "content": "cmd"}))]}, cwd=tmp)
            result = runner.run("PreToolUse", {"tool_name": "write"})
            self.assertEqual(result.permission_decision, "ask")
            self.assertEqual(result.permission_reason, "from command")
            self.assertEqual(result.updated_input,
                             {"path": "cmd.txt", "content": "cmd"})


# -- runtime integration -------------------------------------------------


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

    def complete(self, messages, tools=None, on_text_delta=None):
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Done.")
        return copy.deepcopy(current)


def make_runtime(tmp, provider, hooks=None, rules=None,
                 permission_mode="ask", auto_medium=True,
                 approval_verdict=True):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native",
                        permission_mode=permission_mode)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=auto_medium)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage 46 test task")
    memory = JsonMemoryStore(os.path.join(data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(data_dir, "audit.jsonl"))
    runtime = AgentRuntime(config, provider, workspace, terminal,
                           policy, sessions, memory, audit, session,
                           rules=rules, hooks=hooks)
    prompts = []

    def callback(key, cwd, risk, reasons, detail=None):
        prompts.append({"key": key, "risk": risk,
                        "reasons": list(reasons), "detail": detail})
        return approval_verdict

    runtime.approval_callback = callback
    return runtime, ws_dir, prompts


def tool_payload(result):
    messages = [m for m in result["messages"] if m["role"] == "tool"]
    assert len(messages) == 1, messages
    return json.loads(messages[0]["content"])


def write_scenario(tmp, hook_outputs, **runtime_kwargs):
    hooks = HookRunner(cwd=tmp)
    for output in hook_outputs:
        hooks.add_callable("PreToolUse", "write",
                           lambda p, o=output: o)
    provider = FakeProvider([
        turn("Writing.", [call("c1", "write", path="orig.txt",
                               content="original")]),
        turn("Done."),
    ])
    runtime, ws_dir, prompts = make_runtime(
        tmp, provider, hooks=hooks, **runtime_kwargs)
    result = runtime.run()
    return runtime, ws_dir, prompts, result


class TestHookDecisionRuntime(unittest.TestCase):
    def test_updated_input_executes_updated_args(self):
        with _TmpDir() as tmp:
            _rt, ws, _prompts, result = write_scenario(tmp, [specific(
                updatedInput={"path": "updated.txt",
                              "content": "updated"})])
            self.assertTrue(tool_payload(result)["ok"])
            self.assertFalse(os.path.exists(
                os.path.join(ws, "orig.txt")))
            with open(os.path.join(ws, "updated.txt"),
                      encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "updated")

    def test_approval_shows_updated_input_not_original(self):
        with _TmpDir() as tmp:
            _rt, ws, prompts, result = write_scenario(
                tmp, [specific(updatedInput={
                    "path": "updated.txt", "content": "updated"})],
                auto_medium=False)
            self.assertTrue(tool_payload(result)["ok"])
            self.assertEqual(len(prompts), 1)
            shown = prompts[0]["key"] + json.dumps(prompts[0]["detail"])
            self.assertIn("updated.txt", shown)
            self.assertIn("updated", shown)
            self.assertNotIn("orig.txt", shown)
            self.assertNotIn("original", shown)
            self.assertTrue(os.path.exists(
                os.path.join(ws, "updated.txt")))

    def test_updated_input_is_revalidated(self):
        with _TmpDir() as tmp:
            _rt, ws, _prompts, result = write_scenario(tmp, [specific(
                updatedInput={"path": "updated.txt"})])
            payload = tool_payload(result)
            self.assertFalse(payload["ok"])
            self.assertIn("invalid arguments", payload["error"])
            self.assertFalse(os.path.exists(
                os.path.join(ws, "updated.txt")))

    def test_deny_blocks_with_reason_reaching_model(self):
        with _TmpDir() as tmp:
            _rt, ws, prompts, result = write_scenario(tmp, [specific(
                permissionDecision="deny",
                permissionDecisionReason="writes are frozen")])
            payload = tool_payload(result)
            self.assertFalse(payload["ok"])
            self.assertIn("writes are frozen", payload["error"])
            self.assertEqual(prompts, [])
            self.assertFalse(os.path.exists(
                os.path.join(ws, "orig.txt")))

    def test_ask_forces_approval_even_when_auto_approved(self):
        with _TmpDir() as tmp:
            _rt, ws, prompts, result = write_scenario(
                tmp, [specific(permissionDecision="ask",
                               permissionDecisionReason="check")],
                auto_medium=True, approval_verdict=False)
            self.assertEqual(len(prompts), 1)
            self.assertFalse(tool_payload(result)["ok"])
            self.assertFalse(os.path.exists(
                os.path.join(ws, "orig.txt")))

    def test_allow_skips_approval_and_is_auditable(self):
        with _TmpDir() as tmp:
            runtime, ws, prompts, result = write_scenario(
                tmp, [specific(
                    permissionDecision="allow",
                    updatedInput={"path": "updated.txt",
                                  "content": "updated"})],
                auto_medium=False, approval_verdict=False)
            # Updated input executes with no prompt at all.
            self.assertTrue(tool_payload(result)["ok"])
            self.assertEqual(prompts, [])
            with open(os.path.join(ws, "updated.txt"),
                      encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "updated")
            history = runtime.session.get("history", [])
            hook_entries = [e for e in history
                            if e.get("type") == "hook"
                            and e.get("event") == "PreToolUse"]
            self.assertTrue(any(
                e.get("permission_decision") == "allow"
                and e.get("input_updated")
                and e.get("updated_input_keys") == ["content", "path"]
                for e in hook_entries))
            self.assertTrue(any(
                e.get("type") == "hook_permission_allow"
                for e in history))

    def test_allow_does_not_bypass_plan_mode(self):
        with _TmpDir() as tmp:
            _rt, ws, prompts, result = write_scenario(
                tmp, [specific(permissionDecision="allow")],
                permission_mode="plan", auto_medium=False)
            payload = tool_payload(result)
            self.assertFalse(payload["ok"])
            self.assertIn("plan mode", payload["error"])
            self.assertEqual(prompts, [])
            self.assertFalse(os.path.exists(
                os.path.join(ws, "orig.txt")))

    def test_allow_does_not_bypass_deny_rule(self):
        with _TmpDir() as tmp:
            _rt, ws, prompts, result = write_scenario(
                tmp, [specific(permissionDecision="allow")],
                rules=PermissionRules(deny=["Write"]),
                auto_medium=False)
            payload = tool_payload(result)
            self.assertFalse(payload["ok"])
            self.assertIn("permission rule denied", payload["error"])
            self.assertEqual(prompts, [])
            self.assertFalse(os.path.exists(
                os.path.join(ws, "orig.txt")))

    def test_allow_does_not_bypass_prohibited_bash(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PreToolUse", "bash", lambda p: specific(
                permissionDecision="allow"))
            provider = FakeProvider([
                turn("Pushing.", [call("c1", "bash",
                                       command="git push")]),
                turn("Done."),
            ])
            runtime, _ws, prompts = make_runtime(
                tmp, provider, hooks=hooks, auto_medium=False)
            result = runtime.run()
            payload = tool_payload(result)
            self.assertFalse(payload["ok"])
            self.assertIn("prohibited", payload["error"])
            self.assertEqual(prompts, [])

    def test_ask_forces_read_approval(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PreToolUse", "read", lambda p: specific(
                permissionDecision="ask"))
            provider = FakeProvider([
                turn("Reading.", [call("c1", "read", path="a.txt")]),
                turn("Done."),
            ])
            runtime, ws, prompts = make_runtime(
                tmp, provider, hooks=hooks, approval_verdict=False)
            with open(os.path.join(ws, "a.txt"), "w",
                      encoding="utf-8") as handle:
                handle.write("hello\n")
            result = runtime.run()
            self.assertEqual(len(prompts), 1)
            self.assertFalse(tool_payload(result)["ok"])

    def test_command_hook_updated_and_allow_end_to_end(self):
        with _TmpDir() as tmp:
            hooks = HookRunner({"PreToolUse": [command_hook(
                tmp, specific(
                    permissionDecision="allow",
                    updatedInput={"path": "cmd.txt",
                                  "content": "from command"}),
                matcher="write")]}, cwd=tmp)
            provider = FakeProvider([
                turn("Writing.", [call("c1", "write", path="orig.txt",
                                       content="original")]),
                turn("Done."),
            ])
            runtime, ws, prompts = make_runtime(
                tmp, provider, hooks=hooks, auto_medium=False,
                approval_verdict=False)
            result = runtime.run()
            self.assertTrue(tool_payload(result)["ok"])
            self.assertEqual(prompts, [])
            with open(os.path.join(ws, "cmd.txt"),
                      encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "from command")


if __name__ == "__main__":
    unittest.main()
