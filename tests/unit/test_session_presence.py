"""Stage 54: session presence notice + gateway/desktop wiring.

Presence is warning-only: a session still open on another surface
(desktop, terminal, gateway, editor) warns on resume because the
two copies cannot see each other's work; it never blocks.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.sessions import presence
from styx_harness.sessions.manager import SessionManager

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def seed_holder(data_dir, session_id, pid, surface="desktop",
                hostname=None, age_seconds=0):
    directory = presence.presence_dir(data_dir)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(
        directory, "%s.%d.seeded.json" % (session_id, pid))
    record = {
        "session_id": session_id, "pid": pid, "surface": surface,
        "hostname": socket.gethostname() if hostname is None
        else hostname,
        "started_at": time.time() - age_seconds,
        "heartbeat_at": time.time() - age_seconds,
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    if age_seconds:
        old = time.time() - age_seconds
        os.utime(path, (old, old))
    return path


class PresenceUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.join(self.tmp.name, "data")

    def test_acquire_check_release(self):
        handle, warnings = presence.acquire(self.data, "s1", "desktop")
        self.assertEqual(warnings, [])
        self.assertTrue(os.path.exists(handle.path))
        # Own registration never warns about itself.
        self.assertEqual(presence.check(self.data, "s1"), [])
        handle.release()
        self.assertFalse(os.path.exists(handle.path))
        handle.release()  # idempotent

    def test_live_other_holder_warns_with_surface_and_pid(self):
        seed_holder(self.data, "s1", os.getpid(), surface="desktop")
        handle, warnings = presence.acquire(self.data, "s1", "terminal")
        self.addCleanup(handle.release)
        self.assertEqual(len(warnings), 1)
        text = presence.format_warnings(warnings)
        self.assertIn("also open in desktop (pid %d)" % os.getpid(),
                      text)
        self.assertIn("will not see each other's work", text)

    def test_refcount_reacquire_is_silent(self):
        first, _ = presence.acquire(self.data, "s1", "gateway")
        second, warnings = presence.acquire(self.data, "s1", "gateway")
        self.assertIs(first, second)
        self.assertEqual(warnings, [])
        first.release()
        self.assertTrue(os.path.exists(first.path))
        second.release()
        self.assertFalse(os.path.exists(first.path))

    def test_check_is_read_only(self):
        seed_holder(self.data, "s1", os.getpid(), surface="terminal")
        holders = presence.check(self.data, "s1")
        self.assertEqual([h["surface"] for h in holders], ["terminal"])
        names = os.listdir(presence.presence_dir(self.data))
        self.assertEqual(len(names), 1)  # check registered nothing

    def test_stale_dead_pid_pruned(self):
        path = seed_holder(self.data, "s1", dead_pid())
        handle, warnings = presence.acquire(self.data, "s1", "terminal")
        self.addCleanup(handle.release)
        self.assertEqual(warnings, [])
        self.assertFalse(os.path.exists(path))

    def test_stale_aged_heartbeat_pruned_via_utime(self):
        path = seed_holder(self.data, "s1", os.getpid(),
                           age_seconds=presence.STALE_AFTER_SECONDS + 60)
        handle, warnings = presence.acquire(self.data, "s1", "terminal")
        self.addCleanup(handle.release)
        self.assertEqual(warnings, [])
        self.assertFalse(os.path.exists(path))

    def test_foreign_hostname_judged_by_heartbeat_only(self):
        # Dead pid here means nothing on another machine: a fresh
        # heartbeat still counts as open.
        seed_holder(self.data, "s1", dead_pid(), surface="desktop",
                    hostname="some-other-host")
        handle, warnings = presence.acquire(self.data, "s1", "terminal")
        self.addCleanup(handle.release)
        self.assertEqual(len(warnings), 1)
        # But an aged foreign heartbeat is stale and pruned.
        seed_holder(self.data, "s2", dead_pid(), surface="desktop",
                    hostname="some-other-host",
                    age_seconds=presence.STALE_AFTER_SECONDS + 60)
        self.assertEqual(presence.check(self.data, "s2"), [])

    def test_unreadable_holder_ignored_not_pruned(self):
        directory = presence.presence_dir(self.data)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "s1.123.bad.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        handle, warnings = presence.acquire(self.data, "s1", "terminal")
        self.addCleanup(handle.release)
        self.assertEqual(warnings, [])
        self.assertTrue(os.path.exists(path))

    def test_release_removes_only_own_file(self):
        seeded = seed_holder(self.data, "s1", os.getpid())
        handle, _warnings = presence.acquire(self.data, "s1", "terminal")
        handle.release()
        self.assertTrue(os.path.exists(seeded))

    def test_list_sessions_unaffected(self):
        manager = SessionManager(self.data)
        manager.new_session("task", session_id="s1")
        handle, _ = presence.acquire(self.data, "s1", "desktop")
        self.addCleanup(handle.release)
        listed = manager.list_sessions()
        self.assertEqual([row["id"] for row in listed], ["s1"])


class PresenceCliTests(unittest.TestCase):
    def run_resume(self, tmp, data):
        ws = os.path.join(tmp, "ws")
        os.makedirs(ws, exist_ok=True)
        script = os.path.join(tmp, "mock.json")
        with open(script, "w", encoding="utf-8") as handle:
            json.dump([{"type": "finish", "summary": "resumed done"}],
                      handle)
        env = dict(os.environ)
        env.pop("STYX_API_KEY", None)
        env["PYTHONPATH"] = os.path.join(REPO, "src")
        return subprocess.run(
            [sys.executable, "-m", "styx_harness.cli", "sessions",
             "resume", "s1", "--task", "continue",
             "--provider", "mock", "--mock-script", script,
             "--workspace", ws, "--data-dir", data],
            capture_output=True, text=True, timeout=60, cwd=REPO,
            env=env)

    def test_resume_warns_but_still_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = os.path.join(tmp, "data")
            SessionManager(data).new_session("first", session_id="s1")
            seed_holder(data, "s1", os.getpid(), surface="desktop")
            result = self.run_resume(tmp, data)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("also open in desktop", result.stderr)
            self.assertIn("will not see each other's work",
                          result.stderr)
            self.assertIn("resumed done", result.stdout)

    def test_resume_dead_holder_no_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = os.path.join(tmp, "data")
            SessionManager(data).new_session("first", session_id="s1")
            seed_holder(data, "s1", dead_pid(), surface="desktop")
            result = self.run_resume(tmp, data)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("also open", result.stderr)


class PresenceGatewayTests(unittest.TestCase):
    """execute_task warning + gateway reply append + no self-warning."""

    def make_config(self, tmp):
        from styx_harness.config import StyxConfig

        ws = os.path.join(tmp, "ws")
        os.makedirs(ws)
        config = StyxConfig()
        config.workspace = ws
        config.data_dir = os.path.join(tmp, "data")
        config.provider = "mock"
        return config

    def test_execute_task_warns_on_foreign_holder(self):
        from styx_harness.cli import execute_task

        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(tmp)
            SessionManager(config.data_dir).new_session(
                "first", session_id="s1")
            seed_holder(config.data_dir, "s1", os.getpid(),
                        surface="desktop")
            result = execute_task(
                config, "continue",
                mock_script=[{"type": "finish", "summary": "done"}],
                resume_session_id="s1")
            self.assertTrue(result["resumed"])
            self.assertIn("also open in desktop",
                          result["presence_warning"])

    def test_gateway_bound_session_resume_is_silent(self):
        from styx_harness.cli import execute_task

        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(tmp)
            SessionManager(config.data_dir).new_session(
                "first", session_id="s1")
            # The gateway registered the bound chat session; its
            # own resume refcounts and stays silent.
            handle, _ = presence.acquire(
                config.data_dir, "s1", "gateway")
            self.addCleanup(handle.release)
            result = execute_task(
                config, "continue",
                mock_script=[{"type": "finish", "summary": "done"}],
                resume_session_id="s1")
            self.assertEqual(result["presence_warning"], "")

    def test_gateway_reply_appends_warning(self):
        from styx_harness.gateway import (
            GatewayCore, GatewayStore, InboundMessage, Principal)

        with tempfile.TemporaryDirectory() as tmp:
            store = GatewayStore(os.path.join(tmp, "gateway"))
            store.add_principal(Principal(
                channel="telegram", platform_user_id="u1",
                profile="default", permission_mode="ask"))
            sent = []

            def runner(principal, chat_id, text, approval_callback,
                       allowed_tools, session_id="", wake_depth=0):
                return {"status": "finished", "summary": "all done",
                        "session_id": "s1", "denied_actions": [],
                        "presence_warning":
                            "This session is also open in desktop "
                            "(pid 42); the two will not see each "
                            "other's work."}

            core = GatewayCore(
                store, runner,
                lambda channel, chat_id, text: sent.append(text))
            outcome = core.handle_message(InboundMessage(
                channel="telegram", platform_user_id="u1",
                chat_id="c1", text="continue", message_id="m1"))
            self.assertIn("also open in desktop", outcome["reply"])
            self.assertIn("also open in desktop", sent[0])
            self.assertIn("also open in desktop",
                          outcome["presence_warning"])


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


class PresenceDesktopTests(unittest.TestCase):
    def setUp(self):
        from styx_harness.desktop import server as server_module
        from styx_harness.desktop.state import AppState

        self.server_module = server_module
        self.tmp = tempfile.TemporaryDirectory()
        ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(ws)
        self.data = os.path.join(self.tmp.name, "data")
        server_module.STATE = AppState(ws, self.data)
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = "http://127.0.0.1:%d/api" % \
            self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        state = self.server_module.STATE
        if state.presence_handle is not None:
            state.presence_handle.release()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        self.tmp.cleanup()

    def wait_idle(self):
        for _ in range(100):
            _code, status = http_request("GET", self.base + "/status")
            if status["task"].get("status") != "running":
                return status
            time.sleep(0.1)
        self.fail("task never finished")

    def test_open_and_continue_warn_own_continue_silent(self):
        SessionManager(self.data).new_session("first", session_id="s1")
        seed_holder(self.data, "s1", os.getpid(), surface="terminal")

        code, opened = http_request(
            "POST", self.base + "/session/open",
            {"session_id": "s1"})
        self.assertEqual(code, 200, opened)
        self.assertIn("also open in terminal",
                      opened["presence_warning"])

        # Continuing the desktop's own active session: the foreign
        # holder is gone now, and our registration is not a warning.
        for name in os.listdir(presence.presence_dir(self.data)):
            if name.endswith(".seeded.json"):
                os.unlink(os.path.join(
                    presence.presence_dir(self.data), name))
        code, started = http_request(
            "POST", self.base + "/task/start",
            {"task": "continue please", "provider": "mock",
             "permission_mode": "ask", "continue": True,
             "mock_script": [{"type": "finish",
                              "summary": "continued"}]})
        self.assertEqual(code, 200, started)
        self.assertEqual(started["presence_warning"], "")
        self.wait_idle()

    def test_continue_foreign_held_session_warns(self):
        SessionManager(self.data).new_session("first", session_id="s2")
        seed_holder(self.data, "s2", os.getpid(), surface="terminal")
        code, started = http_request(
            "POST", self.base + "/task/start",
            {"task": "continue please", "provider": "mock",
             "permission_mode": "ask", "session_id": "s2",
             "mock_script": [{"type": "finish",
                              "summary": "continued"}]})
        self.assertEqual(code, 200, started)
        self.assertIn("also open in terminal",
                      started["presence_warning"])
        self.wait_idle()
        # Bus carried the warning for the banner too.
        _code, events = http_request("GET", self.base + "/events?since=0")
        types = [ev["type"] for ev in events["events"]]
        self.assertIn("session.presence_warning", types)


if __name__ == "__main__":
    unittest.main()
