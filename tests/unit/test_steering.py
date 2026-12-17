"""Mid-turn steering: runtime queue plus full-screen TUI wiring.

Runtime tests follow the fake-provider pattern of
test_stage0_runtime. TUI tests cover both levels: the pure
FullscreenApp key handling and the FullscreenSession busy-reader
thread against a fake curses window (real-terminal key behaviour
is not exercised here).
"""
import copy
import os
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.events.store import EventStore
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.tui import FullscreenApp, FullscreenSession
from styx_harness.workspace.manager import WorkspaceManager

COMMANDS = [("/help", "show slash help"), ("/status", "status"),
            ("/exit", "leave")]


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(text="", calls=None):
    return AssistantTurn(
        text=text, tool_calls=list(calls or []), usage=Usage(),
        finish_reason="tool_calls" if calls else "stop",
        model="fake-native")


class FakeProvider:
    name = "fake_native"

    def __init__(self, turns):
        self.turns = list(turns)
        self.index = 0
        self.seen_messages = []
        # Optional hook(index) run inside complete(), to steer or
        # cancel at an exact point in the turn.
        self.hook = None

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_messages.append(copy.deepcopy(messages))
        index = self.index
        if self.hook is not None:
            self.hook(index)
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Fake provider done.")
        return copy.deepcopy(current)


def make_runtime(tmpdir, provider, config_overrides=None):
    ws_dir = os.path.join(tmpdir, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmpdir, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native")
    for key, value in (config_overrides or {}).items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0,
                            max_output_chars=20000)
    policy = PolicyEngine(workspace.root,
                          ApprovalManager(auto_approve_low=True))
    sessions = SessionManager(data_dir)
    session = sessions.new_session("steering test task")
    memory = JsonMemoryStore(os.path.join(data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(data_dir, "audit.jsonl"))
    runtime = AgentRuntime(config, provider, workspace, terminal,
                           policy, sessions, memory, audit, session)
    return runtime, ws_dir, data_dir, session


def user_contents(messages):
    return [m["content"] for m in messages if m["role"] == "user"]


class RuntimeSteeringTests(unittest.TestCase):
    def test_steers_queued_before_run_delivered_fifo(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([turn("Done.")])
            runtime, _ws, data_dir, session = make_runtime(tmp, provider)
            self.assertTrue(runtime.steer("  first steer  "))
            self.assertTrue(runtime.steer("second steer"))
            self.assertEqual(runtime.pending_steers(),
                             ["first steer", "second steer"])
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(result["pending_steers"], [])
            self.assertEqual(
                user_contents(provider.seen_messages[0]),
                ["steering test task", "first steer", "second steer"])
            store = EventStore(os.path.join(data_dir, "events.sqlite3"))
            events = store.list_events(session["id"])
            queued = [e for e in events if e["type"] == "steer_queued"]
            self.assertEqual([e["payload"]["content"] for e in queued],
                             ["first steer", "second steer"])
            delivered = [e for e in events
                         if e["type"] == "user_message"
                         and e["payload"].get("steer")]
            self.assertEqual(
                [e["payload"]["content"] for e in delivered],
                ["first steer", "second steer"])

    def test_steer_from_another_thread_delivered_at_next_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("", [call("r1", "read", path="a.txt")]),
                turn("Done after steer."),
            ])
            runtime, ws_dir, _data, _session = make_runtime(tmp, provider)
            with open(os.path.join(ws_dir, "a.txt"), "w") as handle:
                handle.write("alpha\n")
            in_provider = threading.Event()
            release = threading.Event()

            def hook(index):
                if index == 0:
                    in_provider.set()
                    release.wait(timeout=10)

            provider.hook = hook
            outcome = {}
            worker = threading.Thread(
                target=lambda: outcome.update(result=runtime.run()))
            worker.start()
            try:
                self.assertTrue(in_provider.wait(timeout=10))
                # The TUI key reader calls steer() exactly like
                # this: another thread, mid provider call.
                self.assertTrue(runtime.steer("focus on a.txt only"))
            finally:
                release.set()
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
            result = outcome["result"]
            self.assertEqual(result["summary"], "Done after steer.")
            self.assertNotIn("focus on a.txt only",
                             user_contents(provider.seen_messages[0]))
            self.assertIn("focus on a.txt only",
                          user_contents(provider.seen_messages[1]))

    def test_steer_at_final_answer_continues_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("First final answer."),
                turn("Steered final answer."),
            ])
            runtime, _ws, _data, _session = make_runtime(tmp, provider)
            provider.hook = lambda index: (
                runtime.steer("also check the tests")
                if index == 0 else None)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertEqual(result["summary"], "Steered final answer.")
            self.assertEqual(provider.index, 2)
            self.assertEqual(
                user_contents(provider.seen_messages[1])[-1],
                "also check the tests")
            roles = [(m["role"], m["content"])
                     for m in result["messages"]
                     if m["role"] in ("user", "assistant")]
            self.assertEqual(roles[-3:], [
                ("assistant", "First final answer."),
                ("user", "also check the tests"),
                ("assistant", "Steered final answer."),
            ])

    def test_empty_and_over_cap_steers_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ws, _data, _session = make_runtime(
                tmp, FakeProvider([turn("Done.")]))
            self.assertFalse(runtime.steer(""))
            self.assertFalse(runtime.steer("   \n "))
            for index in range(AgentRuntime.MAX_PENDING_STEERS):
                self.assertTrue(runtime.steer("steer %d" % index))
            self.assertFalse(runtime.steer("one too many"))
            self.assertEqual(len(runtime.pending_steers()),
                             AgentRuntime.MAX_PENDING_STEERS)

    def test_pending_steers_in_result_on_cancel_and_next_run_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Interrupted answer."),
                turn("Next turn answer."),
            ])
            runtime, _ws, _data, _session = make_runtime(tmp, provider)

            def hook(index):
                if index == 0:
                    runtime.steer("keep this for later")
                    runtime.cancel()

            provider.hook = hook
            result = runtime.run()
            self.assertEqual(result["status"], "stopped")
            self.assertEqual(result["pending_steers"],
                             ["keep this for later"])
            # Ownership transferred: the queue itself is empty.
            self.assertEqual(runtime.pending_steers(), [])
            # Cancellation does not poison the next REPL turn.
            result = runtime.run(task="next task",
                                 messages=result["messages"])
            self.assertEqual(result["status"], "finished")
            self.assertEqual(result["summary"], "Next turn answer.")

    def test_pending_steers_in_result_when_limits_stop_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("", [call("r1", "read", path="a.txt")]),
                turn("Never reached."),
            ])
            runtime, ws_dir, _data, _session = make_runtime(
                tmp, provider, config_overrides={"max_iterations": 1})
            with open(os.path.join(ws_dir, "a.txt"), "w") as handle:
                handle.write("alpha\n")
            provider.hook = lambda index: (
                runtime.steer("undelivered") if index == 0 else None)
            result = runtime.run()
            self.assertEqual(result["status"], "stopped")
            self.assertIn("max_iterations", result["summary"])
            self.assertEqual(result["pending_steers"], ["undelivered"])


def make_app():
    return FullscreenApp(COMMANDS, title="Styx test",
                         status="[styx] mock/demo mode=ask")


def type_text(app, text):
    for char in text:
        app.handle_key(char)


class AppSteeringTests(unittest.TestCase):
    def test_busy_enter_queues_steer_and_shows_count(self):
        app = make_app()
        captured = []
        app.on_steer = lambda text: captured.append(text) or True
        app.set_busy(True)
        # Slash text while busy queues as a plain-text steer; the
        # palette stays hidden so Enter cannot complete a command.
        type_text(app, "/status please")
        self.assertEqual(app.palette_matches(), [])
        self.assertEqual(app.handle_key("enter"),
                         ("steer", "/status please"))
        self.assertEqual(captured, ["/status please"])
        self.assertEqual(app.editor.text, "")
        self.assertEqual(app.queued_count, 1)
        frame = app.frame_text(100, 24)
        self.assertIn("queued: /status please", frame)
        self.assertIn("1 queued", frame)
        self.assertIn("Type to queue a message", frame)
        app.set_busy(False)
        self.assertEqual(app.queued_count, 0)
        self.assertNotIn("1 queued", app.frame_text(100, 24))

    def test_busy_enter_empty_and_refused_keep_composer(self):
        app = make_app()
        app.on_steer = lambda text: False
        app.set_busy(True)
        self.assertIsNone(app.handle_key("enter"))
        type_text(app, "do not lose me")
        self.assertIsNone(app.handle_key("enter"))
        self.assertEqual(app.editor.text, "do not lose me")
        self.assertEqual(app.queued_count, 0)
        self.assertIn("steer queue full", app.frame_text(100, 24))

    def test_busy_esc_and_ctrl_c_interrupt_keep_composer(self):
        app = make_app()
        interrupts = []
        app.on_interrupt = lambda: interrupts.append(True)
        app.set_busy(True)
        type_text(app, "half typed")
        self.assertEqual(app.handle_key("esc"), ("interrupt",))
        self.assertEqual(app.editor.text, "half typed")
        self.assertEqual(app.handle_key("ctrl-c"), ("interrupt",))
        self.assertEqual(app.editor.text, "half typed")
        self.assertEqual(len(interrupts), 2)
        # Ctrl-D never exits mid-turn.
        self.assertIsNone(app.handle_key("ctrl-d"))


class FakeWindow:
    def __init__(self, keys, height=24, width=80):
        self.keys = list(keys)
        self.height, self.width = height, width
        self.drawn = []
        self._lock = threading.Lock()

    def getmaxyx(self):
        return self.height, self.width

    def erase(self):
        self.drawn = []

    def addstr(self, y, x, text, attr=0):
        self.drawn.append((y, x, text, attr))

    def move(self, y, x):
        pass

    def refresh(self):
        pass

    def keypad(self, enabled):
        pass

    def timeout(self, ms):
        self._timeout_ms = ms

    def get_wch(self):
        # Like curses: a blocking read (timeout -1) waits for a
        # key; a timed read raises when no key is ready.
        while True:
            with self._lock:
                if self.keys:
                    return self.keys.pop(0)
            if getattr(self, "_timeout_ms", -1) >= 0:
                raise EOFError("no key ready")
            time.sleep(0.005)

    def feed(self, keys):
        with self._lock:
            self.keys.extend(keys)


def fake_curses():
    module = types.SimpleNamespace()
    names = ("KEY_UP", "KEY_DOWN", "KEY_LEFT", "KEY_RIGHT",
             "KEY_HOME", "KEY_END", "KEY_BACKSPACE", "KEY_DC",
             "KEY_PPAGE", "KEY_NPAGE", "KEY_BTAB", "KEY_RESIZE",
             "KEY_ENTER", "KEY_MOUSE", "ALL_MOUSE_EVENTS",
             "BUTTON1_PRESSED", "BUTTON1_CLICKED",
             "BUTTON4_PRESSED", "BUTTON4_CLICKED",
             "BUTTON5_PRESSED", "BUTTON5_CLICKED",
             "A_BOLD", "A_DIM", "A_REVERSE",
             "COLOR_YELLOW", "COLOR_CYAN", "COLOR_WHITE",
             "COLOR_RED", "COLOR_BLACK")
    for index, name in enumerate(names):
        setattr(module, name, 10000 + index)
    module.noecho = lambda: None
    module.cbreak = lambda: None
    module.nocbreak = lambda: None
    module.echo = lambda: None
    module.endwin = lambda: None
    module.curs_set = lambda value: None
    module.start_color = lambda: None
    module.use_default_colors = lambda: None
    module.init_pair = lambda *args: None
    module.color_pair = lambda number: number << 8
    module.mousemask = lambda mask: None
    module.getmouse = lambda: (0, 10, 5, 0, 0)
    return module


def make_session(keys):
    app = make_app()
    window = FakeWindow(keys)
    session = FullscreenSession(app, window=window,
                                curses_module=fake_curses(),
                                environ={})
    session.start()
    return session, window


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class SessionSteeringTests(unittest.TestCase):
    def test_busy_reader_queues_then_joins_before_read_line(self):
        session, window = make_session(list("steer me\n"))
        captured = []
        session.on_steer = lambda text: captured.append(text) or True
        session.set_busy(True)
        self.assertTrue(wait_until(lambda: captured == ["steer me"]))
        session.set_busy(False)
        self.assertIsNone(session._busy_thread)
        self.assertEqual(session.app.editor.text, "")
        # Keys after the join belong to read_line alone.
        window.feed(list("next prompt\n"))
        self.assertEqual(session.read_line(), "next prompt")
        session.close()

    def test_modal_owns_keyboard_and_reader_resumes(self):
        session, window = make_session([])
        captured = []
        session.on_steer = lambda text: captured.append(text) or True
        session.set_busy(True)
        # The approval key arrives after the modal opens; the
        # busy reader must not eat it into the composer.
        timer = threading.Timer(0.3, window.feed, args=(["1"],))
        timer.start()
        verdict = session.approval_callback(
            "edit a.txt", "/ws", "medium", ["file edit"],
            {"tool": "edit", "path": "a.txt", "diff": "-old\n+new\n"})
        timer.join()
        self.assertIs(verdict, True)
        self.assertEqual(session.app.editor.text, "")
        self.assertEqual(captured, [])
        # Reader resumed after the modal: steering works again.
        window.feed(list("after modal\n"))
        self.assertTrue(wait_until(lambda: captured == ["after modal"]))
        session.set_busy(False)
        session.close()

    def test_queued_count_sync_from_runtime(self):
        session, _window = make_session([])
        session.queued_count_fn = lambda: 3
        session.app.set_busy(True)
        session._sync_queued_count()
        self.assertIn("3 queued", session.app.frame_text(100, 24))
        session.close()


if __name__ == "__main__":
    unittest.main()
