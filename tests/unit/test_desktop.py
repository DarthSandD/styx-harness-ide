import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from styx_harness.desktop.events import EventBus
from styx_harness.desktop.state import AppState
from styx_harness.desktop import server as server_module


def http_request(method, url, data=None):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Content-Type": "application/json"} if body else {})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestDesktop(unittest.TestCase):
    def test_event_bus_validation_and_order(self):
        bus = EventBus()
        e1 = bus.emit("runtime.ready", payload={"workspace": "/tmp/x"})
        e2 = bus.emit("task.started", session_id="s1", payload={"task": "hi"})
        self.assertEqual(e1["version"], 1)
        self.assertEqual(e2["id"], e1["id"] + 1)
        self.assertEqual(bus.after(e1["id"]), [e2])
        with self.assertRaises(ValueError):
            bus.emit("not.a.real.event")

    def test_state_changes_and_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            with open(os.path.join(ws, "a.txt"), "w") as handle:
                handle.write("original\n")
            state = AppState(ws, os.path.join(tmp, "data"))
            with open(os.path.join(ws, "a.txt"), "w") as handle:
                handle.write("changed\n")
            with open(os.path.join(ws, "b.txt"), "w") as handle:
                handle.write("new\n")
            changes = {c["path"]: c["status"] for c in state.changes()}
            self.assertEqual(changes["a.txt"], "modified")
            self.assertEqual(changes["b.txt"], "created")
            diff = state.diff_for("a.txt")
            self.assertIn("-original", diff["diff"])
            self.assertIn("+changed", diff["diff"])
            term = state.create_terminal()
            term.write("echo terminal-test\n")
            time.sleep(1)
            self.assertIn("terminal-test", term.buffer)
            term.stop()

    def test_server_demo_and_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            data = os.path.join(tmp, "data")
            server_module.STATE = AppState(ws, data)
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_module.Handler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            base = "http://127.0.0.1:%d/api" % port
            try:
                status = http_request("GET", base + "/status")
                self.assertEqual(status["app"], "Styx")
                self.assertEqual(status["runtime"], "ready")
                http_request("POST", base + "/task/start", {"task": "Create hello.txt, write 'Hello from Styx', list the workspace, verify the file contents, and explain the completed work.", "provider": "mock", "permission_mode": "ask"})
                for _ in range(50):
                    if os.path.exists(os.path.join(ws, "hello.txt")):
                        break
                    time.sleep(0.2)
                with open(os.path.join(ws, "hello.txt")) as handle:
                    self.assertEqual(handle.read().strip(), "Hello from Styx")
                # The desktop now runs the shared CLI session service
                # (checkpoints included), so wait for the task to
                # finish before starting the next one.
                for _ in range(50):
                    if http_request("GET", base + "/status")["task"].get(
                            "status") != "running":
                        break
                    time.sleep(0.2)
                # Approval: medium command must wait, then execute exactly once after approve.
                http_request("POST", base + "/task/start", {"task": "Approval test", "provider": "mock", "permission_mode": "ask",
                                                           "mock_script": [{"type": "terminal", "command": ("%s -c \"open('hello.txt','w').write('Goodbye from Styx\\n')\"" % ("python" if os.name == "nt" else "python3"))}, {"type": "finish", "summary": "done"}]})
                approval_id = ""
                for _ in range(30):
                    events = http_request("GET", base + "/events?since=0")["events"]
                    reqs = [e for e in events if e["type"] == "approval.requested"]
                    if reqs:
                        approval_id = reqs[-1]["payload"]["approval_id"]
                        break
                    time.sleep(0.2)
                self.assertTrue(approval_id)
                with open(os.path.join(ws, "hello.txt")) as handle:
                    self.assertEqual(handle.read().strip(), "Hello from Styx")
                http_request("POST", base + "/approvals/" + approval_id, {"decision": "approve"})
                for _ in range(30):
                    with open(os.path.join(ws, "hello.txt")) as handle:
                        if handle.read().strip() == "Goodbye from Styx":
                            break
                    time.sleep(0.2)
                with open(os.path.join(ws, "hello.txt")) as handle:
                    self.assertEqual(handle.read().strip(), "Goodbye from Styx")
            finally:
                # Wait for the task thread to finish before the
                # temp workspace is deleted; on Windows a live
                # subprocess cwd locks the directory.
                for _ in range(50):
                    try:
                        status = http_request(
                            "GET", base + "/status")["task"].get(
                                "status")
                    except Exception:
                        break
                    if status != "running":
                        break
                    time.sleep(0.2)
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=10)


if __name__ == "__main__":
    unittest.main()
