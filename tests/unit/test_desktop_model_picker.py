import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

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


class FakeRoute(BaseHTTPRequestHandler):
    """An OpenAI-compatible route serving a real /models list."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({"data": [
            {"id": "combo-fast"},
            {"id": "combo-deep", "display_name": "Combo Deep"},
            {"id": "combo-fast"},
        ]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestDesktopModelPicker(unittest.TestCase):
    def setUp(self):
        # Deterministic config: no ambient model or keys.
        env = {k: v for k, v in os.environ.items()
               if k not in ("STYX_MODEL", "STYX_API_KEY",
                            "ANTHROPIC_API_KEY", "STYX_BASE_URL",
                            "STYX_ANTHROPIC_BASE_URL")}
        self.env_patch = mock.patch.dict(os.environ, env, clear=True)
        self.env_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self.tmp.name, "ws")
        self.data = os.path.join(self.tmp.name, "data")
        os.makedirs(self.ws)
        self.route = ThreadingHTTPServer(("127.0.0.1", 0), FakeRoute)
        threading.Thread(target=self.route.serve_forever,
                         daemon=True).start()
        self.route_url = "http://127.0.0.1:%d/v1" % \
            self.route.server_address[1]
        server_module.STATE = AppState(self.ws, self.data)
        server_module.STATE.settings["base_url"] = self.route_url
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = "http://127.0.0.1:%d/api" % \
            self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.route.shutdown()
        self.route.server_close()
        self.tmp.cleanup()
        self.env_patch.stop()

    def test_catalog_comes_from_route_and_marks_current(self):
        code, data = http_request(
            "GET", self.base + "/models?provider=styx_router")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["current"], "darren1")
        self.assertEqual(data["error"], "")
        ids = [m["id"] for m in data["models"]]
        # Route list, de-duplicated; the unlisted current default
        # stays visible but is marked as not route-listed.
        self.assertEqual(ids, ["darren1", "combo-fast", "combo-deep"])
        by_id = {m["id"]: m for m in data["models"]}
        self.assertTrue(by_id["darren1"]["current"])
        self.assertFalse(by_id["darren1"]["listed"])
        self.assertTrue(by_id["combo-deep"]["listed"])
        self.assertEqual(by_id["combo-deep"]["label"], "Combo Deep")

        code, data = http_request(
            "GET", self.base + "/models?provider=mock")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["current"], "mock")
        self.assertEqual([m["id"] for m in data["models"]], ["mock"])

    def test_choose_listed_model_persists_and_overview_agrees(self):
        code, result = http_request("POST", self.base + "/model", {
            "provider": "styx_router", "model": "combo-deep"})
        self.assertEqual(code, 200, result)
        self.assertTrue(result["verified"])
        self.assertEqual(result["warning"], "")
        self.assertEqual(result["applies"], "next task")
        with open(os.path.join(self.data, "settings.json"),
                  encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertEqual(saved["provider"], "styx_router")
        self.assertEqual(saved["model"], "combo-deep")
        code, overview = http_request("GET", self.base + "/overview")
        self.assertEqual(code, 200)
        self.assertEqual(overview["provider"], "styx_router")
        self.assertEqual(overview["model"], "combo-deep")

    def test_unlisted_and_unreachable_are_saved_unverified(self):
        code, result = http_request("POST", self.base + "/model", {
            "provider": "styx_router", "model": "my-own-combo"})
        self.assertEqual(code, 200, result)
        self.assertFalse(result["verified"])
        self.assertIn("not in the route's model list",
                      result["warning"])
        self.assertEqual(server_module.STATE.settings["model"],
                         "my-own-combo")

        server_module.STATE.settings["base_url"] = \
            "http://127.0.0.1:1/v1"
        code, data = http_request(
            "GET", self.base + "/models?provider=styx_router")
        self.assertEqual(code, 200, data)
        self.assertIn("model list unavailable", data["error"])
        self.assertEqual(data["current"], "my-own-combo")
        code, result = http_request("POST", self.base + "/model", {
            "provider": "styx_router", "model": "combo-fast"})
        self.assertEqual(code, 200, result)
        self.assertFalse(result["verified"])
        self.assertIn("unavailable", result["warning"])

    def test_validation_and_missing_model_refusals(self):
        code, data = http_request(
            "GET", self.base + "/models?provider=nope")
        self.assertEqual(code, 400)
        self.assertIn("unknown provider", data["error"])
        code, data = http_request("POST", self.base + "/model", {
            "provider": "anthropic", "model": ""})
        self.assertEqual(code, 400)
        self.assertIn("choose a model", data["error"])
        code, data = http_request("POST", self.base + "/model", {
            "provider": "styx_router", "model": "two words"})
        self.assertEqual(code, 400)
        self.assertIn("one token", data["error"])
        # Anthropic without a key: honest error, no invented list.
        code, data = http_request(
            "GET", self.base + "/models?provider=anthropic")
        self.assertEqual(code, 200, data)
        self.assertIn("not set in the environment", data["error"])
        self.assertEqual(data["models"], [])
        # Starting a model-required route with no model is refused
        # before a task exists, not failed inside the run.
        code, data = http_request("POST", self.base + "/task/start", {
            "task": "hi", "provider": "anthropic"})
        self.assertEqual(code, 400)
        self.assertIn("choose a model", data["error"])
        code, data = http_request("POST", self.base + "/task/start", {
            "task": "hi", "provider": "nope"})
        self.assertEqual(code, 400)
        self.assertIn("unknown provider", data["error"])

    def test_task_start_uses_and_persists_chosen_model(self):
        code, result = http_request("POST", self.base + "/task/start", {
            "task": "picker task", "provider": "mock",
            "model": "mock-label",
            "mock_script": [{"type": "finish", "summary": "done"}]})
        self.assertEqual(code, 200, result)
        self.assertEqual(result["model"], "mock-label")
        self.assertEqual(server_module.STATE.settings["provider"],
                         "mock")
        self.assertEqual(server_module.STATE.settings["model"],
                         "mock-label")
        status = {}
        for _ in range(50):
            _code, status = http_request("GET", self.base + "/status")
            if status["task"].get("status") == "finished":
                break
            time.sleep(0.2)
        self.assertEqual(status["task"]["status"], "finished")
        self.assertEqual(status["model"], "mock-label")

    def test_picker_ui_is_wired(self):
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        with open(os.path.join(root, "desktop", "index.html"),
                  encoding="utf-8") as handle:
            html = handle.read()
        with open(os.path.join(root, "desktop", "app.js"),
                  encoding="utf-8") as handle:
            app = handle.read()
        self.assertIn('id="model-btn"', html)
        self.assertIn('id="model-modal"', html)
        self.assertIn('id="model-search"', html)
        self.assertIn("/models?provider=", app)
        self.assertIn('api("/model"', app)
        self.assertIn('"/model": () => openModelPicker()', app)


if __name__ == "__main__":
    unittest.main()
