"""Ghost-text autocomplete in the full-screen TUI composer.

Covers the pure suggestion computation plus FullscreenApp key
handling and rendering: history prefix completion, the ghost
mirroring the slash palette's highlighted row, Right/Tab accept,
Esc dismiss, busy/modal suppression, and box-edge truncation.
Real-terminal key behaviour is not exercised here.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tui import FullscreenApp, Modal, ghost_suggestion

COMMANDS = [("/help", "show slash help"), ("/memory", "memory"),
            ("/model", "show or switch model"), ("/status", "status"),
            ("/exit", "leave")]
HISTORY = ["fix the parser bug", "fix the tests",
           "deploy to staging", "multi\nline entry"]


def make_app(**kwargs):
    kwargs.setdefault("title", "Styx test")
    kwargs.setdefault("status", "[styx] mock/demo mode=ask")
    kwargs.setdefault("history", list(HISTORY))
    return FullscreenApp(COMMANDS, **kwargs)


def type_text(app, text):
    for char in text:
        app.handle_key(char)


class SuggestionTests(unittest.TestCase):
    def test_history_most_recent_prefix_wins(self):
        self.assertEqual(
            ghost_suggestion("fix the ", 8, HISTORY), "tests")
        self.assertEqual(
            ghost_suggestion("fix the p", 9, HISTORY), "arser bug")
        self.assertEqual(
            ghost_suggestion("deploy", 6, HISTORY), " to staging")

    def test_no_suggestion_cases(self):
        self.assertEqual(ghost_suggestion("", 0, HISTORY), "")
        self.assertEqual(ghost_suggestion("nope", 4, HISTORY), "")
        # Exact history entry: nothing left to suggest.
        self.assertEqual(
            ghost_suggestion("fix the tests", 13, HISTORY), "")
        # Cursor not at end, and multiline buffers, never complete.
        self.assertEqual(ghost_suggestion("fix", 2, HISTORY), "")
        self.assertEqual(
            ghost_suggestion("fix\nthe", 7, HISTORY), "")
        # Multiline history entries are skipped, not flattened.
        self.assertEqual(ghost_suggestion("multi", 5, HISTORY), "")
        self.assertEqual(ghost_suggestion("fix", 3, []), "")

    def test_slash_position_uses_names_not_history(self):
        names = [name for name, _desc in COMMANDS]
        self.assertEqual(
            ghost_suggestion("/me", 3, HISTORY, names), "mory")
        self.assertEqual(
            ghost_suggestion("/m", 2, HISTORY, names), "emory")
        # No matching command: no history fallback in this position.
        self.assertEqual(
            ghost_suggestion("/fix", 4, HISTORY, names), "")
        # Past the command name (space typed) history takes over.
        self.assertEqual(
            ghost_suggestion("/memory ", 8,
                             ["/memory show inbox"]), "show inbox")


class AppGhostTests(unittest.TestCase):
    def test_render_dim_ghost_cursor_after_real_text(self):
        app = make_app(mode="ask")
        type_text(app, "fix the p")
        self.assertEqual(app.ghost_text(), "arser bug")
        frame = app.render_frame(80, 20)
        ghost = [text for row in frame.rows for text, style in row
                 if style == "ghost"]
        self.assertEqual(ghost, ["arser bug"])
        self.assertIn("│ ❯ fix the parser bug", frame.text())
        # Cursor sits after the typed text, on the ghost's first
        # cell, not after the suggestion.
        self.assertEqual(frame.cursor[1], 4 + len("fix the p"))
        # The buffer itself never contains the ghost.
        self.assertEqual(app.editor.text, "fix the p")

    def test_ghost_never_submitted(self):
        app = make_app()
        type_text(app, "deploy")
        self.assertEqual(app.ghost_text(), " to staging")
        self.assertEqual(app.handle_key("enter"),
                         ("submit", "deploy"))

    def test_right_and_tab_accept(self):
        app = make_app()
        type_text(app, "fix the p")
        app.handle_key("right")
        self.assertEqual(app.editor.text, "fix the parser bug")
        self.assertEqual(app.editor.cursor, len(app.editor.text))
        self.assertEqual(app.ghost_text(), "")
        app.editor.clear()
        type_text(app, "deploy")
        app.handle_key("tab")
        self.assertEqual(app.editor.text, "deploy to staging")
        # Tab with no ghost keeps inserting spaces.
        app.editor.clear()
        type_text(app, "zz")
        app.handle_key("tab")
        self.assertEqual(app.editor.text, "zz    ")

    def test_right_mid_text_is_plain_cursor_move(self):
        app = make_app()
        type_text(app, "fix the p")
        app.editor.move_home()
        self.assertEqual(app.ghost_text(), "")
        app.handle_key("right")
        self.assertEqual(app.editor.cursor, 1)
        self.assertEqual(app.editor.text, "fix the p")

    def test_esc_dismisses_then_edits_recompute(self):
        app = make_app()
        type_text(app, "deploy")
        app.handle_key("esc")
        # Text kept, ghost gone; a second Esc clears as before.
        self.assertEqual(app.editor.text, "deploy")
        self.assertEqual(app.ghost_text(), "")
        app.handle_key("backspace")
        self.assertEqual(app.ghost_text(), "y to staging")
        app.handle_key("esc")
        self.assertEqual(app.ghost_text(), "")
        # Typing a matching character brings a fresh suggestion.
        app.handle_key("y")
        self.assertEqual(app.editor.text, "deploy")
        self.assertEqual(app.ghost_text(), " to staging")
        app.handle_key("esc")
        app.handle_key("esc")
        self.assertEqual(app.editor.text, "")

    def test_non_matching_keystroke_updates(self):
        app = make_app()
        type_text(app, "fix the ")
        self.assertEqual(app.ghost_text(), "tests")
        app.handle_key("p")
        self.assertEqual(app.ghost_text(), "arser bug")
        app.handle_key("z")
        self.assertEqual(app.ghost_text(), "")

    def test_palette_ghost_mirrors_selection(self):
        app = make_app()
        type_text(app, "/m")
        self.assertTrue(app.palette_visible())
        self.assertEqual(app.ghost_text(), "emory")
        app.handle_key("down")
        self.assertEqual(app.ghost_text(), "odel")
        # Right accepts the highlighted command, no trailing space;
        # Enter then runs it (palette selection equals buffer).
        app.handle_key("right")
        self.assertEqual(app.editor.text, "/model")
        self.assertEqual(app.ghost_text(), "")
        self.assertEqual(app.handle_key("enter"), ("submit", "/model"))

    def test_palette_tab_and_esc_unchanged(self):
        app = make_app()
        type_text(app, "/me")
        app.handle_key("tab")
        self.assertEqual(app.editor.text, "/memory ")
        app.editor.clear()
        type_text(app, "/m")
        app.handle_key("esc")
        # Dismissing the palette dismisses its ghost too.
        self.assertEqual(app.palette_matches(), [])
        self.assertEqual(app.ghost_text(), "")
        self.assertEqual(app.editor.text, "/m")

    def test_substring_palette_match_shows_no_ghost(self):
        app = make_app()
        type_text(app, "/tat")
        self.assertEqual([name for name, _ in app.palette_matches()],
                         ["/status"])
        self.assertEqual(app.ghost_text(), "")

    def test_busy_and_modal_suppression(self):
        app = make_app()
        type_text(app, "deploy")
        app.set_busy(True)
        self.assertEqual(app.ghost_text(), "")
        frame = app.render_frame(80, 20)
        self.assertNotIn("ghost",
                         {style for row in frame.rows
                          for _text, style in row})
        # Right while busy is a plain cursor key (already at end).
        app.handle_key("right")
        self.assertEqual(app.editor.text, "deploy")
        app.set_busy(False)
        self.assertEqual(app.ghost_text(), " to staging")
        app.open_modal(Modal(kind="text", title="Styx asks",
                             body=["which one?"]))
        self.assertEqual(app.ghost_text(), "")
        app.close_modal()
        self.assertEqual(app.ghost_text(), " to staging")

    def test_history_browsing_suppresses_ghost(self):
        app = make_app(history=["fix the tests",
                                "fix the tests again"])
        app.handle_key("up")
        self.assertEqual(app.editor.text, "fix the tests again")
        app.handle_key("up")
        self.assertEqual(app.editor.text, "fix the tests")
        self.assertEqual(app.ghost_text(), "")
        app.handle_key("down")
        app.handle_key("down")
        self.assertEqual(app.editor.text, "")

    def test_multiline_buffer_no_ghost(self):
        app = make_app()
        type_text(app, "fix the p")
        app.handle_key("alt-enter")
        type_text(app, "second")
        self.assertEqual(app.ghost_text(), "")

    def test_truncation_at_box_edge(self):
        app = make_app(history=["a" + "x" * 200])
        type_text(app, "a")
        frame = app.render_frame(40, 12)
        ghost = [text for row in frame.rows for text, style in row
                 if style == "ghost"]
        # avail = 40 - gutter 4 - right 2 = 34; typed "a" leaves 33.
        self.assertEqual(ghost, ["x" * 33])
        for line in frame.text().split("\n"):
            self.assertLessEqual(len(line), 40)
        editor_line = [line for line in frame.text().split("\n")
                       if "❯ a" in line][0]
        self.assertTrue(editor_line.rstrip().endswith("│"))
        # Accepting still inserts the full, untruncated suffix.
        app.handle_key("right")
        self.assertEqual(app.editor.text, "a" + "x" * 200)

    def test_session_history_feeds_ghost(self):
        app = make_app(history=[])
        type_text(app, "ship the release")
        app.handle_key("enter")
        type_text(app, "ship")
        self.assertEqual(app.ghost_text(), " the release")


if __name__ == "__main__":
    unittest.main()
