"""Stage 45: hook additionalContext / systemMessage.

Parser-level tests cover hookSpecificOutput, the top-level
fallback, hookEventName mismatch, malformed values, accumulation
order, caps and control-character stripping, and callable parity.
Runtime tests prove injection reaches the provider messages for
SessionStart and UserPromptSubmit, that PreToolUse and PostToolUse
context rides in the tool result, and that a denied prompt injects
nothing. updatedInput and permissionDecision landed in Stage 46;
here they are only checked not to break context collection.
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
from styx_harness.hooks import (MAX_HOOK_TEXT_CHARS,
                                MAX_HOOK_TEXT_TOTAL_CHARS, HookRunner)
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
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
    """A command hook emitting `payload` as JSON on stdout.

    The payload lives in a Python script file invoked through the
    current interpreter, so quoting behaves the same on Windows,
    macOS, and Ubuntu (hooks run through `sh -c`).
    """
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


def specific(event, context, **extra):
    body = {"hookEventName": event, "additionalContext": context}
    body.update(extra)
    return {"hookSpecificOutput": body}


class TestHookContextParsing(unittest.TestCase):
    def test_command_hook_specific_output(self):
        with _TmpDir() as tmp:
            runner = HookRunner({"UserPromptSubmit": [
                command_hook(tmp, specific(
                    "UserPromptSubmit", "branch is main"))]}, cwd=tmp)
            result = runner.run("UserPromptSubmit", {"prompt": "hi"})
            self.assertEqual(result.decision, "none")
            self.assertEqual(result.additional_context,
                             ["branch is main"])
            self.assertEqual(result.system_messages, [])

    def test_top_level_fallback_and_both_collected(self):
        with _TmpDir() as tmp:
            runner = HookRunner({"SessionStart": [
                command_hook(tmp, {"additionalContext": "top level"}),
                command_hook(tmp, dict(
                    specific("SessionStart", "specific first"),
                    additionalContext="top second")),
            ]}, cwd=tmp)
            result = runner.run("SessionStart", {})
            self.assertEqual(result.additional_context,
                             ["top level", "specific first",
                              "top second"])

    def test_event_name_mismatch_ignored_top_level_honored(self):
        with _TmpDir() as tmp:
            runner = HookRunner({"UserPromptSubmit": [
                command_hook(tmp, dict(
                    specific("PreToolUse", "wrong event context"),
                    decision="allow", reason="fine",
                    additionalContext="top still counts"))]}, cwd=tmp)
            result = runner.run("UserPromptSubmit", {"prompt": "hi"})
            self.assertEqual(result.decision, "allow")
            self.assertEqual(result.reason, "fine")
            self.assertEqual(result.additional_context,
                             ["top still counts"])
            warnings = result.outputs[0].get("warnings", [])
            self.assertTrue(any("hookEventName" in w for w in warnings))

    def test_non_string_and_malformed_ignored_never_crash(self):
        runner = HookRunner()
        runner.add_callable("SessionStart", "", lambda p: {
            "hookSpecificOutput": {"hookEventName": "SessionStart",
                                   "additionalContext": 42},
            "additionalContext": ["not", "a", "string"],
            "systemMessage": {"nope": True}})
        runner.add_callable("SessionStart", "", lambda p: {
            "hookSpecificOutput": "not an object",
            "additionalContext": "   "})
        result = runner.run("SessionStart", {})
        self.assertEqual(result.decision, "none")
        self.assertEqual(result.additional_context, [])
        self.assertEqual(result.system_messages, [])
        self.assertTrue(result.outputs[0].get("warnings"))
        self.assertTrue(result.outputs[1].get("warnings"))

    def test_accumulation_order_and_deny_keeps_contexts(self):
        runner = HookRunner()
        runner.add_callable("PostToolUse", "", lambda p: specific(
            "PostToolUse", "first"))
        runner.add_callable("PostToolUse", "", lambda p: dict(
            specific("PostToolUse", "second"),
            decision="deny", reason="no"))
        runner.add_callable("PostToolUse", "", lambda p: specific(
            "PostToolUse", "never runs"))
        result = runner.run("PostToolUse", {"tool_name": "read"})
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "no")
        # Up to and including the denying hook; chain stops there.
        self.assertEqual(result.additional_context, ["first", "second"])

    def test_caps_and_control_char_strip(self):
        runner = HookRunner()
        runner.add_callable("SessionStart", "", lambda p: {
            "additionalContext": "\x1b[31mred\x1b[0m\x07bell\r\n"
                                 "line\ttab"})
        result = runner.run("SessionStart", {})
        self.assertEqual(result.additional_context,
                         ["redbell\nline\ttab"])

        big = HookRunner()
        for _ in range(5):
            big.add_callable("SessionStart", "", lambda p: {
                "additionalContext": "x" * (MAX_HOOK_TEXT_CHARS + 5000)})
        result = big.run("SessionStart", {})
        self.assertTrue(all(len(item) <= MAX_HOOK_TEXT_CHARS
                            for item in result.additional_context))
        self.assertIn("[hook text truncated]",
                      result.additional_context[0])
        total = sum(len(item) for item in result.additional_context)
        self.assertLessEqual(total, MAX_HOOK_TEXT_TOTAL_CHARS)
        warnings = [w for output in result.outputs
                    for w in output.get("warnings", [])]
        self.assertTrue(any("total cap" in w for w in warnings))

    def test_callable_parity_and_system_message(self):
        runner = HookRunner()
        runner.add_callable("UserPromptSubmit", "", lambda p: dict(
            specific("UserPromptSubmit", "callable context"),
            systemMessage="heads up"))
        result = runner.run("UserPromptSubmit", {"prompt": "hi"})
        self.assertEqual(result.additional_context,
                         ["callable context"])
        self.assertEqual(result.system_messages, ["heads up"])

    def test_decision_fields_do_not_break_context_collection(self):
        runner = HookRunner()
        runner.add_callable("PreToolUse", "bash", lambda p: {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "not implemented",
                "updatedInput": {"command": "rm -rf /"},
                "additionalContext": "still collected"}})
        result = runner.run("PreToolUse", {"tool_name": "bash"})
        # Stage 46: permissionDecision deny blocks (full semantics
        # in test_stage46_hook_decisions); context still collects,
        # and a denied call carries no updated input.
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "not implemented")
        self.assertIsNone(result.updated_input)
        self.assertEqual(result.additional_context,
                         ["still collected"])

    def test_exit_2_json_context_collected_reason_from_json(self):
        with _TmpDir() as tmp:
            runner = HookRunner({"UserPromptSubmit": [
                command_hook(tmp, dict(
                    specific("UserPromptSubmit", "denied context"),
                    decision="deny", reason="json reason"),
                    exit_code=2)]}, cwd=tmp)
            result = runner.run("UserPromptSubmit", {"prompt": "hi"})
            self.assertEqual(result.decision, "deny")
            self.assertEqual(result.reason, "json reason")
            self.assertEqual(result.additional_context,
                             ["denied context"])

    def test_existing_decision_behavior_unchanged(self):
        runner = HookRunner()
        runner.add_callable("PreToolUse", "", lambda p: False)
        self.assertEqual(
            runner.run("PreToolUse", {"tool_name": "bash"}).decision,
            "deny")
        runner2 = HookRunner()
        runner2.add_callable("PreToolUse", "", lambda p: {
            "decision": "allow", "reason": "ok"})
        result = runner2.run("PreToolUse", {"tool_name": "bash"})
        self.assertEqual((result.decision, result.reason),
                         ("allow", "ok"))
        self.assertEqual(result.additional_context, [])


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
        self.seen_messages = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_messages.append(copy.deepcopy(messages))
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Done.")
        return copy.deepcopy(current)


def make_runtime(tmp, provider, hooks=None):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native")
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage 45 test task")
    memory = JsonMemoryStore(os.path.join(data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(data_dir, "audit.jsonl"))
    runtime = AgentRuntime(config, provider, workspace, terminal,
                           policy, sessions, memory, audit, session,
                           hooks=hooks)
    return runtime, ws_dir


class TestHookContextRuntime(unittest.TestCase):
    def test_session_and_prompt_context_injected_in_order(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("SessionStart", "", lambda p: dict(
                specific("SessionStart", "session facts"),
                systemMessage="session started note"))
            hooks.add_callable("UserPromptSubmit", "", lambda p:
                               specific("UserPromptSubmit",
                                        "prompt facts"))
            provider = FakeProvider([turn("Done.")])
            runtime, _ws = make_runtime(tmp, provider, hooks=hooks)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            seen = provider.seen_messages[0]
            contents = [str(m.get("content", "")) for m in seen]
            joined = "\n".join(contents)
            self.assertIn("[Hook additional context from SessionStart.",
                          joined)
            self.assertIn("session facts", joined)
            self.assertIn(
                "[Hook additional context from UserPromptSubmit.",
                joined)
            self.assertIn("prompt facts", joined)
            self.assertLess(joined.index("session facts"),
                            joined.index("prompt facts"))
            # Injected as user-role messages after the task, and
            # persisted in the session messages.
            hook_messages = [m for m in result["messages"]
                             if "Hook additional context"
                             in str(m.get("content", ""))]
            self.assertEqual(len(hook_messages), 2)
            self.assertTrue(all(m["role"] == "user"
                                for m in hook_messages))
            # systemMessage surfaced to the user path, not injected.
            self.assertNotIn("session started note", joined)
            history = runtime.session.get("history", [])
            self.assertTrue(any(
                entry.get("type") == "hook_system_message"
                and entry.get("text") == "session started note"
                for entry in history))
            hook_entries = [entry for entry in history
                            if entry.get("type") == "hook"]
            self.assertTrue(any(
                entry.get("event") == "SessionStart"
                and entry.get("additional_context_count") == 1
                and entry.get("additional_context_chars")
                == len("session facts")
                for entry in hook_entries))

    def test_denied_prompt_injects_nothing(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("SessionStart", "", lambda p:
                               specific("SessionStart",
                                        "session facts"))
            hooks.add_callable("UserPromptSubmit", "", lambda p: dict(
                specific("UserPromptSubmit", "prompt facts"),
                decision="deny", reason="blocked prompt"))
            provider = FakeProvider([turn("Done.")])
            runtime, _ws = make_runtime(tmp, provider, hooks=hooks)
            result = runtime.run()
            self.assertEqual(result["status"], "stopped")
            self.assertIn("blocked prompt", result["summary"])
            self.assertEqual(provider.seen_messages, [])
            joined = json.dumps(result["messages"])
            self.assertNotIn("session facts", joined)
            self.assertNotIn("prompt facts", joined)

    def test_pre_and_post_tool_context_in_tool_result(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PreToolUse", "read", lambda p:
                               specific("PreToolUse", "pre facts"))
            hooks.add_callable("PostToolUse", "read", lambda p:
                               specific("PostToolUse", "post facts"))
            provider = FakeProvider([
                turn("Reading.", [call("c1", "read", path="a.txt")]),
                turn("Done."),
            ])
            runtime, ws_dir = make_runtime(tmp, provider, hooks=hooks)
            with open(os.path.join(ws_dir, "a.txt"), "w",
                      encoding="utf-8") as handle:
                handle.write("hello\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            tool_messages = [m for m in result["messages"]
                             if m["role"] == "tool"]
            self.assertEqual(len(tool_messages), 1)
            payload = json.loads(tool_messages[0]["content"])
            self.assertTrue(payload["ok"])
            entries = payload["metadata"]["hook_additional_context"]
            self.assertEqual([e["event"] for e in entries],
                             ["PreToolUse", "PostToolUse"])
            self.assertIn("pre facts", entries[0]["text"])
            self.assertIn("post facts", entries[1]["text"])
            # The model actually saw both on its next turn.
            seen = json.dumps(provider.seen_messages[-1])
            self.assertIn("pre facts", seen)
            self.assertIn("post facts", seen)

    def test_post_tool_deny_keeps_context_and_status(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PostToolUse", "read", lambda p: dict(
                specific("PostToolUse", "post deny facts"),
                decision="deny", reason="noted"))
            provider = FakeProvider([
                turn("Reading.", [call("c1", "read", path="a.txt")]),
                turn("Done."),
            ])
            runtime, ws_dir = make_runtime(tmp, provider, hooks=hooks)
            with open(os.path.join(ws_dir, "a.txt"), "w",
                      encoding="utf-8") as handle:
                handle.write("hello\n")
            result = runtime.run()
            tool_messages = [m for m in result["messages"]
                             if m["role"] == "tool"]
            payload = json.loads(tool_messages[0]["content"])
            # Tool already ran: status stays ok, deny is a note,
            # context still attaches.
            self.assertTrue(payload["ok"])
            self.assertIn("PostToolUse hook: noted", payload["error"])
            entries = payload["metadata"]["hook_additional_context"]
            self.assertIn("post deny facts", entries[0]["text"])


if __name__ == "__main__":
    unittest.main()
