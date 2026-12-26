"""Stage 0 native runtime tests with a fake native provider."""
import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.events.store import EventStore
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.files import EditTool
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(text="", calls=None, usage=None):
    return AssistantTurn(
        text=text,
        tool_calls=list(calls or []),
        usage=usage or Usage(),
        finish_reason="tool_calls" if calls else "stop",
        model="fake-native",
    )


class FakeNativeProvider:
    name = "fake_native"

    def __init__(self, turns):
        self.turns = list(turns)
        self.index = 0
        self.seen_messages = []
        self.seen_tools = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_messages.append(copy.deepcopy(messages))
        self.seen_tools.append(copy.deepcopy(tools or []))
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Fake provider done.")
        if on_text_delta is not None and current.text:
            on_text_delta(current.text)
        return copy.deepcopy(current)


def make_runtime(tmpdir, provider, config_overrides=None, approval_overrides=None):
    ws_dir = os.path.join(tmpdir, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmpdir, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native")
    for key, value in (config_overrides or {}).items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0, max_output_chars=20000)
    approvals = ApprovalManager(**(approval_overrides or {"auto_approve_low": True}))
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage 0 test task")
    memory = JsonMemoryStore(os.path.join(data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(data_dir, "audit.jsonl"))
    runtime = AgentRuntime(config, provider, workspace, terminal, policy,
                           sessions, memory, audit, session)
    return runtime, ws_dir, data_dir, session


def write_file(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def read_file(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


class TestStage0Runtime(unittest.TestCase):
    def test_parallel_read_batch_preserves_model_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("Reading.", [
                    call("c3", "read", path="c.txt"),
                    call("c1", "read", path="a.txt"),
                    call("c2", "glob", pattern="*.txt"),
                    call("c4", "grep", pattern="beta"),
                ]),
                turn("All read."),
            ])
            runtime, ws_dir, _data, _session = make_runtime(tmp, provider)
            write_file(os.path.join(ws_dir, "a.txt"), "alpha\n")
            write_file(os.path.join(ws_dir, "b.txt"), "beta\n")
            write_file(os.path.join(ws_dir, "c.txt"), "gamma\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(result["summary"], "All read.")
            self.assertEqual(result["tool_calls"], 4)
            tool_messages = [m for m in result["messages"] if m["role"] == "tool"]
            self.assertEqual([m["tool_call_id"] for m in tool_messages],
                             ["c3", "c1", "c2", "c4"])
            self.assertEqual([m["name"] for m in tool_messages],
                             ["read", "read", "glob", "grep"])
            first = json.loads(tool_messages[0]["content"])
            self.assertEqual(first["data"]["path"], "c.txt")
            schema_names = {t["function"]["name"] for t in provider.seen_tools[0]}
            self.assertEqual(schema_names,
                             {"read", "edit", "write", "glob", "grep",
                              "bash", "lsp", "web_fetch", "web_search",
                              "browser", "process",
                              "todo", "goal", "artifact", "notify",
                              "connector", "team", "cron", "ask_user", "advisor",
                              "delegate", "code", "workflow",
                              "speak", "transcribe"})

    def test_multi_file_edit_and_write_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("", [
                    call("r1", "read", path="a.txt"),
                    call("r2", "read", path="sub/b.txt"),
                ]),
                turn("", [
                    call("e1", "edit", path="a.txt",
                         old_text="one", new_text="ONE"),
                    call("w1", "write", path="new/c.txt", content="created\n"),
                    call("e2", "edit", path="sub/b.txt",
                         old_text="two", new_text="TWO"),
                ]),
                turn("Edited both files and created a third."),
            ])
            runtime, ws_dir, _data, session = make_runtime(
                tmp, provider,
                approval_overrides={"auto_approve_low": True,
                                    "auto_approve_medium": True})
            write_file(os.path.join(ws_dir, "a.txt"), "one\n")
            write_file(os.path.join(ws_dir, "sub", "b.txt"), "two\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(read_file(os.path.join(ws_dir, "a.txt")), "ONE\n")
            self.assertEqual(read_file(os.path.join(ws_dir, "sub", "b.txt")), "TWO\n")
            self.assertEqual(read_file(os.path.join(ws_dir, "new", "c.txt")), "created\n")
            file_tools = [e["tool"] for e in session["history"]
                          if e.get("type") == "file_tool"]
            self.assertEqual(file_tools, ["read", "read", "edit", "write", "edit"])

    def test_exact_bash_approval_blocks_then_approves(self):
        with tempfile.TemporaryDirectory() as tmp:
            py = "python" if os.name == "nt" else "python3"
            command = ("%s -c \"open('hello.txt','w')"
                       ".write('Goodbye\\n')\"" % py)
            provider = FakeNativeProvider([
                turn("", [call("b1", "bash", command=command)]),
                turn("", [call("b2", "bash", command=command)]),
                turn("Done after approval."),
            ])
            runtime, ws_dir, _data, session = make_runtime(tmp, provider)
            write_file(os.path.join(ws_dir, "hello.txt"), "Hello\n")
            seen = []
            verdicts = [False, True]

            def approve(key, cwd, risk, reasons):
                seen.append((key, risk, list(reasons),
                             read_file(os.path.join(ws_dir, "hello.txt"))))
                return verdicts.pop(0)

            runtime.approval_callback = approve
            result = runtime.run()
            self.assertEqual(result["summary"], "Done after approval.")
            self.assertEqual([item[0] for item in seen], [command, command])
            # The file was untouched at both approval prompts: the
            # rejected attempt never ran.
            self.assertEqual([item[3] for item in seen], ["Hello\n", "Hello\n"])
            self.assertEqual(read_file(os.path.join(ws_dir, "hello.txt")), "Goodbye\n")
            self.assertEqual(result["commands_run"], [command])
            types = [e.get("type") for e in session["history"]]
            self.assertIn("approval_rejected", types)
            self.assertIn("terminal", types)

    def test_exact_edit_approval_blocks_then_approves(self):
        with tempfile.TemporaryDirectory() as tmp:
            edit_args = {"path": "a.txt", "old_text": "one", "new_text": "ONE"}
            provider = FakeNativeProvider([
                turn("", [call("r1", "read", path="a.txt")]),
                turn("", [call("e1", "edit", **edit_args)]),
                turn("", [call("e2", "edit", **edit_args)]),
                turn("Edit approved."),
            ])
            runtime, ws_dir, _data, _session = make_runtime(tmp, provider)
            write_file(os.path.join(ws_dir, "a.txt"), "one\n")
            seen = []
            verdicts = [False, True]

            def approve(key, cwd, risk, reasons):
                seen.append((key, risk,
                             read_file(os.path.join(ws_dir, "a.txt"))))
                return verdicts.pop(0)

            runtime.approval_callback = approve
            result = runtime.run()
            expected_key = EditTool.approval_key("a.txt", "one", "ONE", False)
            self.assertEqual(result["summary"], "Edit approved.")
            self.assertEqual([item[0] for item in seen],
                             [expected_key, expected_key])
            self.assertEqual([item[1] for item in seen], ["medium", "medium"])
            self.assertEqual([item[2] for item in seen], ["one\n", "one\n"])
            self.assertEqual(read_file(os.path.join(ws_dir, "a.txt")), "ONE\n")

    def test_token_budget_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("", [call("r1", "read", path="a.txt")],
                     usage=Usage(input_tokens=80, output_tokens=20,
                                 total_tokens=100)),
                turn("Should not be reached."),
            ])
            runtime, ws_dir, _data, _session = make_runtime(
                tmp, provider, config_overrides={"max_total_tokens": 50})
            write_file(os.path.join(ws_dir, "a.txt"), "alpha\n")
            result = runtime.run()
            self.assertEqual(result["status"], "stopped")
            self.assertIn("max_total_tokens", result["summary"])
            self.assertEqual(result["usage"]["total_tokens"], 100)
            self.assertEqual(provider.index, 1)

    def test_cost_budget_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("", [call("r1", "read", path="a.txt")],
                     usage=Usage(input_tokens=10, output_tokens=5,
                                 total_tokens=15, cost_usd=2.5)),
                turn("Should not be reached."),
            ])
            runtime, ws_dir, _data, _session = make_runtime(
                tmp, provider, config_overrides={"max_cost_usd": 1.0})
            write_file(os.path.join(ws_dir, "a.txt"), "alpha\n")
            result = runtime.run()
            self.assertEqual(result["status"], "stopped")
            self.assertIn("max_cost_usd", result["summary"])
            self.assertTrue(result["cost_known"])
            self.assertAlmostEqual(result["cost_usd"], 2.5)
            self.assertEqual(provider.index, 1)

    def test_stuck_repeat_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("", [call("r%d" % i, "read", path="a.txt")])
                for i in range(10)
            ])
            runtime, ws_dir, _data, _session = make_runtime(
                tmp, provider, config_overrides={"stuck_repeat_limit": 3})
            write_file(os.path.join(ws_dir, "a.txt"), "alpha\n")
            result = runtime.run()
            self.assertEqual(result["status"], "stopped")
            self.assertIn("stuck", result["summary"])
            self.assertEqual(result["tool_calls"], 3)

    def test_event_replay_equals_final_messages_and_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("Reading first.", [call("r1", "read", path="a.txt")],
                     usage=Usage(input_tokens=10, output_tokens=5,
                                 total_tokens=15, cost_usd=0.01)),
                turn("Final answer.", [],
                     usage=Usage(input_tokens=20, output_tokens=7,
                                 total_tokens=27, cost_usd=0.02)),
            ])
            runtime, ws_dir, data_dir, session = make_runtime(tmp, provider)
            write_file(os.path.join(ws_dir, "a.txt"), "alpha\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            store = EventStore(os.path.join(data_dir, "events.sqlite3"))
            self.assertTrue(store.verify_chain(session["id"]))
            replay = store.replay(session["id"])
            self.assertEqual(replay["status"], "finished")
            self.assertEqual(replay["final_text"], result["summary"])
            self.assertEqual(replay["messages"], result["messages"])
            self.assertEqual(replay["usage"], result["usage"])
            self.assertAlmostEqual(replay["cost_usd"], result["cost_usd"])
            self.assertEqual(replay["event_count"], result["event_count"])
            self.assertEqual(replay["last_hash"], result["event_last_hash"])
            self.assertEqual(session["event_count"], result["event_count"])

    def test_unknown_tool_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("", [call("u1", "teleport", path="a.txt")]),
                turn("Recovered from the unknown tool."),
            ])
            runtime, _ws, _data, session = make_runtime(tmp, provider)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(result["summary"], "Recovered from the unknown tool.")
            tool_messages = [m for m in result["messages"] if m["role"] == "tool"]
            self.assertEqual(len(tool_messages), 1)
            payload = json.loads(tool_messages[0]["content"])
            self.assertFalse(payload["ok"])
            self.assertIn("unknown tool", payload["error"])
            self.assertTrue(any("unknown tool" in f for f in result["failures"]))

    def test_git_push_hard_blocked_even_with_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("", [call("b1", "bash", command="git push origin main")]),
                turn("Push was blocked."),
            ])
            runtime, _ws, _data, session = make_runtime(tmp, provider)
            approvals_seen = []
            runtime.approval_callback = lambda *args: approvals_seen.append(args) or True
            result = runtime.run()
            self.assertEqual(result["summary"], "Push was blocked.")
            self.assertEqual(result["commands_run"], [])
            self.assertEqual(approvals_seen, [])
            types = [e.get("type") for e in session["history"]]
            self.assertIn("policy_blocked", types)

    def test_observe_mode_blocks_write_and_mutating_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn("", [call("w1", "write", path="a.txt", content="no\n")]),
                turn("", [call("b1", "bash", command="printf 'x' > b.txt")]),
                turn("Observe only."),
            ])
            runtime, ws_dir, _data, _session = make_runtime(
                tmp, provider, config_overrides={"permission_mode": "observe"},
                approval_overrides={"auto_approve_low": True,
                                    "auto_approve_medium": True})
            result = runtime.run()
            self.assertEqual(result["summary"], "Observe only.")
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "a.txt")))
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "b.txt")))

    def test_empty_turn_counts_as_failure_then_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeNativeProvider([
                turn(""),
                turn("Recovered."),
            ])
            runtime, _ws, _data, _session = make_runtime(tmp, provider)
            result = runtime.run()
            self.assertEqual(result["summary"], "Recovered.")
            self.assertTrue(any("empty" in f for f in result["failures"]))


if __name__ == "__main__":
    unittest.main()
