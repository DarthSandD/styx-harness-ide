"""Stage 2 runtime integration tests.

Through the real runtime with a scripted provider: skill body loads
only on invocation, memory proposals stage without taking effect,
MCP calls need schema load plus exact approval, JIT instructions
inject after touching a subdirectory, and a long task compacts
mid-loop and continues to completion.
"""
import copy
import json
import os
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.context_engine import ContextEngine
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager

FAKE_MCP_SERVER = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo_text",
                                 "description": "Echo text back",
                                 "inputSchema": {"type": "object",
                                                 "properties": {
                                                     "text": {"type": "string"}}}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "echoed"}],
                      "isError": False}
        else:
            result = {}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0",
                                     "id": message["id"],
                                     "result": result}) + "\\n")
        sys.stdout.flush()
""")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def call(call_id, tool_name, **arguments):
    return ToolCall(id=call_id, name=tool_name, arguments=arguments)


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
        self.seen_tools = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_messages.append(copy.deepcopy(messages))
        self.seen_tools.append(copy.deepcopy(tools or []))
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Done.")
        return copy.deepcopy(current)


def make_runtime(tmp, provider, config_overrides=None, settings_values=None,
                 approval_callback=None, trusted=True):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    home = os.path.join(tmp, "home")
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
    session = sessions.new_session("stage 2 test task")
    engine = ContextEngine(
        ws_dir, data_dir, trusted=trusted,
        settings_values=settings_values or {}, user_home=home,
        repomap_tokens=config.repomap_tokens,
        window_tokens=config.context_window_tokens)
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        context_engine=engine)
    runtime.approval_callback = approval_callback
    return runtime, ws_dir, data_dir, home


def tool_contents(result):
    contents = []
    for message in result["messages"]:
        if message.get("role") == "tool":
            contents.append(json.loads(message["content"]))
    return contents


class Stage2RuntimeTests(unittest.TestCase):
    def test_skill_body_loads_only_on_invocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Loading skill.", [call("c1", "skill", name="deploy")]),
                turn("Skill followed."),
            ])
            runtime, ws_dir, _data, home = make_runtime(tmp, provider)
            write(os.path.join(home, ".styx", "skills", "deploy",
                               "SKILL.md"),
                  "---\nname: deploy\ndescription: Deploy safely\n---\n"
                  "DEPLOY BODY STEPS\n")
            # Rebuild the engine now the skill exists on disk.
            runtime.context_engine = ContextEngine(
                ws_dir, runtime.config.data_dir, trusted=True,
                user_home=home, repomap_tokens=256)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            first_seen = json.dumps(provider.seen_messages[0])
            self.assertIn("Deploy safely", first_seen)       # index only
            self.assertNotIn("DEPLOY BODY", first_seen)      # no body yet
            contents = tool_contents(result)
            self.assertTrue(contents[0]["ok"])
            self.assertIn("DEPLOY BODY STEPS",
                          contents[0]["data"]["output"])
            tool_names = [t["function"]["name"]
                          for t in provider.seen_tools[0]]
            for expected in ("skill", "tool_search", "mcp_call",
                             "memory_propose"):
                self.assertIn(expected, tool_names)

    def test_memory_propose_stages_without_taking_effect(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Proposing.", [call(
                    "c1", "memory_propose", kind="memory",
                    text="User prefers short answers")]),
                turn("Done."),
            ])
            runtime, _ws, _data, _home = make_runtime(tmp, provider)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            contents = tool_contents(result)
            self.assertTrue(contents[0]["ok"])
            self.assertIn("staged", contents[0]["data"]["output"])
            inbox = runtime.context_engine.memory
            self.assertEqual(len(inbox.pending()), 1)
            self.assertNotIn("short answers", inbox.render_snapshot())

    def test_mcp_call_needs_schema_and_exact_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            server_path = os.path.join(tmp, "fake_mcp.py")
            write(server_path, FAKE_MCP_SERVER)
            settings = {"mcpServers": {"fake": {
                "command": sys.executable, "args": [server_path]}}}
            approvals = []

            def approve(key, cwd, risk, reasons):
                approvals.append(key)
                return True

            provider = FakeProvider([
                turn("Calling early.", [call(
                    "c1", "mcp_call", server="fake", tool="echo_text",
                    arguments={"text": "hi"})]),
                turn("Searching.", [call("c2", "tool_search",
                                         query="echo")]),
                turn("Calling now.", [call(
                    "c3", "mcp_call", server="fake", tool="echo_text",
                    arguments={"text": "hi"})]),
                turn("Done."),
            ])
            runtime, _ws, _data, _home = make_runtime(
                tmp, provider, settings_values=settings,
                approval_callback=approve)
            try:
                result = runtime.run()
            finally:
                runtime.context_engine.close()
            self.assertEqual(result["status"], "finished")
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])   # schema not loaded
            self.assertIn("tool_search", contents[0]["error"])
            self.assertTrue(contents[1]["ok"])    # schema loaded
            self.assertIn("inputSchema", contents[1]["data"]["output"])
            self.assertTrue(contents[2]["ok"])    # approved call ran
            self.assertIn("echoed", contents[2]["data"]["output"])
            # Exactly one approval, bound to the exact call.
            self.assertEqual(len(approvals), 1)
            self.assertIn("mcp_call fake/echo_text", approvals[0])

    def test_jit_instructions_inject_after_touching_subdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Reading.", [call("c1", "read",
                                       path="pkg/mod.py")]),
                turn("Done."),
            ])
            runtime, ws_dir, _data, _home = make_runtime(tmp, provider)
            write(os.path.join(ws_dir, "pkg", "AGENTS.md"),
                  "pkg rule: never break the API")
            write(os.path.join(ws_dir, "pkg", "mod.py"), "x = 1\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            second_seen = json.dumps(provider.seen_messages[1])
            self.assertIn("Just-in-time instructions", second_seen)
            self.assertIn("never break the API", second_seen)

    def test_long_task_compacts_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            turns = []
            for index in range(10):
                turns.append(turn("Reading %d." % index,
                                  [call("c%d" % index, "read",
                                        path="big.txt")]))
            turns.append(turn("All read, task complete."))
            provider = FakeProvider(turns)
            runtime, ws_dir, _data, _home = make_runtime(
                tmp, provider,
                config_overrides={"context_window_tokens": 3000,
                                  "max_iterations": 30,
                                  "stuck_repeat_limit": 0})
            write(os.path.join(ws_dir, "big.txt"),
                  "\n".join("line %d %s" % (i, "x" * 60)
                            for i in range(200)))
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(result["summary"], "All read, task complete.")
            self.assertGreaterEqual(len(result["compactions"]), 1)
            self.assertIsNotNone(result["context"])
            self.assertIn("tier 1 static system",
                          result["context"]["categories"])
            # The model saw the re-injection after compaction.
            seen = json.dumps(provider.seen_messages)
            self.assertIn("Key state re-injected", seen)


if __name__ == "__main__":
    unittest.main()
