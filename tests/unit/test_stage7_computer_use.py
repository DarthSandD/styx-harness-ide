"""Stage 7 computer-use tests: browser tool and process tool.

The browser tests run against a fake CDP endpoint (HTTP target list
plus a minimal WebSocket server) so the suite stays offline with no
browser installed. The real-browser path is exercised manually
against Chromium; here the protocol, approvals, and honest failure
modes are what must not regress.
"""
import base64
import copy
import hashlib
import json
import os
import socket
import struct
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
from styx_harness.tools.browser import BrowserOptions, BrowserTool
from styx_harness.tools.process_tool import ProcessTool
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")


class FakeCdpServer:
    """HTTP /json/list plus one WebSocket page target."""

    def __init__(self):
        self.calls = []
        self.url = "about:blank"
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/json/list":
                    body = json.dumps([{
                        "id": "page-1", "type": "page",
                        "title": "Fake", "url": outer.url,
                        "webSocketDebuggerUrl":
                            "ws://127.0.0.1:%d/devtools/page/page-1"
                            % outer.ws_port,
                    }]).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http_port = self.http.server_address[1]
        self.ws_sock = socket.socket()
        self.ws_sock.bind(("127.0.0.1", 0))
        self.ws_sock.listen(5)
        self.ws_port = self.ws_sock.getsockname()[1]
        self._stop = False
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        threading.Thread(target=self._accept_loop, daemon=True).start()

    @property
    def cdp_url(self):
        return "http://127.0.0.1:%d" % self.http_port

    def stop(self):
        self._stop = True
        self.http.shutdown()
        try:
            self.ws_sock.close()
        except Exception:
            pass

    def _accept_loop(self):
        while not self._stop:
            try:
                conn, _ = self.ws_sock.accept()
            except Exception:
                return
            threading.Thread(target=self._serve_ws, args=(conn,),
                             daemon=True).start()

    def _serve_ws(self, conn):
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            chunk = conn.recv(65536)
            if not chunk:
                return
            buffer += chunk
        head, buffer = buffer.split(b"\r\n\r\n", 1)
        key = ""
        for line in head.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
        ).digest()).decode()
        conn.sendall((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n"
            % accept).encode())

        def read_exact(count):
            nonlocal buffer
            while len(buffer) < count:
                chunk = conn.recv(65536)
                if not chunk:
                    raise ConnectionError("closed")
                buffer += chunk
            out, buffer = buffer[:count], buffer[count:]
            return out

        def send_text(text):
            payload = text.encode()
            header = bytearray([0x81])
            if len(payload) < 126:
                header.append(len(payload))
            elif len(payload) < 65536:
                header.append(126)
                header += struct.pack(">H", len(payload))
            else:
                header.append(127)
                header += struct.pack(">Q", len(payload))
            conn.sendall(bytes(header) + payload)

        try:
            while True:
                first, second = read_exact(2)
                length = second & 0x7F
                if length == 126:
                    length = struct.unpack(">H", read_exact(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", read_exact(8))[0]
                mask = read_exact(4) if second & 0x80 else b""
                payload = read_exact(length) if length else b""
                if mask:
                    payload = bytes(b ^ mask[i % 4]
                                    for i, b in enumerate(payload))
                if first & 0x0F == 0x8:
                    return
                if first & 0x0F != 0x1:
                    continue
                message = json.loads(payload.decode())
                result = self._handle(message.get("method", ""),
                                      message.get("params") or {})
                send_text(json.dumps(
                    {"id": message.get("id"), "result": result}))
        except Exception:
            return

    def _handle(self, method, params):
        self.calls.append((method, params))
        if method == "Page.navigate":
            self.url = params.get("url", self.url)
            return {"frameId": "f1"}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(TINY_PNG).decode()}
        if method == "Runtime.evaluate":
            expression = params.get("expression", "")
            value = self._evaluate(expression)
            return {"result": {"type": "object", "value": value}}
        return {}

    def _evaluate(self, expression):
        if "scrollIntoView" in expression:
            return {"x": 50, "y": 60, "tag": "button", "type": "",
                    "name": "Increment", "disabled": False}
        if "const MAX" in expression:
            return {
                "url": self.url, "title": "Fake page",
                "headings": ["Hello"],
                "elements": [
                    {"ref": "e1", "tag": "button", "role": "button",
                     "name": "Increment"},
                    {"ref": "e2", "tag": "input", "role": "input",
                     "name": "Name"},
                ],
                "text": "Hello\nIncrement",
            }
        if expression == "document.readyState":
            return "complete"
        if expression == "location.href":
            return self.url
        if "location.href" in expression:
            return {"url": self.url, "title": "Fake page"}
        return None


def make_tool(tmp, server=None, **overrides):
    options = BrowserOptions(
        workspace=tmp, data_dir=os.path.join(tmp, "data"),
        cdp_url=server.cdp_url if server else "", **overrides)
    return BrowserTool(options)


class BrowserToolTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeCdpServer()
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        self.server.stop()

    def test_navigate_snapshot_click_type_screenshot(self):
        tool = make_tool(self.tmp, self.server)
        result = tool.execute(
            {"action": "navigate", "url": "https://example.com/app"})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.data["elements"][0]["ref"], "e1")
        result = tool.execute({"action": "click", "ref": "e1"})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.data["clicked"]["name"], "Increment")
        result = tool.execute(
            {"action": "type", "ref": "e2", "text": "Darren",
             "submit": True})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.data["typed_into"]["chars"], 6)
        methods = [m for m, _ in self.server.calls]
        self.assertIn("Input.dispatchMouseEvent", methods)
        self.assertIn("Input.insertText", methods)
        self.assertIn("Input.dispatchKeyEvent", methods)
        result = tool.execute({"action": "screenshot"})
        self.assertTrue(result.ok, result.error)
        saved = os.path.join(self.tmp, result.data["path"])
        self.assertTrue(os.path.isfile(saved))
        self.assertEqual(result.data["width"], 1)
        result = tool.execute({"action": "close"})
        self.assertTrue(result.ok)
        self.assertIn("left running", result.data["browser"])

    def test_private_host_and_outside_file_blocked(self):
        tool = make_tool(self.tmp, self.server)
        result = tool.execute(
            {"action": "navigate", "url": "http://127.0.0.1:8080/"})
        self.assertFalse(result.ok)
        self.assertEqual(result.data["kind"], "blocked_host")
        result = tool.execute(
            {"action": "navigate", "url": "file:///etc/passwd"})
        self.assertFalse(result.ok)
        self.assertEqual(result.data["kind"], "blocked_host")

    def test_no_browser_is_honest(self):
        tool = BrowserTool(BrowserOptions(
            workspace=self.tmp, data_dir=self.tmp,
            executable="/nonexistent/chrome-xyz"))
        result = tool.execute({"action": "navigate",
                               "url": "https://example.com"})
        self.assertFalse(result.ok)
        self.assertEqual(result.data["kind"], "browser_not_found")
        self.assertIn("STYX_BROWSER_EXECUTABLE", result.error)
        status = tool.execute({"action": "status"})
        self.assertTrue(status.ok)
        self.assertFalse(status.data["running"])

    def test_validate(self):
        tool = make_tool(self.tmp, self.server)
        with self.assertRaises(ValueError):
            tool.validate({"action": "click"})
        with self.assertRaises(ValueError):
            tool.validate({"action": "navigate"})


class ProcessToolTests(unittest.TestCase):
    def test_start_poll_write_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = WorkspaceManager(tmp)
            terminal = TerminalTool(workspace, timeout_seconds=5)
            tool = ProcessTool(terminal)
            script = (
                "python3 -u -c \"import sys; print('ready', flush=True); "
                "[print('echo:' + line.strip(), flush=True) "
                "for line in sys.stdin]\"")
            result = tool.execute({"action": "start", "command": script})
            self.assertTrue(result.ok, result.error)
            session_id = result.data["session_id"]
            self.assertTrue(result.data["running"])
            self.assertIn("ready", result.data["output"])
            result = tool.execute({"action": "write",
                                   "session_id": session_id,
                                   "input": "hello\n"})
            self.assertTrue(result.ok, result.error)
            result = tool.execute({"action": "poll",
                                   "session_id": session_id,
                                   "wait_seconds": 5})
            self.assertIn("echo:hello", result.data["output"])
            result = tool.execute({"action": "list"})
            self.assertEqual(len(result.data["processes"]), 1)
            result = tool.execute({"action": "kill",
                                   "session_id": session_id})
            self.assertTrue(result.ok, result.error)
            self.assertFalse(result.data["running"])
            tool.close()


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


def make_runtime(tmp, provider, server, **config_overrides):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake", model="fake",
                        browser_cdp_url=server.cdp_url)
    for key, value in config_overrides.items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5)
    policy = PolicyEngine(workspace.root,
                          ApprovalManager(auto_approve_low=True))
    sessions = SessionManager(data_dir)
    session = sessions.new_session("computer use test")
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session)
    return runtime


class RuntimeGateTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeCdpServer()

    def tearDown(self):
        self.server.stop()

    def test_browser_tools_advertised_and_origin_approval_reused(self):
        provider = FakeProvider([
            turn([call("1", "browser", action="navigate",
                       url="https://example.com/")]),
            turn([call("2", "browser", action="navigate",
                       url="https://example.com/other")]),
            turn([call("3", "browser", action="click", ref="e1")]),
            turn([call("4", "browser", action="click", ref="e1")]),
            turn([call("5", "browser", action="snapshot")]),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, provider, self.server)
            approvals = []

            def approve(key, cwd, risk, reasons, detail=None):
                approvals.append(key)
                return True

            runtime.approval_callback = approve
            result = runtime.run(task="use the browser")
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            names = [t["function"]["name"]
                     for t in provider.seen_tools[0]]
            self.assertIn("browser", names)
            self.assertIn("process", names)
            # One navigate grant + one interact grant for the origin;
            # repeats and snapshot reads do not prompt again.
            self.assertEqual(
                approvals,
                ["browser navigate https://example.com",
                 "browser interact https://example.com"])

    def test_browser_blocked_without_approval_callback(self):
        provider = FakeProvider([
            turn([call("1", "browser", action="navigate",
                       url="https://example.com/")]),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, provider, self.server)
            result = runtime.run(task="use the browser")
            runtime.close()
            self.assertTrue(
                any("approval required" in failure
                    for failure in result["failures"]), result)

    def test_plan_mode_reads_but_does_not_interact(self):
        provider = FakeProvider([
            turn([call("1", "browser", action="snapshot")]),
            turn([call("2", "browser", action="click", ref="e1")]),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, provider, self.server,
                                   permission_mode="plan")
            runtime.approval_callback = lambda *a, **k: True
            result = runtime.run(task="look only")
            runtime.close()
            self.assertTrue(
                any("plan mode" in failure
                    for failure in result["failures"]), result)

    def test_process_start_uses_bash_policy(self):
        provider = FakeProvider([
            turn([call("1", "process", action="start",
                       command="python3 -m http.server 18765")]),
            turn([call("2", "process", action="list")]),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, provider, self.server)
            approvals = []
            runtime.approval_callback = (
                lambda key, cwd, risk, reasons, detail=None:
                approvals.append(key) or True)
            result = runtime.run(task="start a server")
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            self.assertEqual(len(approvals), 1)
            self.assertIn("python3", approvals[0])


if __name__ == "__main__":
    unittest.main()
