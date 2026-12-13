"""Stage 8 wrapper-stack tests: todo, goal, artifact, notify,
connector, structured ask_user, and their approval gates."""
import copy
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.stack import build_stack_tools, read_notifications
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


class FakeProvider:
    name = "fake"

    def __init__(self, turns):
        self.turns = list(turns)
        self.index = 0
        self.seen_tools = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_tools.append(copy.deepcopy(tools or []))
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = AssistantTurn(text="done", tool_calls=[],
                                    usage=Usage(), finish_reason="stop",
                                    model="fake")
        return copy.deepcopy(current)


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(calls):
    return AssistantTurn(text="", tool_calls=calls, usage=Usage(),
                         finish_reason="tool_calls", model="fake")


def make_runtime(tmp, provider, **overrides):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake", model="fake",
                        styx_home=os.path.join(tmp, "home"))
    for key, value in overrides.items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5)
    policy = PolicyEngine(workspace.root,
                          ApprovalManager(auto_approve_low=True))
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stack test")
    return AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session)


class StackToolTests(unittest.TestCase):
    def test_todo_goal_artifact_notify_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = {t.name: t for t in build_stack_tools(
                tmp, os.path.join(tmp, "data"),
                os.path.join(tmp, "home"), "s1")}
            result = tools["todo"].execute({
                "action": "set",
                "items": [{"text": "plan"}, {"text": "build"}]})
            self.assertTrue(result.ok)
            result = tools["todo"].execute({
                "action": "update", "index": 0, "status": "done"})
            self.assertEqual(result.data["items"][0]["status"], "done")

            goal = tools["goal"].execute({
                "action": "create", "title": "Ship Styx",
                "kind": "tracked"}).data["goal"]
            tools["goal"].execute({"action": "log", "id": goal["id"],
                                   "text": "stage 8 built"})
            shown = tools["goal"].execute(
                {"action": "show", "id": goal["id"]}).data["goal"]
            self.assertEqual(shown["activity"][-1]["text"],
                             "stage 8 built")
            done = tools["goal"].execute(
                {"action": "complete", "id": goal["id"]}).data["goal"]
            self.assertEqual(done["status"], "completed")

            artifact = tools["artifact"].execute({
                "action": "create", "title": "My Dash",
                "content": "<h1>hi</h1>"}).data["artifact"]
            self.assertEqual(artifact["slug"], "my-dash")
            self.assertTrue(os.path.isfile(
                os.path.join(tmp, artifact["path"])))
            self.assertEqual(len(tools["artifact"].execute(
                {"action": "list"}).data["artifacts"]), 1)

            tools["notify"].execute({"title": "done", "body": "ok"})
            queued = read_notifications(os.path.join(tmp, "data"))
            self.assertEqual(queued[-1]["title"], "done")

    def test_connector_search_and_call_with_env_secret(self):
        seen = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen["path"] = self.path
                seen["auth"] = self.headers.get("Authorization")
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                home = os.path.join(tmp, "home")
                os.makedirs(os.path.join(home, "connectors"))
                manifest = {
                    "name": "demo-api",
                    "description": "demo connector",
                    "base_url": "http://127.0.0.1:%d"
                                % server.server_address[1],
                    "auth_env": "STYX_TEST_TOKEN",
                    "operations": {
                        "get_item": {"method": "GET",
                                     "path": "/items/{id}"}},
                }
                with open(os.path.join(home, "connectors", "demo.json"),
                          "w") as handle:
                    json.dump(manifest, handle)
                tools = {t.name: t for t in build_stack_tools(
                    tmp, os.path.join(tmp, "data"), home, "s1")}
                found = tools["connector"].execute(
                    {"action": "search", "query": "demo"}).data
                self.assertEqual(found["connectors"][0]["name"],
                                 "demo-api")
                os.environ["STYX_TEST_TOKEN"] = "secret-value"
                try:
                    result = tools["connector"].execute({
                        "action": "call", "name": "demo-api",
                        "operation": "get_item",
                        "params": {"id": "42", "verbose": "1"}})
                finally:
                    del os.environ["STYX_TEST_TOKEN"]
                self.assertTrue(result.ok, result.error)
                self.assertEqual(result.data["data"], {"ok": True})
                self.assertEqual(seen["path"], "/items/42?verbose=1")
                self.assertEqual(seen["auth"], "Bearer secret-value")
                self.assertNotIn("secret-value", json.dumps(result.data))
        finally:
            server.shutdown()


class StackRuntimeTests(unittest.TestCase):
    def test_stack_tools_advertised_and_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "todo", action="set",
                           items=[{"text": "ship"}])]),
                turn([call("2", "goal", action="create",
                           title="Ship")]),
                turn([call("3", "artifact", action="create",
                           title="Dash", content="<h1>x</h1>")]),
                turn([call("4", "notify", title="done")]),
            ])
            runtime = make_runtime(tmp, provider)
            approvals = []

            def approve(key, cwd, risk, reasons, detail=None):
                approvals.append(key)
                return True

            runtime.approval_callback = approve
            result = runtime.run()
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            names = {s["function"]["name"]
                     for s in provider.seen_tools[0]}
            for expected in ("todo", "goal", "artifact", "notify",
                             "connector", "ask_user", "browser",
                             "process"):
                self.assertIn(expected, names)
            # Only the artifact write needed an exact approval.
            self.assertEqual(len(approvals), 1)
            self.assertTrue(approvals[0].startswith("artifact create Dash"))

    def test_artifact_blocked_without_approval_and_in_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "artifact", action="create",
                           title="Dash", content="<h1>x</h1>")]),
            ])
            runtime = make_runtime(tmp, provider)
            result = runtime.run()
            runtime.close()
            self.assertFalse(os.path.exists(os.path.join(
                tmp, "ws", ".styx", "artifacts", "dash")))
            self.assertIn("artifact", json.dumps(result))

        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "artifact", action="create",
                           title="Dash", content="<h1>x</h1>")]),
                turn([call("2", "todo", action="set",
                           items=[{"text": "plan it"}])]),
            ])
            runtime = make_runtime(tmp, provider,
                                   permission_mode="plan")
            runtime.approval_callback = lambda *a, **k: True
            runtime.run()
            runtime.close()
            self.assertFalse(os.path.exists(os.path.join(
                tmp, "ws", ".styx", "artifacts", "dash")))

    def test_ask_user_options_reach_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "ask_user", question="Push it?",
                           options=["Push", "Keep local"])]),
            ])
            runtime = make_runtime(tmp, provider)
            seen = {}

            def ask(question, options=None):
                seen["question"] = question
                seen["options"] = options
                return "Push"

            result = runtime.run(ask_callback=ask)
            runtime.close()
            self.assertEqual(seen["options"], ["Push", "Keep local"])
            self.assertEqual(result["status"], "finished")


if __name__ == "__main__":
    unittest.main()
