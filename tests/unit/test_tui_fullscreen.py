try:
    import curses
except Exception:  # Windows has no _curses
    curses = None
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tui import (
    FullscreenApp, FullscreenSession, Modal, PromptEditor,
    display_width, fullscreen_available, fullscreen_unavailable_reason,
    load_history, parse_escape_sequence, render_banner_segments,
    save_history_entries, truncate_display, wrap_display)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMMANDS = [("/help", "show slash help"), ("/memory", "memory"),
            ("/model", "show or switch model"), ("/status", "status"),
            ("/exit", "leave")]


def make_app(**kwargs):
    kwargs.setdefault("title", "Styx test")
    kwargs.setdefault("status", "[styx] mock/demo mode=ask")
    return FullscreenApp(COMMANDS, **kwargs)


def type_text(app, text):
    action = None
    for char in text:
        action = app.handle_key(char)
    return action


class AvailabilityTests(unittest.TestCase):
    class FakeTty:
        def isatty(self):
            return True

    def test_windows_and_env_fallback_reasons(self):
        tty = self.FakeTty()
        self.assertIn("Windows", fullscreen_unavailable_reason(
            platform="win32", environ={}, stdin=tty, stdout=tty,
            curses_module=object()))
        self.assertIn("STYX_TUI=0", fullscreen_unavailable_reason(
            platform="linux", environ={"STYX_TUI": "0"},
            stdin=tty, stdout=tty, curses_module=object()))
        self.assertIn("TERM=dumb", fullscreen_unavailable_reason(
            platform="linux", environ={"TERM": "dumb"},
            stdin=tty, stdout=tty, curses_module=object()))
        self.assertIn("not a TTY", fullscreen_unavailable_reason(
            platform="linux", environ={}, stdin=object(),
            stdout=tty, curses_module=object()))
        self.assertIn("curses", fullscreen_unavailable_reason(
            platform="linux", environ={}, stdin=tty, stdout=tty,
            curses_module=None))
        self.assertTrue(fullscreen_available(
            platform="linux", environ={"TERM": "xterm-256color",
                                       "NO_COLOR": "1"},
            stdin=tty, stdout=tty, curses_module=object()))


class TextHelperTests(unittest.TestCase):
    def test_wrap_and_wide_chars(self):
        rows = wrap_display("alpha beta gamma delta", 11)
        self.assertEqual(rows, ["alpha beta", "gamma delta"])
        self.assertEqual(wrap_display("x" * 25, 10),
                         ["x" * 10, "x" * 10, "x" * 5])
        self.assertEqual(display_width("a你b"), 4)
        self.assertEqual(truncate_display("abcdef", 4), "abc…")
        self.assertEqual(wrap_display("    indented code here", 12)[0],
                         "    indented")


class EditorTests(unittest.TestCase):
    def test_multiline_cursor_and_kills(self):
        editor = PromptEditor()
        editor.insert("first line\nsecond")
        self.assertEqual(editor.cursor_row_col(), (1, 6))
        self.assertTrue(editor.move_up())
        self.assertEqual(editor.cursor_row_col(), (0, 6))
        self.assertFalse(editor.move_up())
        editor.move_word_left()
        self.assertEqual(editor.cursor, 0)
        editor.move_word_right()
        self.assertEqual(editor.cursor, 6)
        editor.kill_to_end()
        self.assertEqual(editor.text, "first \nsecond")
        editor.kill_to_start()
        self.assertEqual(editor.text, "\nsecond")
        editor.cursor = 1
        editor.backspace()
        self.assertEqual(editor.text, "second")
        editor.move_home()
        editor.kill_word_back()  # nothing before cursor: no-op
        self.assertEqual(editor.text, "second")

    def test_history_roundtrip_with_multiline(self):
        editor = PromptEditor(["old task", "multi\nline"])
        editor.insert("draft")
        self.assertTrue(editor.history_prev())
        self.assertEqual(editor.text, "multi\nline")
        self.assertTrue(editor.history_prev())
        self.assertEqual(editor.text, "old task")
        self.assertTrue(editor.history_next())
        self.assertTrue(editor.history_next())
        self.assertEqual(editor.text, "draft")
        editor.remember("draft")
        editor.remember("draft")  # no consecutive duplicate
        self.assertEqual(editor.history.count("draft"), 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "history")
            self.assertTrue(save_history_entries(
                path, ["one", "two\nlines"]))
            self.assertEqual(load_history(path), ["one", "two\nlines"])
            self.assertEqual(load_history(path + ".missing"), [])


class AppTests(unittest.TestCase):
    def test_submit_echoes_and_remembers(self):
        app = make_app()
        type_text(app, "fix the bug")
        self.assertEqual(app.handle_key("enter"),
                         ("submit", "fix the bug"))
        self.assertEqual(app.editor.text, "")
        self.assertEqual(app.editor.history, ["fix the bug"])
        self.assertIn("❯ fix the bug", app.frame_text(80, 20))

    def test_alt_enter_multiline_and_backslash_continuation(self):
        app = make_app()
        type_text(app, "line one")
        app.handle_key("alt-enter")
        type_text(app, "line two")
        frame = app.render_frame(80, 20)
        self.assertIn("line one", frame.text())
        self.assertIn("line two", frame.text())
        self.assertEqual(app.handle_key("enter"),
                         ("submit", "line one\nline two"))
        type_text(app, "continued \\")
        self.assertIsNone(app.handle_key("enter"))
        self.assertEqual(app.editor.text, "continued \n")

    def test_ctrl_c_clears_then_hints_ctrl_d_exits(self):
        app = make_app()
        type_text(app, "draft")
        app.handle_key("ctrl-c")
        self.assertEqual(app.editor.text, "")
        app.handle_key("ctrl-c")
        self.assertIn("Ctrl-D or /exit", app.frame_text(80, 20))
        self.assertEqual(app.handle_key("ctrl-d"), ("exit",))
        type_text(app, "ab")
        app.editor.move_home()
        app.handle_key("ctrl-d")  # delete char when buffer non-empty
        self.assertEqual(app.editor.text, "b")

    def test_palette_filter_navigate_complete(self):
        app = make_app()
        type_text(app, "/me")
        self.assertEqual([name for name, _ in app.palette_matches()],
                         ["/memory"])
        frame = app.frame_text(80, 20)
        self.assertIn("▸ /memory", frame)
        app.handle_key("tab")
        self.assertEqual(app.editor.text, "/memory ")
        self.assertEqual(app.palette_matches(), [])
        app.editor.clear()
        type_text(app, "/m")
        self.assertEqual([name for name, _ in app.palette_matches()],
                         ["/memory", "/model"])
        app.handle_key("down")
        # Enter accepts the highlighted command, does not run it yet.
        self.assertIsNone(app.handle_key("enter"))
        self.assertEqual(app.editor.text, "/model")
        self.assertEqual(app.handle_key("enter"), ("submit", "/model"))
        type_text(app, "/m")
        app.handle_key("esc")
        self.assertEqual(app.palette_matches(), [])
        self.assertEqual(app.editor.text, "/m")

    def test_palette_substring_match(self):
        app = make_app()
        type_text(app, "/tat")
        self.assertEqual([name for name, _ in app.palette_matches()],
                         ["/status"])

    def test_scrollback_streaming_scroll_and_trim(self):
        app = make_app(max_scrollback=30)
        for index in range(25):
            app.append_line("row %02d" % index)
        app.append_text("streamed par", "assistant")
        app.append_text("tial\nnext", "assistant")
        self.assertEqual(app.scrollback[-2].text, "streamed partial")
        self.assertEqual(app.scrollback[-1].text, "next")
        self.assertLessEqual(len(app.scrollback), 30)
        app.render_frame(80, 16)
        self.assertIn("next", app.frame_text(80, 16))
        app.handle_key("pageup")
        frame = app.frame_text(80, 16)
        self.assertIn("scrolled +", frame)
        self.assertNotIn("next", frame)
        app.handle_key("ctrl-end")
        self.assertEqual(app.scroll_offset, 0)
        app.handle_key("ctrl-l")
        self.assertEqual(app.scrollback, [])

    def test_frame_layout_status_busy_and_small_terminal(self):
        app = make_app()
        app.append_line("hello scrollback")
        app.set_busy(True)
        frame = app.render_frame(100, 24)
        self.assertEqual(len(frame.rows), 24)
        text = frame.text()
        # No permanent header hints; identity is banner + title.
        self.assertNotIn("Alt+Enter newline", text)
        self.assertIn("working", text)
        self.assertIn("ctrl+c to interrupt", text)
        self.assertIn("mock/demo", text)
        self.assertIn("❯", text)
        self.assertIsNotNone(frame.cursor)
        small = app.render_frame(30, 6)
        self.assertIn("too small", small.text())
        self.assertIsNone(small.cursor)

    def test_composer_box_placeholder_mode_chip_and_single_hint(self):
        app = make_app(mode="ask")
        app.append_styled(render_banner_segments(
            "0.27.0", "/ws", "mock", "demo", "ask"))
        frame = app.render_frame(100, 26)
        text = frame.text()
        lines = text.split("\n")
        # Boxed composer: rounded rules, side borders, placeholder.
        self.assertTrue(any(line.startswith("╭─") and
                            line.rstrip().endswith("╮")
                            for line in lines[-5:]))
        self.assertIn("│ ❯ Type a task, or / for commands", text)
        self.assertIn("ask mode ─╯", text)
        # The shortcut hint appears exactly once in the whole frame.
        self.assertEqual(text.count("? for shortcuts"), 1)
        # Banner kept its per-part styles in the scrollback.
        styles = {style for row in frame.rows
                  for _text, style in row}
        self.assertIn("banner_title", styles)
        self.assertIn("banner_border", styles)
        self.assertIn("placeholder", styles)
        # Cursor sits on the placeholder's first cell.
        self.assertEqual(frame.cursor[1], 4)
        # Non-default modes get the alert chip style.
        app.set_mode("plan")
        frame = app.render_frame(100, 26)
        chip = [style for row in frame.rows for seg, style in row
                if "plan mode" in seg]
        self.assertEqual(chip, ["mode_alert"])
        # Typing replaces the placeholder (the banner tip keeps the
        # same words, so check the style, not the text).
        type_text(app, "hi")
        frame = app.render_frame(100, 26)
        self.assertNotIn("placeholder",
                         {style for row in frame.rows
                          for _text, style in row})
        self.assertIn("│ ❯ hi", frame.text())

    def test_palette_attached_to_composer_top_rule(self):
        app = make_app(mode="ask")
        type_text(app, "/m")
        frame = app.render_frame(80, 20)
        lines = frame.text().split("\n")
        palette_y = [y for y, line in enumerate(lines)
                     if "/model" in line][0]
        self.assertTrue(lines[palette_y + 1].startswith("╭─"))
        self.assertIn("│ ❯ /m", lines[palette_y + 2])

    def test_busy_status_elapsed_tokens_and_status_right(self):
        app = make_app(mode="ask")
        app.set_busy(True, tokens=1240)
        app.busy_since = time.monotonic() - 75
        text = app.frame_text(100, 20)
        self.assertIn("working · 1m 15s · ctrl+c to interrupt", text)
        self.assertIn("1,240 tok", text)
        self.assertIn("mock/demo", text)
        app.set_busy(False)
        self.assertIsNone(app.busy_since)
        self.assertIn("? for shortcuts", app.frame_text(100, 20))

    def test_modal_inside_composer_box(self):
        app = make_app(mode="ask")
        app.open_modal(Modal(
            kind="choice", title="Approval required (high risk)",
            body=["rm -rf build"],
            choices=[("1", "yes", True), ("2", "no", False)]))
        lines = app.frame_text(80, 20).split("\n")
        title_y = [y for y, line in enumerate(lines)
                   if "Approval required" in line][0]
        self.assertTrue(lines[title_y - 1].startswith("╭─"))
        self.assertTrue(lines[title_y].startswith("│ "))
        self.assertTrue(lines[title_y].rstrip().endswith("│"))

    def test_modal_choice_and_text(self):
        app = make_app()
        modal = app.open_modal(Modal(
            kind="choice", title="Approval required (high risk)",
            body=["rm -rf build"],
            choices=[("1", "yes", True), ("2", "no", False),
                     ("3", "cancel", "cancel")]))
        frame = app.frame_text(80, 20)
        self.assertIn("rm -rf build", frame)
        self.assertIn("[1] yes", frame)
        self.assertEqual(app.handle_key("2"), ("modal", False))
        self.assertTrue(modal.done)
        app.close_modal()
        modal = app.open_modal(Modal(kind="choice", title="t",
                                     choices=[("3", "cancel",
                                               "cancel")]))
        self.assertEqual(app.handle_key("ctrl-c"), ("modal", "cancel"))
        app.close_modal()
        modal = app.open_modal(Modal(kind="text", title="Styx asks",
                                     body=["which one?"]))
        type_text(app, "blue")
        self.assertEqual(app.handle_key("enter"), ("modal", "blue"))

    def test_mouse_wheel_palette_and_editor_click(self):
        app = make_app()
        for index in range(30):
            app.append_line("row %d" % index)
        app.render_frame(80, 20)
        app.handle_mouse(5, 10, "wheel-up")
        self.assertEqual(app.scroll_offset, 3)
        app.handle_mouse(5, 10, "wheel-down")
        self.assertEqual(app.scroll_offset, 0)
        type_text(app, "/m")
        app.render_frame(80, 20)
        palette_y = [y for y, index in
                     app._layout["palette_rows"].items() if index == 1][0]
        app.handle_mouse(palette_y, 4, "click")
        self.assertEqual(app.editor.text, "/model ")
        app.editor.set_text("hello world")
        app.render_frame(80, 20)
        editor_y = list(app._layout["editor_rows"])[0]
        # Composer gutter is "│ ❯ " (4 cells) inside the box.
        app.handle_mouse(editor_y, 4 + 5, "click")
        self.assertEqual(app.editor.cursor, 5)

    def test_paste_and_escape_parsing(self):
        app = make_app()
        app.handle_paste("first\nsecond\r\nthird")
        self.assertEqual(app.editor.text, "first\nsecond\nthird")
        self.assertEqual(parse_escape_sequence(""), "esc")
        self.assertEqual(parse_escape_sequence("\r"), "alt-enter")
        self.assertEqual(parse_escape_sequence("[200~"), "paste-start")
        self.assertEqual(parse_escape_sequence("[5~"), "pageup")
        self.assertEqual(parse_escape_sequence("[1;5C"), "ctrl-right")
        self.assertEqual(parse_escape_sequence("x"), "alt-x")


class FakeWindow:
    def __init__(self, keys, height=24, width=80):
        self.keys = list(keys)
        self.height, self.width = height, width
        self.drawn = []
        self.cursor = None
        self.refreshes = 0

    def getmaxyx(self):
        return self.height, self.width

    def erase(self):
        self.drawn = []

    def addstr(self, y, x, text, attr=0):
        self.drawn.append((y, x, text, attr))

    def move(self, y, x):
        self.cursor = (y, x)

    def refresh(self):
        self.refreshes += 1

    def keypad(self, enabled):
        pass

    def timeout(self, ms):
        pass

    def get_wch(self):
        if not self.keys:
            raise EOFError("no more fake keys")
        key = self.keys.pop(0)
        if isinstance(key, Exception):
            raise key
        return key

    def text(self):
        return "\n".join(item[2] for item in self.drawn)


def fake_curses(mouse_state=0):
    module = types.SimpleNamespace()
    for index, name in enumerate(("KEY_UP", "KEY_DOWN", "KEY_LEFT", "KEY_RIGHT",
                 "KEY_HOME", "KEY_END", "KEY_BACKSPACE", "KEY_DC",
                 "KEY_PPAGE", "KEY_NPAGE", "KEY_BTAB", "KEY_RESIZE",
                 "KEY_ENTER", "KEY_MOUSE", "ALL_MOUSE_EVENTS",
                 "BUTTON1_PRESSED", "BUTTON1_CLICKED",
                 "BUTTON4_PRESSED", "BUTTON4_CLICKED",
                 "BUTTON5_PRESSED", "BUTTON5_CLICKED",
                 "A_BOLD", "A_DIM", "A_REVERSE",
                 "COLOR_YELLOW", "COLOR_CYAN", "COLOR_WHITE",
                 "COLOR_RED", "COLOR_BLACK")):
        setattr(module, name,
                getattr(curses, name, 10000 + index) if curses
                else 10000 + index)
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
    module.getmouse = lambda: (0, 10, 5, 0, mouse_state)
    return module


def make_session(keys, mouse_state=0, **app_kwargs):
    app = make_app(**app_kwargs)
    window = FakeWindow(keys)
    session = FullscreenSession(
        app, window=window, curses_module=fake_curses(mouse_state),
        environ={})
    session.start()
    return session, window


class DriverTests(unittest.TestCase):
    def test_read_line_typing_palette_and_exit(self):
        session, window = make_session(
            list("/me") + ["\t"] + list("inbox") + ["\n"])
        self.assertEqual(session.read_line(), "/memory inbox")
        self.assertIn("/memory", window.text())
        session.close()
        session, _window = make_session(["\x04"])
        with self.assertRaises(EOFError):
            session.read_line()
        session.close()

    def test_alt_enter_and_bracketed_paste(self):
        session, _window = make_session(
            list("one") + ["\x1b", "\r"] + list("two") + ["\n"])
        self.assertEqual(session.read_line(), "one\ntwo")
        session.close()
        paste = list("\x1b[200~alpha\nbeta\x1b[201~")
        session, _window = make_session(paste + ["\n"])
        self.assertEqual(session.read_line(), "alpha\nbeta")
        session.close()

    def test_approval_and_ask_modals(self):
        session, window = make_session(["1"])
        verdict = session.approval_callback(
            "edit a.txt", "/ws", "medium", ["file edit"],
            {"tool": "edit", "path": "a.txt",
             "diff": "-old\n+new\n"})
        self.assertIs(verdict, True)
        self.assertIn("Approval approved: edit a.txt",
                      session.app.frame_text(80, 24))
        scrollback = "\n".join(
            line.text for line in session.app.scrollback)
        self.assertIn("- old", scrollback)  # exact diff kept
        self.assertIn("exact command or key only", scrollback)
        session.close()
        session, _window = make_session(["3"])
        self.assertEqual(session.approval_callback(
            "bash rm x", "/ws", "high", []), "cancel")
        session.close()
        session, _window = make_session(list("2\n"))
        self.assertEqual(session.ask("Pick", ["red", "blue"]), "blue")
        session.close()

    def test_mouse_wheel_resize_and_stdout_capture(self):
        session, _window = make_session(
            [fake_curses().KEY_MOUSE, fake_curses().KEY_RESIZE, "\x04"],
            mouse_state=fake_curses().BUTTON4_PRESSED)
        for index in range(40):
            session.app.append_line("row %d" % index)
        original = sys.stdout
        session.install_stdout()
        try:
            print("captured into scrollback")
            self.assertIsNot(sys.stdout, original)
        finally:
            session.close()
        self.assertIs(sys.stdout, original)
        self.assertIn("captured into scrollback",
                      session.app.frame_text(80, 24))
        session2, _w = make_session(
            [fake_curses().KEY_MOUSE, "\x04"],
            mouse_state=fake_curses().BUTTON4_PRESSED)
        for index in range(40):
            session2.app.append_line("row %d" % index)
        with self.assertRaises(EOFError):
            session2.read_line()
        self.assertGreater(session2.app.scroll_offset, 0)
        session2.close()


class CliWiringTests(unittest.TestCase):
    def test_parser_tui_and_fullscreen_flags(self):
        from styx_harness.cli import build_parser

        args = build_parser().parse_args(["tui"])
        self.assertTrue(args.fullscreen)
        self.assertTrue(args.mouse)
        args = build_parser().parse_args(
            ["repl", "--fullscreen", "--no-mouse"])
        self.assertTrue(args.fullscreen)
        self.assertFalse(args.mouse)
        args = build_parser().parse_args(["repl"])
        self.assertFalse(args.fullscreen)

    def test_tui_falls_back_to_line_repl_without_tty(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "src"),
                       STYX_HOME=os.path.join(tmp, "home"))
            env.pop("STYX_API_KEY", None)
            result = subprocess.run(
                [sys.executable, "-m", "styx_harness.cli", "tui",
                 "--provider", "mock", "--workspace", ws,
                 "--data-dir", os.path.join(tmp, "data")],
                input="/status\n/exit\n", capture_output=True, text=True,
                timeout=60, cwd=REPO, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("using line REPL", result.stderr)
            self.assertIn("Welcome to Styx", result.stdout)



class EffortSteppingTests(unittest.TestCase):
    """Stage 54: Shift+Up/Down steps effort, clamped, idle/busy."""

    def test_escape_sequences(self):
        self.assertEqual(parse_escape_sequence("[1;2A"), "shift-up")
        self.assertEqual(parse_escape_sequence("[1;2B"), "shift-down")

    def test_stepping_ladder_and_clamp(self):
        app = make_app(effort="")
        seen = []
        app.on_effort = seen.append
        for _ in range(7):
            app.handle_key("shift-up")
        self.assertEqual(app.effort, "max")
        self.assertEqual(
            seen, ["low", "medium", "high", "xhigh", "max",
                   "max", "max"])
        for _ in range(7):
            app.handle_key("shift-down")
        self.assertEqual(app.effort, "")

    def test_stepping_busy_and_palette_undisturbed(self):
        app = make_app(effort="medium")
        app.set_busy(True)
        app.handle_key("shift-up")
        self.assertEqual(app.effort, "high")
        app.set_busy(False)
        type_text(app, "/mo")
        selected = app.palette_selected
        app.handle_key("shift-down")
        self.assertEqual(app.effort, "medium")
        self.assertEqual(app.editor.text, "/mo")
        self.assertEqual(app.palette_selected, selected)
        # History browsing is untouched by stepping.
        app.editor.clear()
        app.editor.history = ["earlier"]
        app.handle_key("shift-up")
        self.assertEqual(app.editor.text, "")
        app.handle_key("up")
        self.assertEqual(app.editor.text, "earlier")

if __name__ == "__main__":
    unittest.main()
