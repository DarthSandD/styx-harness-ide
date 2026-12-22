import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
from styx_harness.desktop.state import AppState
from styx_harness.desktop import server as server_module


def http_request(method, url, data=None):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(
        url, data=body, method=method,
        headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class _DesktopHarness:
    """Shared server fixture (not a test class itself)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(ws)
        server_module.STATE = AppState(
            ws, os.path.join(self.tmp.name, "data"))
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = "http://127.0.0.1:%d/api" % self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.wait_idle()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        self.tmp.cleanup()

    def wait_idle(self, task=""):
        for _ in range(100):
            _code, status = http_request("GET", self.base + "/status")
            current = status["task"]
            if current.get("status") != "running" and \
                    (not task or current.get("task") == task):
                return status
            time.sleep(0.1)
        self.fail("task never finished")

    def start(self, payload):
        code, data = http_request(
            "POST", self.base + "/task/start", payload)
        self.assertEqual(code, 200, data)
        return data


class TestDesktopContinuation(_DesktopHarness, unittest.TestCase):
    def test_second_task_continues_same_session(self):
        self.start({"task": "first turn marker", "provider": "mock",
                    "permission_mode": "ask",
                    "mock_script": [{"type": "finish",
                                     "summary": "first done"}]})
        status = self.wait_idle("first turn marker")
        first_id = status["active_session_id"]
        self.assertTrue(first_id)
        self.assertEqual(status["task"]["session_id"], first_id)

        started = self.start(
            {"task": "second turn marker", "provider": "mock",
             "permission_mode": "ask", "continue": True,
             "mock_script": [{"type": "finish",
                              "summary": "second done"}]})
        self.assertTrue(started["continued"])
        self.assertEqual(started["session_id"], first_id)
        status = self.wait_idle("second turn marker")
        self.assertEqual(status["active_session_id"], first_id)
        self.assertTrue(status["task"]["continued"])

        _code, detail = http_request(
            "GET", self.base + "/sessions/" + first_id)
        user_texts = [m.get("content") for m in detail["messages"]
                      if m.get("role") == "user"]
        self.assertIn("first turn marker", user_texts)
        self.assertIn("second turn marker", user_texts)
        self.assertEqual(detail["turns"], 2)
        self.assertEqual(detail["last_task"], "second turn marker")
        _code, listing = http_request("GET", self.base + "/sessions")
        self.assertEqual(len(listing["sessions"]), 1)

    def test_continue_without_active_and_unknown_session_fail(self):
        code, data = http_request(
            "POST", self.base + "/task/start",
            {"task": "orphan", "provider": "mock", "continue": True})
        self.assertEqual(code, 400)
        self.assertIn("no active session", data["error"])
        code, data = http_request(
            "POST", self.base + "/task/start",
            {"task": "orphan", "provider": "mock",
             "session_id": "doesnotexist"})
        self.assertEqual(code, 404)
        self.assertIn("session not found", data["error"])

    def test_new_session_clears_active(self):
        self.start({"task": "seed turn", "provider": "mock",
                    "permission_mode": "ask",
                    "mock_script": [{"type": "finish",
                                     "summary": "done"}]})
        self.assertTrue(self.wait_idle("seed turn")["active_session_id"])
        code, data = http_request(
            "POST", self.base + "/session/new", {})
        self.assertEqual(code, 200)
        self.assertEqual(data["active_session_id"], "")
        code, _data = http_request(
            "POST", self.base + "/task/start",
            {"task": "orphan", "provider": "mock", "continue": True})
        self.assertEqual(code, 400)


    def test_open_session_makes_it_active_for_continue(self):
        self.start({"task": "seed turn", "provider": "mock",
                    "permission_mode": "ask",
                    "mock_script": [{"type": "finish",
                                     "summary": "done"}]})
        seed_id = self.wait_idle("seed turn")["active_session_id"]
        http_request("POST", self.base + "/session/new", {})
        code, data = http_request(
            "POST", self.base + "/session/open",
            {"session_id": seed_id})
        self.assertEqual(code, 200)
        self.assertEqual(data["active_session_id"], seed_id)
        code, _data = http_request(
            "POST", self.base + "/session/open",
            {"session_id": "doesnotexist"})
        self.assertEqual(code, 404)
        started = self.start(
            {"task": "resumed turn", "provider": "mock",
             "permission_mode": "ask", "continue": True,
             "mock_script": [{"type": "finish",
                              "summary": "done again"}]})
        self.assertEqual(started["session_id"], seed_id)
        self.wait_idle("resumed turn")
        _code, detail = http_request(
            "GET", self.base + "/sessions/" + seed_id)
        user_texts = [m.get("content") for m in detail["messages"]
                      if m.get("role") == "user"]
        self.assertIn("seed turn", user_texts)
        self.assertIn("resumed turn", user_texts)



class TestDesktopEffort(_DesktopHarness, unittest.TestCase):
    """Stage 54: effort picker persistence and validation."""

    def test_task_start_persists_effort_and_overview_reports(self):
        started = self.start(
            {"task": "effort turn", "provider": "mock",
             "permission_mode": "ask", "effort": "high",
             "mock_script": [{"type": "finish",
                              "summary": "done"}]})
        self.assertEqual(started["effort"], "high")
        self.wait_idle("effort turn")
        _code, overview = http_request("GET", self.base + "/overview")
        self.assertEqual(overview["effort"], "high")
        _code, settings = http_request("GET", self.base + "/settings")
        self.assertEqual(settings["effort"], "high")
        _code, status = http_request("GET", self.base + "/status")
        self.assertEqual(status["effort"], "high")

    def test_invalid_effort_refused_task_and_settings(self):
        code, data = http_request(
            "POST", self.base + "/task/start",
            {"task": "nope", "provider": "mock",
             "permission_mode": "ask", "effort": "bogus"})
        self.assertEqual(code, 400, data)
        self.assertIn("effort", data["error"])
        code, data = http_request(
            "POST", self.base + "/settings", {"effort": "bogus"})
        self.assertEqual(code, 400, data)
        # A valid settings save still works and persists.
        code, saved = http_request(
            "POST", self.base + "/settings", {"effort": "xhigh"})
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["effort"], "xhigh")

    def test_effort_picker_ui_wired(self):
        repo = os.path.abspath(os.path.join(
            os.path.dirname(__file__), "..", ".."))
        with open(os.path.join(repo, "desktop", "index.html"),
                  encoding="utf-8") as handle:
            html = handle.read()
        with open(os.path.join(repo, "desktop", "app.js"),
                  encoding="utf-8") as handle:
            app = handle.read()
        self.assertIn('id="effort-select"', html)
        self.assertIn('id="presence-banner"', html)
        self.assertIn('on("effort-select", "change"', app)
        self.assertIn("showPresenceWarning", app)
        self.assertIn('"/effort"', app)

if __name__ == "__main__":
    unittest.main()
