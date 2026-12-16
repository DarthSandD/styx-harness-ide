"""OS computer-use tool tests: mock backends only, no real desktop.

Every backend is exercised through an injected runner / which /
module stand-in, so the suite is offline and headless-safe.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tools.computer_use import (
    ComputerOptions, ComputerTool, MockBackend, approval_key_for,
    computer_status, parse_key_combo, select_backend_name, _TINY_PNG)
from styx_harness.tools.registry import build_native_registry
from styx_harness.workspace.manager import WorkspaceManager


class FakeRunner:
    """Records argv; replies from a scripted map by argv prefix."""

    def __init__(self, replies=None):
        self.calls = []
        self.replies = replies or {}

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        for prefix, reply in self.replies.items():
            if tuple(argv[:len(prefix)]) == tuple(prefix):
                if callable(reply):
                    return reply(argv)
                return reply
        return (0, "", "")


def which_of(*names):
    available = set(names)
    return lambda name: ("/usr/bin/" + name) if name in available else None


def make_tool(tmp, backend="mock", runner=None, which=None, **kw):
    options = ComputerOptions(
        workspace=tmp, backend=backend, runner=runner,
        which=which, environ=kw.pop("environ", {"DISPLAY": ":0"}),
        platform_name=kw.pop("platform_name", "Linux"), **kw)
    return ComputerTool(options)


class MockBackendTests(unittest.TestCase):
    def test_all_actions_and_screenshot_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            self.assertEqual(tool.definition.risk_level, "high")
            self.assertFalse(tool.definition.plan_mode_safe)
            self.assertFalse(tool.definition.subagent_inheritable)
            status = tool.execute({"action": "status"})
            self.assertTrue(status.ok, status.error)
            self.assertEqual(status.data["backend"], "mock")
            shot = tool.execute({"action": "screenshot",
                                 "path": "shots/a.png"})
            self.assertTrue(shot.ok, shot.error)
            self.assertTrue(os.path.isfile(
                os.path.join(tmp, "shots", "a.png")))
            self.assertEqual((shot.data["width"], shot.data["height"]),
                             (1, 1))
            for args in ({"action": "mouse_move", "x": 10, "y": 20},
                         {"action": "click", "x": 10, "y": 20,
                          "button": "right", "clicks": 2},
                         {"action": "type", "text": "hello"},
                         {"action": "key", "key": "ctrl+c"},
                         {"action": "window_list"},
                         {"action": "window_focus", "window_id": "101"}):
                result = tool.execute(args)
                self.assertTrue(result.ok, (args, result.error))
            calls = tool.backend.calls
            self.assertIn(("mouse_click", 10, 20, "right", 2), calls)
            self.assertIn(("key", ("ctrl",), "c"), calls)

    def test_dry_run_touches_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            result = tool.execute({"action": "mouse_click", "x": 1,
                                   "y": 2, "dry_run": True})
            self.assertTrue(result.ok)
            self.assertTrue(result.data["dry_run"])
            self.assertEqual(tool.backend.calls, [])
            tool2 = make_tool(tmp, dry_run=True)
            result = tool2.execute({"action": "type", "text": "secret"})
            self.assertTrue(result.data["dry_run"])
            self.assertNotIn("secret", str(result.data))
            self.assertEqual(tool2.backend.calls, [])

    def test_validation_and_blocked_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            for bad in ({"action": "nope"},
                        {"action": "mouse_move", "x": -1, "y": 0},
                        {"action": "mouse_click", "x": 0, "y": 0,
                         "clicks": 9},
                        {"action": "type", "text": ""},
                        {"action": "key", "key": "ctrl+banana"},
                        {"action": "window_focus"}):
                with self.assertRaises(ValueError, msg=str(bad)):
                    tool.validate(bad)
            result = tool.execute({"action": "screenshot",
                                   "path": "../escape.png"})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["kind"], "blocked_path")


class XdotoolTests(unittest.TestCase):
    def test_argv_and_window_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            def shot(argv):
                with open(argv[-1], "wb") as handle:
                    handle.write(_TINY_PNG)
                return (0, "", "")
            runner = FakeRunner({
                ("xdotool", "search"): (0, "111\n222\n", ""),
                ("xdotool", "getwindowname"):
                    lambda argv: (0, "Window %s\n" % argv[-1], ""),
                ("scrot",): shot,
            })
            tool = make_tool(tmp, backend="xdotool", runner=runner,
                             which=which_of("xdotool", "scrot"))
            self.assertTrue(tool.execute(
                {"action": "mouse_click", "x": 5, "y": 6}).ok)
            self.assertIn(["xdotool", "mousemove", "--sync", "5", "6",
                           "click", "--repeat", "1", "1"], runner.calls)
            self.assertTrue(tool.execute(
                {"action": "type", "text": "a; rm -rf /"}).ok)
            # Typed text is one argv element, never shell-parsed.
            self.assertEqual(runner.calls[-1][-1], "a; rm -rf /")
            self.assertTrue(tool.execute(
                {"action": "key", "key": "ctrl+shift+t"}).ok)
            self.assertEqual(runner.calls[-1][-1], "ctrl+shift+t")
            windows = tool.execute({"action": "window_list"})
            self.assertEqual(
                [w["title"] for w in windows.data["windows"]],
                ["Window 111", "Window 222"])
            self.assertTrue(tool.execute(
                {"action": "window_focus", "title": "a.b"}).ok)
            self.assertIn(r"a\.b", runner.calls[-1])
            dry = tool.execute({"action": "screenshot",
                                "dry_run": True})
            self.assertEqual(dry.data["would_run"][0][0], "scrot")

    def test_unavailable_is_honest(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp, backend="xdotool",
                             runner=FakeRunner(), which=which_of())
            status = tool.execute({"action": "status"})
            self.assertTrue(status.ok)
            self.assertFalse(status.data["available"])
            result = tool.execute({"action": "mouse_move",
                                   "x": 0, "y": 0})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["kind"],
                             "backend_unavailable")
            self.assertIn("xdotool", result.error)


class YdotoolTests(unittest.TestCase):
    def test_click_codes_and_key_sequence_and_windows_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner()
            tool = make_tool(tmp, backend="ydotool", runner=runner,
                             which=which_of("ydotool", "grim"),
                             environ={"WAYLAND_DISPLAY": "wayland-1"})
            self.assertTrue(tool.execute(
                {"action": "mouse_click", "x": 3, "y": 4,
                 "button": "right"}).ok)
            self.assertIn(["ydotool", "click", "0xC1"], runner.calls)
            self.assertTrue(tool.execute(
                {"action": "key", "key": "ctrl+c"}).ok)
            self.assertEqual(runner.calls[-1],
                             ["ydotool", "key", "29:1", "46:1",
                              "46:0", "29:0"])
            result = tool.execute({"action": "window_list"})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["kind"], "unsupported")


class CliclickTests(unittest.TestCase):
    def test_argv_and_window_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner({
                ("osascript",): (0, "Editor\tmain.py\n"
                                    "Terminal\tzsh\n", "")})
            tool = make_tool(tmp, backend="cliclick", runner=runner,
                             which=which_of("cliclick", "screencapture",
                                            "osascript"),
                             platform_name="Darwin", environ={})
            self.assertTrue(tool.execute(
                {"action": "mouse_click", "x": 7, "y": 8,
                 "clicks": 2}).ok)
            self.assertEqual(runner.calls[-1], ["cliclick", "dc:7,8"])
            self.assertTrue(tool.execute(
                {"action": "key", "key": "cmd+c"}).ok)
            self.assertEqual(runner.calls[-1],
                             ["cliclick", "kd:cmd", "t:c", "ku:cmd"])
            windows = tool.execute({"action": "window_list"})
            self.assertEqual(windows.data["windows"][0]["app"],
                             "Editor")
            middle = tool.execute({"action": "mouse_click", "x": 0,
                                   "y": 0, "button": "middle"})
            self.assertFalse(middle.ok)
            self.assertEqual(middle.data["kind"], "unsupported")


class PowerShellTests(unittest.TestCase):
    def test_scripts_escape_and_window_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner({
                ("/usr/bin/powershell",): (0, '[{"Id": 42, "ProcessName": '
                                     '"notepad", "MainWindowTitle": '
                                     '"Untitled"}]', "")})
            tool = make_tool(tmp, backend="powershell", runner=runner,
                             which=which_of("powershell"),
                             platform_name="Windows", environ={})
            windows = tool.execute({"action": "window_list"})
            self.assertTrue(windows.ok, windows.error)
            self.assertEqual(windows.data["windows"][0]["id"], "42")
            self.assertTrue(tool.execute(
                {"action": "type", "text": "it's {x} +y"}).ok)
            script = runner.calls[-1][-1]
            self.assertIn("it''s", script)       # PS quote doubled
            self.assertIn("{{}x{}}", script)     # SendKeys braces
            self.assertIn("{+}", script)
            self.assertTrue(tool.execute(
                {"action": "key", "key": "ctrl+c"}).ok)
            self.assertIn("SendWait('^(c)')", runner.calls[-1][-1])
            win = tool.execute({"action": "key", "key": "super+r"})
            self.assertFalse(win.ok)
            self.assertEqual(win.data["kind"], "unsupported")
            dry = tool.execute({"action": "type", "text": "hunter2",
                                "dry_run": True})
            self.assertNotIn("hunter2", str(dry.data))


class PyAutoGuiTests(unittest.TestCase):
    def test_injected_module(self):
        calls = []

        class FakeWindow:
            title = "Editor"
            _hWnd = 99

            def activate(self):
                calls.append(("activate",))

        class FakeModule:
            @staticmethod
            def moveTo(x, y):
                calls.append(("moveTo", x, y))

            @staticmethod
            def click(x, y, button, clicks):
                calls.append(("click", x, y, button, clicks))

            @staticmethod
            def write(text):
                calls.append(("write", text))

            @staticmethod
            def hotkey(*names):
                calls.append(("hotkey", names))

            @staticmethod
            def press(name):
                calls.append(("press", name))

            @staticmethod
            def getAllWindows():
                return [FakeWindow()]

            @staticmethod
            def screenshot(path):
                with open(path, "wb") as handle:
                    handle.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp, backend="pyautogui",
                             pyautogui_module=FakeModule)
            for args in ({"action": "mouse_move", "x": 1, "y": 2},
                         {"action": "mouse_click", "x": 1, "y": 2},
                         {"action": "type", "text": "hi"},
                         {"action": "key", "key": "ctrl+shift+t"},
                         {"action": "window_list"},
                         {"action": "window_focus", "title": "edit"},
                         {"action": "screenshot", "path": "s.png"}):
                result = tool.execute(args)
                self.assertTrue(result.ok, (args, result.error))
            self.assertIn(("hotkey", ("ctrl", "shift", "t")), calls)
            self.assertIn(("activate",), calls)


class SelectionAndApprovalTests(unittest.TestCase):
    def test_auto_selection(self):
        base = dict(workspace=".", environ={})
        self.assertEqual(select_backend_name(ComputerOptions(
            platform_name="Darwin", which=which_of("cliclick"),
            **base)), "cliclick")
        self.assertEqual(select_backend_name(ComputerOptions(
            platform_name="Darwin", which=which_of(), **base)),
            "pyautogui")
        self.assertEqual(select_backend_name(ComputerOptions(
            platform_name="Windows", which=which_of(), **base)),
            "powershell")
        self.assertEqual(select_backend_name(ComputerOptions(
            platform_name="Linux", which=which_of("ydotool"),
            workspace=".", environ={"WAYLAND_DISPLAY": "w"})),
            "ydotool")
        self.assertEqual(select_backend_name(ComputerOptions(
            platform_name="Linux", which=which_of("xdotool"),
            workspace=".", environ={"DISPLAY": ":0"})), "xdotool")
        status = computer_status(ComputerOptions(
            backend="mock", workspace="."))
        self.assertTrue(status["available"])
        self.assertEqual(status["risk_level"], "high")

    def test_approval_key_hides_typed_text(self):
        key = approval_key_for({"action": "type", "text": "hunter2"})
        self.assertNotIn("hunter2", key)
        self.assertTrue(key.startswith("computer type sha256:"))
        self.assertNotEqual(
            key, approval_key_for({"action": "type",
                                   "text": "hunter3"}))
        self.assertEqual(parse_key_combo("cmd+shift+p"),
                         (["super", "shift"], "p"))

    def test_registry_registration_is_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = WorkspaceManager(tmp)
            plain = build_native_registry(workspace, None)
            self.assertNotIn("computer", plain.names())
            with_computer = build_native_registry(
                workspace, None,
                computer_options=ComputerOptions(workspace=tmp,
                                                 backend="mock"))
            self.assertIn("computer", with_computer.names())
            definition = with_computer.get("computer").definition
            self.assertEqual(definition.risk_level, "high")


if __name__ == "__main__":
    unittest.main()


class RuntimeGateTests(unittest.TestCase):
    """computer tool through AgentRuntime: approval is mandatory."""

    def _runtime(self, tmp, turns, **config_kw):
        import copy as _copy
        from styx_harness.agent.runtime import AgentRuntime
        from styx_harness.config import StyxConfig
        from styx_harness.logging.audit import AuditLogger
        from styx_harness.memory.json_store import JsonMemoryStore
        from styx_harness.models.base import (
            AssistantTurn, ToolCall, Usage)
        from styx_harness.policy.approvals import ApprovalManager
        from styx_harness.policy.engine import PolicyEngine
        from styx_harness.sessions.manager import SessionManager
        from styx_harness.tools.terminal import TerminalTool

        class Provider:
            name = "fake"

            def __init__(self):
                self.turns = list(turns)
                self.index = 0
                self.seen_tools = []

            def complete(self, messages, tools=None,
                         on_text_delta=None):
                self.seen_tools.append(_copy.deepcopy(tools or []))
                if self.index < len(self.turns):
                    current = self.turns[self.index]
                    self.index += 1
                else:
                    current = AssistantTurn(
                        text="done", tool_calls=[], usage=Usage(),
                        finish_reason="stop", model="fake")
                return _copy.deepcopy(current)

        def turn(calls):
            return AssistantTurn(
                text="", tool_calls=[
                    ToolCall(id=str(i), name="computer",
                             arguments=args)
                    for i, args in enumerate(calls)],
                usage=Usage(), finish_reason="tool_calls",
                model="fake")

        ws_dir = os.path.join(tmp, "ws")
        os.makedirs(ws_dir, exist_ok=True)
        data_dir = os.path.join(tmp, "data")
        config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                            provider="fake", model="fake",
                            computer_enabled=True,
                            computer_backend="mock")
        for key, value in config_kw.items():
            setattr(config, key, value)
        workspace = WorkspaceManager(ws_dir)
        terminal = TerminalTool(workspace, timeout_seconds=5)
        policy = PolicyEngine(
            workspace.root,
            ApprovalManager(auto_approve_low=True,
                            auto_approve_medium=True,
                            auto_approve_high=True))
        sessions = SessionManager(data_dir)
        runtime = AgentRuntime(
            config, Provider(), workspace, terminal, policy,
            sessions,
            JsonMemoryStore(os.path.join(data_dir, "memory.json")),
            AuditLogger(os.path.join(data_dir, "audit.jsonl")),
            sessions.new_session("computer gate test"))
        return runtime, turn

    def test_status_and_dry_run_free_real_actions_high_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, turn = self._runtime(tmp, [])
            runtime.provider.turns = [
                turn([{"action": "status"}]),
                turn([{"action": "mouse_click", "x": 1, "y": 2,
                       "dry_run": True}]),
                turn([{"action": "mouse_click", "x": 1, "y": 2}]),
                turn([{"action": "type", "text": "hunter2"}]),
            ]
            approvals = []

            def approve(key, cwd, risk, reasons, detail=None):
                approvals.append((key, risk, reasons))
                return True

            runtime.approval_callback = approve
            result = runtime.run(task="use the desktop")
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            names = [t["function"]["name"]
                     for t in runtime.provider.seen_tools[0]]
            self.assertIn("computer", names)
            # Only the two real actions asked, both high risk, and
            # the typed secret appears in neither key nor reasons.
            self.assertEqual(len(approvals), 2)
            self.assertTrue(all(risk == "high"
                                for _k, risk, _r in approvals))
            self.assertNotIn("hunter2", str(approvals))

    def test_blocked_without_callback_and_in_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, turn = self._runtime(tmp, [])
            runtime.provider.turns = [
                turn([{"action": "mouse_click", "x": 1, "y": 2}])]
            result = runtime.run(task="click")
            runtime.close()
            self.assertTrue(any("approval required" in failure
                                for failure in result["failures"]),
                            result)
        with tempfile.TemporaryDirectory() as tmp:
            runtime, turn = self._runtime(
                tmp, [], permission_mode="plan")
            runtime.provider.turns = [
                turn([{"action": "mouse_click", "x": 1, "y": 2}])]
            runtime.approval_callback = lambda *a, **k: True
            result = runtime.run(task="click")
            runtime.close()
            self.assertTrue(any("plan mode" in failure
                                for failure in result["failures"]),
                            result)
