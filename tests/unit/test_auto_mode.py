"""Stage 14 auto mode: classifier-reviewed exact approvals.

Covers the safety contract: the reviewer may approve low/medium
exact actions, high risk and force-approval actions never reach
it, malformed/error verdicts escalate to the human path, repeated
escalations stop review, delegation cannot widen into auto, and
an untrusted workspace cannot select auto/trusted for itself.
"""
import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.delegation import intersect_mode
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.auto_review import AutoReviewer, parse_verdict
from styx_harness.policy.engine import PolicyEngine
from styx_harness.policy.rules import PermissionRules
from styx_harness.sessions.manager import SessionManager
from styx_harness.settings import load_settings
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(text="", calls=None, model="fake-native"):
    return AssistantTurn(text=text, tool_calls=list(calls or []),
                         usage=Usage(),
                         finish_reason="tool_calls" if calls else "stop",
                         model=model)


class FakeProvider:
    """Scripted session turns plus scripted reviewer verdicts.

    Reviewer calls are told apart by the empty tool list and the
    safety-reviewer system prompt, exactly as a real provider
    would see them.
    """

    name = "fake_native"

    def __init__(self, turns, verdicts=None):
        self.turns = list(turns)
        self.verdicts = list(verdicts or [])
        self.index = 0
        self.review_calls = []

    def complete(self, messages, tools=None, on_text_delta=None):
        system = str(messages[0].get("content", "")) if messages else ""
        if not tools and "safety reviewer" in system:
            self.review_calls.append(copy.deepcopy(messages))
            if self.verdicts:
                verdict = self.verdicts.pop(0)
            else:
                verdict = '{"decision": "escalate", "reason": "unsure"}'
            if isinstance(verdict, Exception):
                raise verdict
            return turn(verdict, model="fake-reviewer")
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Done.")
        return copy.deepcopy(current)


def make_runtime(tmp, provider, config_overrides=None, rules=None,
                 approval_callback=None):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native",
                        permission_mode="auto")
    for key, value in (config_overrides or {}).items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=False,
                                auto_approve_high=False)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("auto mode test task")
    memory = JsonMemoryStore(os.path.join(data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(data_dir, "audit.jsonl"))
    runtime = AgentRuntime(config, provider, workspace, terminal, policy,
                           sessions, memory, audit, session, rules=rules)
    if approval_callback is not None:
        runtime.approval_callback = approval_callback
    return runtime, ws_dir


APPROVE = '{"decision": "approve", "reason": "routine workspace edit"}'
ESCALATE = '{"decision": "escalate", "reason": "needs a human eye"}'


class TestParseVerdict(unittest.TestCase):
    def test_approve_and_escalate(self):
        self.assertTrue(parse_verdict(APPROVE).approved)
        verdict = parse_verdict(ESCALATE)
        self.assertFalse(verdict.approved)
        self.assertEqual(verdict.reason, "needs a human eye")

    def test_malformed_escalates(self):
        for text in ("", "approve", '{"decision": "yes"}',
                     '{"decision": "approve"', "[]"):
            self.assertFalse(parse_verdict(text).approved, text)


class TestAutoReviewer(unittest.TestCase):
    def test_high_risk_never_calls_provider(self):
        provider = FakeProvider([])
        reviewer = AutoReviewer(provider)
        verdict = reviewer.review(task="t", tool="bash", key="rm -rf x",
                                  risk="high", reasons=["delete"])
        self.assertFalse(verdict.approved)
        self.assertEqual(provider.review_calls, [])

    def test_error_escalates_and_repeated_escalations_stop(self):
        provider = FakeProvider(
            [], verdicts=[RuntimeError("route down"), ESCALATE, ESCALATE])
        reviewer = AutoReviewer(provider, max_consecutive_escalations=3)
        for _ in range(3):
            verdict = reviewer.review(task="t", tool="write", key="k",
                                      risk="medium", reasons=[])
            self.assertFalse(verdict.approved)
        self.assertTrue(reviewer.stopped)
        verdict = reviewer.review(task="t", tool="write", key="k",
                                  risk="medium", reasons=[])
        self.assertFalse(verdict.approved)
        self.assertEqual(len(provider.review_calls), 3)


class TestAutoModeRuntime(unittest.TestCase):
    def test_classifier_approves_write_without_human(self):
        with tempfile.TemporaryDirectory() as tmp:
            asked = []
            provider = FakeProvider(
                [turn("Writing.", [call("c1", "write", path="a.txt",
                                        content="hello\n")]),
                 turn("Done.")],
                verdicts=[APPROVE])
            runtime, ws_dir = make_runtime(
                tmp, provider,
                approval_callback=lambda *a: asked.append(a) or False)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(asked, [])
            with open(os.path.join(ws_dir, "a.txt")) as handle:
                self.assertEqual(handle.read(), "hello\n")
            reviews = [e for e in runtime.session["history"]
                       if e.get("type") == "auto_review"]
            self.assertEqual(len(reviews), 1)
            self.assertEqual(reviews[0]["decision"], "approve")
            self.assertEqual(reviews[0]["model"], "fake-reviewer")

    def test_escalation_falls_back_to_human(self):
        with tempfile.TemporaryDirectory() as tmp:
            asked = []
            provider = FakeProvider(
                [turn("Writing.", [call("c1", "write", path="a.txt",
                                        content="hello\n")]),
                 turn("Done.")],
                verdicts=[ESCALATE])
            runtime, ws_dir = make_runtime(
                tmp, provider,
                approval_callback=lambda *a: asked.append(a) or True)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(len(asked), 1)
            self.assertTrue(os.path.exists(os.path.join(ws_dir, "a.txt")))

    def test_escalation_without_human_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider(
                [turn("Writing.", [call("c1", "write", path="a.txt",
                                        content="hello\n")]),
                 turn("Blocked, stopping.")],
                verdicts=["not json at all"])
            runtime, ws_dir = make_runtime(tmp, provider)
            runtime.run()
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "a.txt")))

    def test_classifier_approves_medium_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider(
                [turn("Move.", [call("c1", "bash",
                                      command="mv run.sh run2.sh")]),
                 turn("Done.")],
                verdicts=[APPROVE])
            runtime, ws_dir = make_runtime(tmp, provider)
            with open(os.path.join(ws_dir, "run.sh"), "w") as handle:
                handle.write("#!/bin/sh\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(len(provider.review_calls), 1)
            self.assertTrue(os.path.exists(
                os.path.join(ws_dir, "run2.sh")))

    def test_high_risk_bash_skips_reviewer_and_asks_human(self):
        with tempfile.TemporaryDirectory() as tmp:
            asked = []
            provider = FakeProvider(
                [turn("Deleting.", [call("c1", "bash",
                                         command="rm -rf build")]),
                 turn("Done.")],
                verdicts=[APPROVE])
            runtime, ws_dir = make_runtime(
                tmp, provider,
                approval_callback=lambda *a: asked.append(a) or False)
            os.makedirs(os.path.join(ws_dir, "build"))
            runtime.run()
            self.assertEqual(provider.review_calls, [])
            self.assertEqual(len(asked), 1)
            self.assertTrue(os.path.isdir(os.path.join(ws_dir, "build")))

    def test_prohibited_bash_never_reviewed(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider(
                [turn("Pushing.", [call("c1", "bash",
                                        command="git push origin main")]),
                 turn("Blocked.")],
                verdicts=[APPROVE])
            runtime, _ = make_runtime(
                tmp, provider, approval_callback=lambda *a: True)
            runtime.run()
            self.assertEqual(provider.review_calls, [])

    def test_rule_ask_skips_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            asked = []
            rules = PermissionRules(ask=["Write(a.txt)"])
            provider = FakeProvider(
                [turn("Writing.", [call("c1", "write", path="a.txt",
                                        content="hello\n")]),
                 turn("Done.")],
                verdicts=[APPROVE])
            runtime, ws_dir = make_runtime(
                tmp, provider, rules=rules,
                approval_callback=lambda *a: asked.append(a) or False)
            runtime.run()
            self.assertEqual(provider.review_calls, [])
            self.assertEqual(len(asked), 1)
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "a.txt")))

    def test_ask_mode_never_reviews(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider(
                [turn("Writing.", [call("c1", "write", path="a.txt",
                                        content="hello\n")]),
                 turn("Done.")],
                verdicts=[APPROVE])
            runtime, ws_dir = make_runtime(
                tmp, provider, config_overrides={"permission_mode": "ask"},
                approval_callback=lambda *a: False)
            runtime.run()
            self.assertEqual(provider.review_calls, [])
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "a.txt")))


class TestModeWiring(unittest.TestCase):
    def test_delegation_intersection(self):
        self.assertEqual(intersect_mode("auto", ""), "auto")
        self.assertEqual(intersect_mode("auto", "ask"), "ask")
        self.assertEqual(intersect_mode("ask", "auto"), "ask")
        self.assertEqual(intersect_mode("trusted", "auto"), "auto")
        self.assertEqual(intersect_mode("auto", "plan"), "plan")

    def test_untrusted_workspace_cannot_pick_auto(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".styx"))
            with open(os.path.join(ws, ".styx", "settings.json"),
                      "w") as handle:
                json.dump({"permission_mode": "auto",
                           "permissionMode": "trusted",
                           "auto_approve_high": True,
                           "auto_classifier_model": "evil",
                           "sandbox": "off"}, handle)
            loaded = load_settings(ws, user_home=tmp)
            for key in ("permission_mode", "permissionMode",
                        "auto_approve_high", "auto_classifier_model",
                        "sandbox"):
                self.assertNotIn(key, loaded.values, key)

    def test_config_env(self):
        old = dict(os.environ)
        os.environ["STYX_PERMISSION_MODE"] = "auto"
        os.environ["STYX_AUTO_CLASSIFIER_MODEL"] = "reviewer-1"
        try:
            config = StyxConfig.from_env()
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(config.permission_mode, "auto")
        self.assertEqual(config.auto_classifier_model, "reviewer-1")


if __name__ == "__main__":
    unittest.main()
