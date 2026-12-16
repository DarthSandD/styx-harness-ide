import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.ecosystem import connect_router, discover_router


class _Router(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/v1/models":
            body = {"data": [{"id": "other"}, {"id": "darren1"}]}
        elif self.path == "/api/version":
            body = {"version": "0.2.0"}
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


class EcosystemTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Router)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()

    def test_discover_health_models_version(self):
        probe = discover_router(self.url + "/v1")
        self.assertTrue(probe["ok"])
        self.assertEqual(probe["models"], ["other", "darren1"])
        self.assertEqual(probe["version"], "0.2.0")

    def test_connect_writes_shared_config(self):
        with tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, "settings.json"), "w") as fh:
                json.dump({"permission_mode": "plan"}, fh)
            result = connect_router(self.url, styx_home=home)
            self.assertTrue(result["ok"])
            self.assertEqual(result["model"], "darren1")
            with open(result["config_path"]) as fh:
                saved = json.load(fh)
            self.assertEqual(saved["provider"], "styx_router")
            self.assertEqual(saved["base_url"], self.url + "/v1")
            self.assertEqual(saved["permission_mode"], "plan")
            self.assertEqual(
                saved["ecosystem"]["router"]["version"], "0.2.0")
            self.assertTrue(os.path.exists(
                result["config_path"] + ".bak-styx-connect"))

    def test_unreachable(self):
        result = connect_router("http://127.0.0.1:9", write=False,
                                timeout=0.5)
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
