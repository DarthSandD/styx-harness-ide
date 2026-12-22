"""Stage 53: async shell hooks wake idle sessions.

Hermes v1.0.8: "shell hooks can wake idle sessions". Styx: a
command hook with "async": true on a non-blocking event is started
at the event and not awaited; exit 0 with a JSON "wake" text asks
the host (gateway chat / desktop) to start a new turn in the idle
session, labelled as hook output, under the same permissions and
approvals, chain-capped so a hook cannot loop unboundedly.
Also: Claude Code 2.1.354 MEMORY.md oversize warning.
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.gateway import (  # noqa: E402
    GatewayCore, GatewayStore, InboundMessage, Principal)
from styx_harness.hooks import HookRunner  # noqa: E402
from styx_harness.instructions import MemoryInbox  # noqa: E402
from styx_harness.settings import _flatten_hooks  # noqa: E402


def _wake_command(text, delay=0.05):
    body = json.dumps({"wake": text})
    return "sleep %s; printf '%%s' '%s'" % (delay, body)


class AsyncHookTests(unittest.TestCase):
    def _runner(self, hooks, **kwargs):
        self.wakes = []
        self.wake_event = threading.Event()

        def callback(event, wake_text, contexts, system_messages,
                     wake_id):
            self.wakes.append((event, wake_text, contexts, wake_id))
            self.wake_event.set()

        return HookRunner(hooks, wake_callback=callback, **kwargs)

    def test_async_stop_hook_wakes_after_run_returns(self):
        runner = self._runner({"Stop": [
            {"matcher": "", "command": _wake_command("CI is green"),
             "async": True, "timeout": 30}]})
        result = runner.run("Stop", {"session_id": "s1"})
        self.assertEqual(result.decision, "none")
        self.assertEqual(result.outputs[0]["status"], "started")
        self.assertTrue(self.wake_event.wait(5))
        event, text, _contexts, wake_id = self.wakes[0]
        self.assertEqual((event, text), ("Stop", "CI is green"))
        self.assertTrue(wake_id)

    def test_plain_stdout_and_failure_never_wake(self):
        runner = self._runner({"Stop": [
            {"matcher": "", "command": "echo hello", "async": True},
            {"matcher": "",
             "command": "printf '%s' '{\"wake\":\"x\"}'; exit 2",
             "async": True}]})
        runner.run("Stop", {})
        deadline = time.time() + 5
        while runner.pending_async() and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.wakes, [])

    def test_sync_wake_ignored_with_warning(self):
        runner = self._runner({"Stop": [
            {"matcher": "", "command": _wake_command("now", 0)}]})
        result = runner.run("Stop", {})
        warnings = result.outputs[0].get("warnings", [])
        self.assertTrue(any("wake ignored" in w for w in warnings))
        self.assertEqual(self.wakes, [])

    def test_async_on_blocking_event_runs_synchronously(self):
        runner = self._runner({"PreToolUse": [
            {"matcher": "Bash", "command": "exit 2", "async": True}]})
        result = runner.run("PreToolUse", {"tool_name": "Bash"})
        self.assertEqual(result.decision, "deny")
        warnings = result.outputs[0].get("warnings", [])
        self.assertTrue(any("blocking event" in w for w in warnings))

    def test_no_wake_host_runs_synchronously(self):
        runner = HookRunner({"Stop": [
            {"matcher": "", "command": _wake_command("now", 0),
             "async": True}]})
        result = runner.run("Stop", {})
        warnings = result.outputs[0].get("warnings", [])
        self.assertTrue(any("cannot wake" in w for w in warnings))

    def test_wake_chain_cap_refuses_async(self):
        runner = self._runner({"Stop": [
            {"matcher": "", "command": _wake_command("again", 0),
             "async": True}]}, wake_depth=2)
        result = runner.run("Stop", {})
        warnings = result.outputs[0].get("warnings", [])
        self.assertTrue(any("chain cap" in w for w in warnings))
        self.assertEqual(self.wakes, [])

    def test_payload_carries_wake_depth(self):
        seen = os.path.join(
            tempfile.mkdtemp(), "payload.json").replace("\\", "/")
        runner = self._runner({"Stop": [
            {"matcher": "",
             "command": "cat > %s; printf '%%s' "
                        "'{\"wake\":\"x\"}'" % seen,
             "async": True}]}, wake_depth=1)
        runner.run("Stop", {"session_id": "s9"})
        self.assertTrue(self.wake_event.wait(5))
        with open(seen) as handle:
            payload = json.load(handle)
        self.assertEqual(payload["wake_depth"], 1)
        self.assertTrue(payload["hook_wake_active"])

    def test_close_terminates_watcher(self):
        runner = self._runner({"Stop": [
            {"matcher": "", "command": "sleep 30", "async": True,
             "timeout": 60}]})
        runner.run("Stop", {})
        self.assertEqual(runner.pending_async(), 1)
        runner.close()
        self.assertEqual(runner.pending_async(), 0)
        self.assertEqual(self.wakes, [])


class SettingsAsyncTests(unittest.TestCase):
    def test_async_timeout_pass_through_both_forms(self):
        warnings = []
        flat = _flatten_hooks({"Stop": [
            {"matcher": "", "command": "x", "async": True,
             "timeout": 120},
            {"matcher": "", "hooks": [
                {"type": "command", "command": "y",
                 "async": True, "timeout": 5}]}]},
            "user", warnings)
        self.assertEqual(flat["Stop"][0]["async"], True)
        self.assertEqual(flat["Stop"][0]["timeout"], 120.0)
        self.assertEqual(flat["Stop"][1]["async"], True)
        self.assertEqual(warnings, [])

    def test_invalid_async_timeout_warned_and_dropped(self):
        warnings = []
        flat = _flatten_hooks({"Stop": [
            {"matcher": "", "command": "x", "async": "yes",
             "timeout": -3}]}, "user", warnings)
        self.assertNotIn("async", flat["Stop"][0])
        self.assertNotIn("timeout", flat["Stop"][0])
        self.assertEqual(len(warnings), 2)


class GatewayWakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = GatewayStore(os.path.join(self.tmp.name, "gw"))
        self.principal = Principal(
            channel="telegram", platform_user_id="42",
            profile="alpha")
        self.store.add_principal(self.principal)
        self.sent = []
        self.runs = []

    def tearDown(self):
        self.tmp.cleanup()

    def _core(self):
        def runner(principal, chat_id, text, callback, tools,
                   session_id="", wake_depth=0):
            self.runs.append((text, session_id, wake_depth))
            return {"status": "finished", "summary": "done",
                    "session_id": session_id or "sess-1"}

        return GatewayCore(
            self.store, runner,
            lambda c, chat, text: self.sent.append((chat, text)),
            approval_timeout=5.0)

    def test_wake_idle_chat_continues_bound_session(self):
        core = self._core()
        core.handle_message(InboundMessage(
            channel="telegram", platform_user_id="42",
            chat_id="100", text="first", message_id="1"))
        result = core.wake(self.principal, "100",
                           "[Hook wake] CI green", "w1",
                           wake_depth=1)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(self.runs[-1][1], "sess-1")
        self.assertEqual(self.runs[-1][2], 1)
        self.assertEqual(len(self.sent), 2)

    def test_duplicate_wake_id_dropped(self):
        core = self._core()
        core.wake(self.principal, "100", "wake", "w1")
        again = core.wake(self.principal, "100", "wake", "w1")
        self.assertEqual(again["status"], "duplicate_dropped")
        self.assertEqual(len(self.runs), 1)

    def test_wake_refused_for_removed_principal(self):
        core = self._core()
        stranger = Principal(channel="telegram",
                             platform_user_id="99", profile="alpha")
        result = core.wake(stranger, "100", "wake", "w2")
        self.assertEqual(result["status"],
                         "wake_refused_principal")
        self.assertEqual(self.runs, [])


class DesktopWakeTests(unittest.TestCase):
    def test_async_stop_hook_wakes_idle_desktop_session(self):
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest import mock

        from styx_harness.desktop import server as server_module
        from styx_harness.desktop.state import AppState

        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            os.makedirs(home)
            with open(os.path.join(home, "settings.json"),
                      "w") as handle:
                json.dump({"hooks": {"Stop": [
                    {"matcher": "",
                     "command": _wake_command("desktop wake", 0.2),
                     "async": True, "timeout": 30}]}}, handle)
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            with mock.patch.dict(os.environ,
                                 {"STYX_HOME": home}):
                server_module.STATE = AppState(
                    ws, os.path.join(tmp, "data"))
                httpd = ThreadingHTTPServer(
                    ("127.0.0.1", 0), server_module.Handler)
                base = ("http://127.0.0.1:%d/api"
                        % httpd.server_address[1])
                thread = threading.Thread(
                    target=httpd.serve_forever, daemon=True)
                thread.start()
                try:
                    req = urllib.request.Request(
                        base + "/task/start",
                        data=json.dumps({
                            "task": "first turn",
                            "provider": "mock",
                            "permission_mode": "ask",
                        }).encode(),
                        headers={"Content-Type":
                                 "application/json"})
                    with urllib.request.urlopen(req,
                                                timeout=10) as r:
                        json.loads(r.read())
                    session_id = ""
                    for _ in range(100):
                        with urllib.request.urlopen(
                                base + "/status",
                                timeout=10) as r:
                            session_id = json.loads(r.read())[
                                "active_session_id"]
                        if session_id:
                            break
                        time.sleep(0.05)
                    self.assertTrue(session_id)
                    # The Stop hook wakes the idle session; the
                    # wake turn's own Stop hook wakes once more;
                    # depth 2 hits the chain cap. Exactly two
                    # labelled wake turns land in the session.
                    deadline = time.time() + 15
                    wake_turns = 0
                    while time.time() < deadline:
                        # The session record is briefly blanked
                        # while a wake run starts; poll through
                        # that window instead of failing on it.
                        try:
                            with urllib.request.urlopen(
                                    base + "/sessions/"
                                    + session_id,
                                    timeout=10) as r:
                                detail = json.loads(r.read())
                        except Exception:
                            detail = {}
                        wake_turns = sum(
                            1 for m in detail.get("messages", [])
                            if m.get("role") == "user"
                            and "Hook wake from Stop" in
                            str(m.get("content", "")))
                        with urllib.request.urlopen(
                                base + "/status",
                                timeout=10) as r:
                            status = json.loads(r.read())
                        if wake_turns >= 2 and status["task"].get(
                                "status") != "running":
                            break
                        time.sleep(0.1)
                    self.assertEqual(wake_turns, 2)
                    self.assertEqual(
                        status["active_session_id"], session_id)
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    thread.join(timeout=10)


class MemoryOversizeTests(unittest.TestCase):
    def test_oversize_memory_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = MemoryInbox(tmp, styx_home=tmp)
            os.makedirs(inbox.memory_dir, exist_ok=True)
            with open(inbox.memory_path("memory"), "w") as handle:
                handle.write("x" * 3000)
            warnings = inbox.oversize_warnings()
            self.assertEqual(len(warnings), 1)
            self.assertIn("MEMORY.md", warnings[0])
            self.assertIn("2200", warnings[0])

    def test_within_cap_no_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = MemoryInbox(tmp, styx_home=tmp)
            self.assertEqual(inbox.oversize_warnings(), [])


class WakeBusEventTests(unittest.TestCase):
    def test_wake_event_types_registered(self):
        # The desktop wake callback emits these; an unregistered
        # type raises ValueError inside the callback.
        from styx_harness.desktop.events import EventBus
        bus = EventBus()
        for event_type in ("hook.wake_steered", "hook.wake_started",
                           "hook.wake_dropped",
                           "session.presence_warning"):
            event = bus.emit(event_type, session_id="s1")
            self.assertEqual(event["type"], event_type)


if __name__ == "__main__":
    unittest.main()
