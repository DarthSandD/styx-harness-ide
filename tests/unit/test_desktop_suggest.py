import json
import os
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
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


class TestDesktopSuggest(unittest.TestCase):
    def setUp(self):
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
        server_module.STATE = AppState(self.ws, self.data)
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = "http://127.0.0.1:%d/api" % \
            self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()
        self.env_patch.stop()

    def seed(self, session_id, messages):
        SessionManager(self.data).save(
            {"id": session_id, "task": "seed", "messages": messages})
        server_module.STATE.active_session_id = session_id

    def suggest(self, **body):
        code, data = http_request("POST", self.base + "/suggest", body)
        self.assertEqual(code, 200, data)
        return data

    def test_disabled_setting_returns_disabled(self):
        self.seed("s1", [{"role": "user", "content": "create x"},
                         {"role": "assistant", "content": "done"}])
        server_module.STATE.settings["next_prompt_suggestions"] = False
        data = self.suggest(provider="mock")
        self.assertEqual(data, {"suggestion": "", "disabled": True})

    def test_no_session_or_exchange_returns_empty_reason(self):
        data = self.suggest(provider="mock")
        self.assertEqual(data["suggestion"], "")
        self.assertEqual(data["reason"], "no completed exchange yet")
        # A session with no assistant reply is not an exchange yet.
        self.seed("s2", [{"role": "user", "content": "create x"}])
        data = self.suggest(provider="mock", session_id="s2")
        self.assertEqual(data["suggestion"], "")
        self.assertEqual(data["reason"], "no completed exchange yet")
        # An unknown session id degrades the same way, not a 500.
        data = self.suggest(provider="mock", session_id="missing")
        self.assertEqual(data["reason"], "no completed exchange yet")

    def test_mock_provider_local_heuristic_rules(self):
        cases = [
            ("create hello.txt",
             "Created it, but two tests are failing",
             "Fix the failing tests and rerun them"),
            ("add a helper", "Added the helper.",
             "Run the tests and show me the result"),
            ("write the parser", "Parser written.",
             "Run the tests and show me the result"),
            ("fix the crash", "Crash fixed.",
             "Verify the fix and check for similar bugs nearby"),
            ("explain how routing works", "It matches prefixes.",
             "Show me the relevant code"),
            ("what does this do", "It retries.",
             "Show me the relevant code"),
            ("polish the layout", "Layout polished.",
             "Continue with the next step and verify it works"),
            # An assistant error wins over the user-task rules.
            ("create the report", "Hit an error while rendering.",
             "Fix the failing tests and rerun them"),
        ]
        for index, (user, assistant, expected) in enumerate(cases):
            sid = "case%d" % index
            self.seed(sid, [{"role": "user", "content": user},
                            {"role": "assistant",
                             "content": assistant}])
            data = self.suggest(provider="mock", session_id=sid)
            self.assertEqual(data, {"suggestion": expected,
                                    "source": "local"}, user)

    def test_list_content_parts_and_no_session_mutation(self):
        self.seed("parts", [
            {"role": "user", "content": [
                {"type": "text", "text": "fix the parser"}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Parser fixed."}]},
        ])
        before = SessionManager(self.data).load("parts")
        data = self.suggest(provider="mock")
        self.assertEqual(data["source"], "local")
        self.assertEqual(
            data["suggestion"],
            "Verify the fix and check for similar bugs nearby")
        after = SessionManager(self.data).load("parts")
        self.assertEqual(before["messages"], after["messages"])

    def test_live_provider_model_suggestion_sanitized(self):
        self.seed("live", [{"role": "user", "content": "create x"},
                           {"role": "assistant", "content": "done"}])
        seen = {}

        class FakeProvider:
            def complete(self, messages, tools):
                seen["messages"] = messages
                seen["tools"] = tools
                return types.SimpleNamespace(
                    text='"Run the full test suite now"\n'
                         "and then explain why")

        with mock.patch("styx_harness.cli.build_provider",
                        return_value=FakeProvider()) as build:
            data = self.suggest(provider="styx_router",
                                model="combo-fast")
        self.assertEqual(data, {
            "suggestion": "Run the full test suite now",
            "source": "model"})
        config = build.call_args[0][0]
        self.assertEqual(config.provider, "styx_router")
        self.assertEqual(config.model, "combo-fast")
        self.assertEqual(seen["tools"], [])
        self.assertIn("create x", seen["messages"][1]["content"])

    def test_live_provider_failure_falls_back_to_local(self):
        self.seed("live2", [{"role": "user", "content": "add a test"},
                            {"role": "assistant", "content": "done"}])
        with mock.patch(
                "styx_harness.cli.build_provider",
                side_effect=RuntimeError(
                    "route rejected Bearer sk-secretvalue123")):
            data = self.suggest(provider="openai_compatible",
                                model="combo-fast")
        self.assertEqual(data["source"], "local")
        self.assertEqual(data["suggestion"],
                         "Run the tests and show me the result")
        self.assertIn("model suggestion unavailable", data["error"])
        self.assertNotIn("sk-secretvalue123", json.dumps(data))

    def test_settings_default_and_save_round_trip(self):
        code, settings = http_request("GET", self.base + "/settings")
        self.assertEqual(code, 200, settings)
        self.assertIs(settings["next_prompt_suggestions"], True)
        code, saved = http_request("POST", self.base + "/settings",
                                   {"next_prompt_suggestions": False})
        self.assertEqual(code, 200, saved)
        self.assertIs(saved["next_prompt_suggestions"], False)
        with open(os.path.join(self.data, "settings.json"),
                  encoding="utf-8") as handle:
            self.assertIs(json.load(handle)
                          ["next_prompt_suggestions"], False)
        # Non-bool values are refused, the saved value stands.
        code, saved = http_request("POST", self.base + "/settings",
                                   {"next_prompt_suggestions": "no"})
        self.assertEqual(code, 200, saved)
        self.assertIs(saved["next_prompt_suggestions"], False)

    def test_client_ghost_ui_is_wired(self):
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        with open(os.path.join(root, "desktop", "index.html"),
                  encoding="utf-8") as handle:
            html = handle.read()
        with open(os.path.join(root, "desktop", "app.js"),
                  encoding="utf-8") as handle:
            app = handle.read()
        with open(os.path.join(root, "desktop", "style.css"),
                  encoding="utf-8") as handle:
            css = handle.read()
        self.assertIn('id="suggest-toggle"', html)
        self.assertIn("Next-prompt suggestions", html)
        self.assertIn('id="task-ghost"', html)
        self.assertIn('aria-hidden="true"', html)
        self.assertIn('api("/suggest"', app)
        self.assertIn('e.key === "Tab" && ghostSuggestion', app)
        self.assertIn('e.key === "Escape" && ghostSuggestion', app)
        self.assertIn("next_prompt_suggestions", app)
        self.assertIn("#task-ghost", css)
        self.assertIn("pointer-events: none", css)


if __name__ == "__main__":
    unittest.main()
