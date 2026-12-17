import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
from styx_harness.checkpoints import CheckpointManager
from styx_harness.desktop.state import AppState
from styx_harness.desktop import server as server_module
from styx_harness.sessions.manager import SessionManager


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


class TestDesktopRewind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self.tmp.name, "ws")
        self.data = os.path.join(self.tmp.name, "data")
        os.makedirs(self.ws)
        self.note = os.path.join(self.ws, "note.txt")
        with open(self.note, "w", encoding="utf-8") as handle:
            handle.write("v1\n")
        # Snapshot via a non-canonical alias where the platform
        # has one (macOS /var, Windows 8.3 temp): the desktop
        # server lists via WorkspaceManager's realpath root, and
        # both must key the same shadow repo.
        manager = CheckpointManager(
            os.path.join(self.ws, "..", "ws"), self.data)
        self.checkpoint = manager.snapshot("before second turn")
        self.assertIsNotNone(self.checkpoint, manager.last_error)
        with open(self.note, "w", encoding="utf-8") as handle:
            handle.write("v2\n")
        sessions = SessionManager(self.data)
        session = sessions.new_session("first turn")
        session["messages"] = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "first turn"},
            {"role": "assistant", "content": "first done"},
            {"role": "user", "content": "second turn"},
            {"role": "assistant", "content": "second done"},
        ]
        session["checkpoint_messages"] = {self.checkpoint.id: 3}
        sessions.save(session)
        self.session_id = session["id"]
        server_module.STATE = AppState(self.ws, self.data)
        server_module.STATE.active_session_id = self.session_id
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = "http://127.0.0.1:%d/api" % self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        self.tmp.cleanup()

    def rewind(self, payload):
        return http_request("POST", self.base + "/session/rewind", payload)

    def note_text(self):
        with open(self.note, encoding="utf-8") as handle:
            return handle.read()

    def test_checkpoints_carry_message_point_and_both_rewinds(self):
        code, data = http_request("GET", self.base + "/checkpoints")
        self.assertEqual(code, 200)
        row = [c for c in data["checkpoints"]
               if c["id"] == self.checkpoint.id][0]
        self.assertEqual(row["message_point"], 3)

        code, result = self.rewind(
            {"id": self.checkpoint.id, "mode": "both", "confirm": True})
        self.assertEqual(code, 200, result)
        self.assertEqual(result["dropped_messages"], 2)
        self.assertEqual(self.note_text(), "v1\n")
        _code, detail = http_request(
            "GET", self.base + "/sessions/" + self.session_id)
        texts = [m["content"] for m in detail["messages"]]
        self.assertIn("first turn", texts)
        self.assertNotIn("second turn", texts)
        self.assertEqual(detail["status"], "rewound")

    def test_summary_mode_keeps_extract_and_restores_code(self):
        code, result = self.rewind(
            {"id": self.checkpoint.id, "mode": "summary",
             "confirm": True})
        self.assertEqual(code, 200, result)
        self.assertEqual(self.note_text(), "v1\n")
        detail = SessionManager(self.data).load(self.session_id)
        self.assertIn("Rewind summary",
                      detail["messages"][-1]["content"])

    def test_missing_point_refuses_before_touching_files(self):
        session = SessionManager(self.data).load(self.session_id)
        session["checkpoint_messages"] = {}
        SessionManager(self.data).save(session)
        code, data = self.rewind(
            {"id": self.checkpoint.id, "mode": "both", "confirm": True})
        self.assertEqual(code, 400)
        self.assertIn("no conversation point", data["error"])
        self.assertEqual(self.note_text(), "v2\n")

    def test_confirm_mode_and_code_only(self):
        code, _data = self.rewind({"id": self.checkpoint.id})
        self.assertEqual(code, 400)
        code, data = self.rewind(
            {"id": self.checkpoint.id, "mode": "everything",
             "confirm": True})
        self.assertEqual(code, 400)
        self.assertIn("mode must be", data["error"])
        server_module.STATE.active_session_id = ""
        code, result = self.rewind(
            {"id": self.checkpoint.id, "mode": "code", "confirm": True})
        self.assertEqual(code, 200, result)
        self.assertEqual(self.note_text(), "v1\n")
        detail = SessionManager(self.data).load(self.session_id)
        self.assertEqual(len(detail["messages"]), 5)


if __name__ == "__main__":
    unittest.main()
