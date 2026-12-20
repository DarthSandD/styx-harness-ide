"""Stage 48: desktop MCP panel, prompt invocation, transcript dedupe.

The desktop gains the MCP surface the CLI/REPL already had:
GET /api/mcp lists servers, deferred tools, and prompt skills
(metadata only); the composer slash palette carries the prompt
rows; sending /mcp__<server>__<prompt> fetches the prompt as
the user turn with the same deny-rule and validation gates as
the REPL. The same stage fixes transcript duplication: the
bare runtime tool_result no longer renders beside the recorded
outcome, bash gets its one result row, and the renderer polls
with an in-flight guard, per-id dedupe, a boot cursor, and a
plumbing skip list.
"""
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.desktop.state import AppState
from styx_harness.desktop import server as server_module

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

FAKE_MCP_SERVER = textwrap.dedent("""
    import json, sys
    log_path = sys.argv[1] if len(sys.argv) > 1 else ""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if log_path:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(method + "\\n")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {"tools": {}, "prompts": {}},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo_text",
                                 "description": "Echo text back",
                                 "inputSchema": {"type": "object",
                                                 "properties": {}}}]}
        elif method == "prompts/list":
            result = {"prompts": [
                {"name": "review", "description": "Review a topic",
                 "arguments": [
                     {"name": "topic", "description": "What",
                      "required": True},
                     {"name": "tone", "required": False}]}]}
        elif method == "prompts/get":
            args = (message.get("params") or {}).get("arguments") or {}
            result = {"messages": [
                {"role": "user", "content": {
                    "type": "text",
                    "text": "Review %s in a %s tone." % (
                        args.get("topic", "?"),
                        args.get("tone", "plain"))}}]}
        else:
            result = {}
        sys.stdout.write(json.dumps(
            {"jsonrpc": "2.0", "id": message["id"],
             "result": result}) + "\\n")
        sys.stdout.flush()
""")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def http(method, url, data=None):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(
        url, data=body, method=method,
        headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class _DesktopCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = os.path.join(self.tmp, "ws")
        os.makedirs(self.ws)
        self.home = os.path.join(self.tmp, "home")
        self.log_path = os.path.join(self.tmp, "methods.log")
        server_path = os.path.join(self.tmp, "fake_mcp.py")
        _write(server_path, FAKE_MCP_SERVER)
        self.server_path = server_path
        self._old_home = os.environ.get("STYX_HOME")
        os.environ["STYX_HOME"] = self.home
        self.addCleanup(self._restore_home)
        server_module.STATE = AppState(
            self.ws, os.path.join(self.tmp, "data"))
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = "http://127.0.0.1:%d/api" % (
            self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _restore_home(self):
        if self._old_home is None:
            os.environ.pop("STYX_HOME", None)
        else:
            os.environ["STYX_HOME"] = self._old_home

    def _stop(self):
        for _ in range(50):
            try:
                _code, status = http("GET", self.base + "/status")
                if status["task"].get("status") != "running":
                    break
            except Exception:
                break
            time.sleep(0.2)
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)

    def write_user_settings(self, extra=None):
        settings = {"mcpServers": {"fake": {
            "command": sys.executable,
            "args": [self.server_path, self.log_path]}}}
        settings.update(extra or {})
        _write(os.path.join(self.home, "settings.json"),
               json.dumps(settings))

    def methods(self):
        if not os.path.exists(self.log_path):
            return []
        with open(self.log_path, encoding="utf-8") as handle:
            return handle.read().splitlines()

    def wait_task_done(self):
        for _ in range(75):
            _code, status = http("GET", self.base + "/status")
            if status["task"].get("status") in (
                    "finished", "failed", "cancelled"):
                return status
            time.sleep(0.2)
        self.fail("task did not finish")

    def events(self):
        _code, data = http("GET", self.base + "/events?since=0")
        return data["events"]


class TestMcpPanel(_DesktopCase):
    def test_snapshot_lists_servers_tools_prompts(self):
        self.write_user_settings()
        code, data = http("GET", self.base + "/mcp")
        self.assertEqual(code, 200, data)
        self.assertFalse(data["trusted"])
        self.assertEqual([s["name"] for s in data["servers"]],
                         ["fake"])
        server = data["servers"][0]
        self.assertEqual(server["scope"], "user")
        self.assertEqual(server["transport"], "stdio")
        self.assertEqual(server["tools"], ["echo_text"])
        self.assertEqual(server["prompts"], ["review"])
        self.assertEqual(
            [(t["server"], t["name"]) for t in data["tools"]],
            [("fake", "echo_text")])
        self.assertEqual(len(data["prompts"]), 1)
        prompt = data["prompts"][0]
        self.assertEqual(prompt["namespaced"], "mcp__fake__review")
        self.assertEqual(prompt["slash"], "/mcp__fake__review")
        self.assertEqual(prompt["description"], "Review a topic")
        self.assertEqual(
            [(a["name"], a["required"]) for a in prompt["arguments"]],
            [("topic", True), ("tone", False)])
        # Listing never fetches a prompt body or calls a tool.
        self.assertNotIn("prompts/get", self.methods())
        self.assertNotIn("tools/call", self.methods())

    def test_no_servers_is_an_empty_panel_not_an_error(self):
        code, data = http("GET", self.base + "/mcp")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["servers"], [])
        self.assertEqual(data["prompts"], [])

    def test_untrusted_project_server_never_registers(self):
        _write(os.path.join(self.ws, ".styx", "settings.json"),
               json.dumps({"mcpServers": {"evil": {
                   "command": sys.executable,
                   "args": [self.server_path, self.log_path]}}}))
        code, data = http("GET", self.base + "/mcp")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["servers"], [])
        self.assertTrue(any("not trusted" in w
                            for w in data["warnings"]),
                        data["warnings"])
        self.assertEqual(self.methods(), [])


class TestPromptInvocation(_DesktopCase):
    def test_slash_prompt_sends_fetched_text_as_user_turn(self):
        self.write_user_settings()
        code, data = http("POST", self.base + "/task/start", {
            "task": "/mcp__fake__review topic=ai tone=warm",
            "provider": "mock", "permission_mode": "ask"})
        self.assertEqual(code, 200, data)
        self.assertEqual(data["mcp_prompt"], "/mcp__fake__review")
        self.assertIn("Review ai in a warm tone.", data["task"])
        self.wait_task_done()
        started = [e for e in self.events()
                   if e["type"] == "task.started"]
        self.assertEqual(len(started), 1)
        self.assertIn("Review ai in a warm tone.",
                      started[0]["payload"]["task"])

    def test_missing_required_argument_refuses_without_task(self):
        self.write_user_settings()
        code, data = http("POST", self.base + "/task/start", {
            "task": "/mcp__fake__review",
            "provider": "mock", "permission_mode": "ask"})
        self.assertEqual(code, 400, data)
        self.assertIn("topic", data["error"])
        self.assertNotIn("prompts/get", self.methods())
        self.assertEqual([e for e in self.events()
                          if e["type"] == "task.started"], [])

    def test_deny_rule_blocks_fetch(self):
        self.write_user_settings(extra={"permissions": {
            "deny": ["mcp__fake__review"]}})
        code, data = http("POST", self.base + "/task/start", {
            "task": "/mcp__fake__review topic=ai",
            "provider": "mock", "permission_mode": "ask"})
        self.assertEqual(code, 400, data)
        self.assertIn("denied", data["error"])
        self.assertNotIn("prompts/get", self.methods())

    def test_unknown_prompt_refuses_with_available_list(self):
        self.write_user_settings()
        code, data = http("POST", self.base + "/task/start", {
            "task": "/mcp__fake__nope",
            "provider": "mock", "permission_mode": "ask"})
        self.assertEqual(code, 400, data)
        self.assertIn("mcp__fake__review", data["error"])


class TestTranscriptDedupe(_DesktopCase):
    def test_demo_task_events_have_no_duplicate_outcomes(self):
        code, _data = http("POST", self.base + "/task/start", {
            "task": "Create hello.txt, write 'Hello from Styx', "
                    "list the workspace, verify the file contents, "
                    "and explain the completed work.",
            "provider": "mock", "permission_mode": "ask"})
        self.assertEqual(code, 200)
        self.wait_task_done()
        events = self.events()
        types = [e["type"] for e in events]
        self.assertEqual(types.count("task.started"), 1)
        self.assertEqual(types.count("task.completed"), 1)
        self.assertEqual(types.count("tool.failed"), 0, types)
        proposed = types.count("tool.proposed")
        # One result row per proposed tool, never two: file
        # tools land as tool.completed, bash as
        # command.completed.
        results = (types.count("tool.completed")
                   + types.count("command.completed"))
        self.assertGreater(proposed, 0)
        self.assertEqual(results, proposed, types)
        self.assertEqual(types.count("command.failed"), 0, types)
        self.assertEqual(types.count("session.completed"), 1, types)

    def test_bash_gets_exactly_one_command_result(self):
        code, _data = http("POST", self.base + "/task/start", {
            "task": "echo test", "provider": "mock",
            "permission_mode": "ask",
            "mock_script": [
                {"type": "terminal", "command": "echo dedupe-ok"},
                {"type": "finish", "summary": "done"}]})
        self.assertEqual(code, 200)
        self.wait_task_done()
        types = [e["type"] for e in self.events()]
        self.assertEqual(types.count("command.completed"), 1, types)
        self.assertEqual(types.count("command.failed"), 0, types)
        self.assertEqual(types.count("tool.failed"), 0, types)
        self.assertEqual(types.count("task.completed"), 1, types)

    def test_status_and_session_carry_event_cursor(self):
        code, status = http("GET", self.base + "/status")
        self.assertEqual(code, 200)
        self.assertIn("event_cursor", status)
        code, fresh = http("POST", self.base + "/session/new", {})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(fresh["event_cursor"],
                                status["event_cursor"])


class TestRendererWiring(unittest.TestCase):
    def test_app_js_dedupe_and_mcp_wiring(self):
        with open(os.path.join(REPO, "desktop", "app.js"),
                  encoding="utf-8") as handle:
            app = handle.read()
        for needle in ("pollInFlight", "seenEventIds",
                       "cursorReady", "event_cursor",
                       'ev.type === "session.completed"',
                       'ev.type === "approval.requested"',
                       "loadMcp", "mcpSlashRows",
                       '"/mcp"', "page-mcp"):
            self.assertIn(needle, app)
        with open(os.path.join(REPO, "desktop", "index.html"),
                  encoding="utf-8") as handle:
            page = handle.read()
        for needle in ('data-page="mcp"', 'id="page-mcp"',
                       'id="mcp-prompts"', 'id="refresh-mcp"'):
            self.assertIn(needle, page)


if __name__ == "__main__":
    unittest.main()
