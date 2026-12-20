"""Stage 47: PreCompact/PostCompact/SubagentStart/SubagentStop hooks.

Matchers: compaction trigger (manual/auto) and subagent profile
name. A PreCompact deny blocks that compaction; PostCompact deny
is recorded but cannot undo it. A SubagentStart deny prevents the
child starting; its additionalContext joins the child's
instructions. A SubagentStop deny sends the reason back to the
child as a continuation, at most twice; final additionalContext
is appended to the summary the parent reads.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.context_engine import ContextEngine
from styx_harness.hooks import EVENTS, HookRunner
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.plugins import HOOK_EVENTS, validate_manifest
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


class _TmpDir:
    def __enter__(self):
        self.path = tempfile.mkdtemp()
        return self.path

    def __exit__(self, *exc):
        shutil.rmtree(self.path, ignore_errors=True)
        return False


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(text="", calls=None):
    return AssistantTurn(
        text=text, tool_calls=list(calls or []), usage=Usage(),
        finish_reason="tool_calls" if calls else "stop", model="fake")


class HandlerProvider:
    name = "fake"

    def __init__(self, handler):
        self.handler = handler
        self.seen = []
        self.lock = threading.Lock()

    def complete(self, messages, tools=None, on_text_delta=None):
        with self.lock:
            self.seen.append(copy.deepcopy(messages))
        return self.handler(messages, tools or [])


def is_child(messages):
    return any("Delegation contract" in str(m.get("content", ""))
               for m in messages if m.get("role") == "system")


def make_runtime(tmp, provider, hooks=None, context=False,
                 window=0):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake", model="fake",
                        context_window_tokens=window)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage 47 test task")
    engine = None
    if context:
        engine = ContextEngine(ws_dir, data_dir, trusted=False, window_tokens=window)
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        hooks=hooks, context_engine=engine)
    runtime.approval_callback = lambda *a, **k: True
    return runtime


def long_messages(turns=12):
    messages = [{"role": "system", "content": "tier one"}]
    for index in range(turns):
        messages.append({"role": "user",
                         "content": "request %d" % index})
        messages.append({"role": "assistant", "content": "",
                         "tool_calls": [{
                             "id": "c%d" % index, "type": "function",
                             "function": {"name": "read",
                                          "arguments": "{}"}}]})
        messages.append({"role": "tool",
                         "tool_call_id": "c%d" % index,
                         "name": "read",
                         "content": '{"ok": true, "data": "%s"}'
                                    % ("x" * 2000)})
        messages.append({"role": "assistant",
                         "content": "conclusion %d" % index})
    return messages


class TestEventRegistration(unittest.TestCase):
    def test_events_registered_everywhere(self):
        for event in ("PreCompact", "PostCompact",
                      "SubagentStart", "SubagentStop"):
            self.assertIn(event, EVENTS)
            self.assertIn(event, HOOK_EVENTS)
        manifest = validate_manifest({
            "name": "p", "capabilities": ["hooks"],
            "hooks": [{"event": "PreCompact", "matcher": "auto",
                       "command": "true"}]})
        self.assertEqual(manifest["hooks"][0]["event"], "PreCompact")

    def test_matcher_value_routing_not_in_payload(self):
        seen = []
        runner = HookRunner()
        runner.add_callable(
            "PreCompact", "manual",
            lambda p: seen.append(copy.deepcopy(p)) or {})
        result = runner.run("PreCompact", {
            "matcher_value": "auto", "trigger": "auto"})
        self.assertEqual(result.outputs, [])
        runner.run("PreCompact", {
            "matcher_value": "manual", "trigger": "manual"})
        self.assertEqual(len(seen), 1)
        self.assertNotIn("matcher_value", seen[0])
        self.assertEqual(seen[0]["trigger"], "manual")


class TestCompactionHooks(unittest.TestCase):
    def runtime_with(self, tmp, hooks):
        provider = HandlerProvider(lambda m, t: turn("Done."))
        return make_runtime(tmp, provider, hooks=hooks,
                            context=True, window=4000)

    def test_precompact_deny_blocks_and_records(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PreCompact", "manual", lambda p: {
                "decision": "deny", "reason": "keep everything"})
            runtime = self.runtime_with(tmp, hooks)
            messages = long_messages()
            out = runtime._maybe_compact(messages, force=True)
            self.assertIs(out, messages)
            self.assertEqual(runtime.compactions, [])

    def test_no_hook_when_below_threshold(self):
        with _TmpDir() as tmp:
            fired = []
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable(
                "PreCompact", "",
                lambda p: fired.append(p) or {})
            runtime = self.runtime_with(tmp, hooks)
            runtime._maybe_compact(
                [{"role": "user", "content": "hi"}])
            self.assertEqual(fired, [])

    def test_context_survives_and_postcompact_sees_report(self):
        with _TmpDir() as tmp:
            seen = []
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PreCompact", "", lambda p: {
                "hookSpecificOutput": {
                    "hookEventName": "PreCompact",
                    "additionalContext": "remember the freeze"}})
            hooks.add_callable(
                "PostCompact", "manual",
                lambda p: seen.append(copy.deepcopy(p)) or {
                    "additionalContext": "post note"})
            runtime = self.runtime_with(tmp, hooks)
            out = runtime._maybe_compact(long_messages(), force=True)
            self.assertEqual(len(runtime.compactions), 1)
            text = "\n".join(str(m.get("content", "")) for m in out)
            self.assertIn("remember the freeze", text)
            self.assertIn("post note", text)
            self.assertIn("Hook additional context from PreCompact",
                          text)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0]["trigger"], "manual")
            self.assertIn("tokens_before", seen[0])
            self.assertLess(seen[0]["tokens_after"],
                            seen[0]["tokens_before"])

    def test_postcompact_deny_cannot_undo(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PostCompact", "", lambda p: {
                "decision": "deny", "reason": "too late",
                "additionalContext": "must not inject"})
            runtime = self.runtime_with(tmp, hooks)
            out = runtime._maybe_compact(long_messages(), force=True)
            self.assertEqual(len(runtime.compactions), 1)
            text = "\n".join(str(m.get("content", "")) for m in out)
            self.assertNotIn("must not inject", text)


def delegate_scenario(tmp, hooks, child_replies):
    """Parent delegates once; child answers from child_replies."""
    state = {"child": 0}

    def handler(messages, tools):
        if is_child(messages):
            index = min(state["child"], len(child_replies) - 1)
            state["child"] += 1
            return turn(child_replies[index])
        if any(m.get("role") == "tool" for m in messages):
            return turn("Parent done.")
        return turn("", [call("d1", "delegate", profile="explore",
                              objective="look around")])

    provider = HandlerProvider(handler)
    runtime = make_runtime(tmp, provider, hooks=hooks)
    result = runtime.run()
    payloads = [json.loads(m["content"]) for m in result["messages"]
                if m.get("role") == "tool"]
    return runtime, provider, payloads, state


class TestSubagentHooks(unittest.TestCase):
    def test_start_deny_prevents_child(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("SubagentStart", "explore", lambda p: {
                "decision": "deny", "reason": "no exploring today"})
            _rt, provider, payloads, state = delegate_scenario(
                tmp, hooks, ["child answer"])
            self.assertEqual(state["child"], 0)
            self.assertFalse(payloads[0]["ok"])
            self.assertIn("no exploring today", payloads[0]["error"])

    def test_start_context_reaches_child_instructions(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("SubagentStart", "", lambda p: {
                "additionalContext": "prefer the north wing"})
            _rt, provider, payloads, _state = delegate_scenario(
                tmp, hooks, ["child answer"])
            self.assertTrue(payloads[0]["ok"])
            child_system = "\n".join(
                str(m.get("content", ""))
                for seen in provider.seen if is_child(seen)
                for m in seen if m.get("role") == "system")
            self.assertIn("prefer the north wing", child_system)
            self.assertIn("Hook additional context from "
                          "SubagentStart", child_system)

    def test_stop_deny_sends_child_back_once(self):
        with _TmpDir() as tmp:
            calls = []
            hooks = HookRunner(cwd=tmp)

            def stop(payload):
                calls.append(copy.deepcopy(payload))
                if not payload["stop_hook_active"]:
                    return {"decision": "block",
                            "reason": "cite your evidence"}
                return {"additionalContext": "stop note"}

            hooks.add_callable("SubagentStop", "explore", stop)
            _rt, _provider, payloads, state = delegate_scenario(
                tmp, hooks, ["first answer", "second with evidence"])
            self.assertEqual(state["child"], 2)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["summary"], "first answer")
            self.assertTrue(payloads[0]["ok"])
            summary = payloads[0]["data"]["summary"]
            self.assertIn("second with evidence", summary)
            self.assertIn("stop note", summary)

    def test_stop_deny_bounded_at_two_continuations(self):
        with _TmpDir() as tmp:
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("SubagentStop", "", lambda p: {
                "decision": "deny", "reason": "never done"})
            _rt, _provider, payloads, state = delegate_scenario(
                tmp, hooks, ["answer"])
            # Initial run + 2 continuations, then accepted.
            self.assertEqual(state["child"], 3)
            self.assertTrue(payloads[0]["ok"])


if __name__ == "__main__":
    unittest.main()
