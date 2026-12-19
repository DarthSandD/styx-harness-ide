"""Next-prompt ghost suggestions in the full-screen TUI (Stage 43).

Mirrors the desktop behaviour: after a finished turn the empty
composer shows a dim predicted next prompt; Tab/Right accepts it
without submitting, Esc dismisses it, typing clears it, Enter on
the empty composer never submits it. Also covers the shared
suggest module and the next_prompt_suggestions setting.
Real-terminal key behaviour is not exercised here.
"""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.config import StyxConfig, apply_config_dict
from styx_harness.settings import UNTRUSTED_BLOCKED_KEYS
from styx_harness.suggest import (
    local_suggestion, predict_messages, sanitize_suggestion,
    suggest_next_prompt)
from styx_harness.tui import FullscreenApp, Modal

COMMANDS = [("/help", "show slash help"), ("/exit", "leave")]
GHOST = "Run the tests and show me the result"


def make_app(**kwargs):
    kwargs.setdefault("title", "Styx test")
    kwargs.setdefault("status", "[styx] mock/demo mode=ask")
    kwargs.setdefault("history", ["fix the tests"])
    return FullscreenApp(COMMANDS, **kwargs)


def ghost_segments(app, width=80, height=20):
    frame = app.render_frame(width, height)
    return frame, [text for row in frame.rows for text, style in row
                   if style == "ghost"]


class SuggestModuleTests(unittest.TestCase):
    def test_local_heuristic_rules(self):
        self.assertEqual(
            local_suggestion("create x", "two tests failing"),
            "Fix the failing tests and rerun them")
        self.assertEqual(
            local_suggestion("add a helper", "Added."),
            "Run the tests and show me the result")
        self.assertEqual(
            local_suggestion("fix the crash", "Fixed."),
            "Verify the fix and check for similar bugs nearby")
        self.assertEqual(
            local_suggestion("explain routing", "It matches."),
            "Show me the relevant code")
        self.assertEqual(
            local_suggestion("polish layout", "Polished."),
            "Continue with the next step and verify it works")

    def test_sanitize(self):
        self.assertEqual(sanitize_suggestion('"Run tests"\nwhy'),
                         "Run tests")
        self.assertEqual(sanitize_suggestion(""), "")
        self.assertEqual(sanitize_suggestion(None), "")
        self.assertEqual(len(sanitize_suggestion("x" * 300)), 140)

    def test_no_provider_is_local(self):
        self.assertEqual(
            suggest_next_prompt(None, "add a helper", "Added."),
            ("Run the tests and show me the result", "local"))

    def test_model_prediction_sanitized(self):
        seen = {}

        class FakeProvider:
            def complete(self, messages, tools):
                seen["messages"] = messages
                seen["tools"] = tools
                return types.SimpleNamespace(
                    text='"Run the full suite"\nand explain')

        self.assertEqual(
            suggest_next_prompt(FakeProvider(), "create x", "done"),
            ("Run the full suite", "model"))
        self.assertEqual(seen["tools"], [])
        self.assertIn("create x", seen["messages"][1]["content"])
        self.assertEqual(
            predict_messages("u", "a")[1]["content"],
            "Last user prompt:\nu\n\nLast assistant reply:\na")

    def test_model_failure_and_empty_fall_back(self):
        class Boom:
            def complete(self, messages, tools):
                raise RuntimeError("route down")

        errors = []
        self.assertEqual(
            suggest_next_prompt(Boom(), "add a test", "done",
                                on_error=errors.append),
            ("Run the tests and show me the result", "local"))
        self.assertEqual(len(errors), 1)

        class Empty:
            def complete(self, messages, tools):
                return types.SimpleNamespace(text="  \n")

        self.assertEqual(
            suggest_next_prompt(Empty(), "add a test", "done"),
            ("Run the tests and show me the result", "local"))


class NextPromptAppTests(unittest.TestCase):
    def test_empty_buffer_ghost_shows_instead_of_placeholder(self):
        app = make_app(mode="ask")
        app.set_next_prompt(GHOST)
        self.assertEqual(app.ghost_text(), GHOST)
        frame, ghost = ghost_segments(app)
        self.assertEqual(ghost, [GHOST])
        self.assertIn("│ ❯ " + GHOST, frame.text())
        self.assertNotIn("Type a task", frame.text())
        # Buffer stays empty; cursor at the ghost's first cell.
        self.assertEqual(app.editor.text, "")
        self.assertEqual(frame.cursor[1], 4)
        # Truncated at the box edge, never wraps.
        frame, ghost = ghost_segments(app, width=40, height=12)
        self.assertEqual(ghost, [GHOST[:34]])
        for line in frame.text().split("\n"):
            self.assertLessEqual(len(line), 40)

    def test_tab_and_right_accept_without_submitting(self):
        for key in ("tab", "right"):
            app = make_app()
            app.set_next_prompt(GHOST)
            self.assertIsNone(app.handle_key(key))
            self.assertEqual(app.editor.text, GHOST)
            self.assertEqual(app.editor.cursor, len(GHOST))
            self.assertEqual(app.ghost_text(), "")

    def test_enter_on_empty_never_submits_ghost(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        self.assertEqual(app.handle_key("enter"), ("submit", ""))
        self.assertEqual(app.editor.text, "")

    def test_esc_dismisses_and_type_delete_does_not_resurrect(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        app.handle_key("esc")
        self.assertEqual(app.ghost_text(), "")
        frame, ghost = ghost_segments(app)
        self.assertEqual(ghost, [])
        self.assertIn("Type a task", frame.text())
        # Typing then deleting back to empty stays dismissed/gone.
        app.handle_key("x")
        app.handle_key("backspace")
        self.assertEqual(app.editor.text, "")
        self.assertEqual(app.ghost_text(), "")

    def test_typing_clears_ghost(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        app.handle_key("r")
        self.assertEqual(app.editor.text, "r")
        app.handle_key("backspace")
        self.assertEqual(app.ghost_text(), "")

    def test_new_suggestion_after_dismissal_shows(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        app.handle_key("esc")
        self.assertEqual(app.ghost_text(), "")
        app.set_next_prompt("Verify the fix and check nearby")
        self.assertEqual(app.ghost_text(),
                         "Verify the fix and check nearby")

    def test_busy_and_modal_suppress(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        app.set_busy(True)
        self.assertEqual(app.ghost_text(), "")
        _frame, ghost = ghost_segments(app)
        self.assertEqual(ghost, [])
        app.set_busy(False)
        self.assertEqual(app.ghost_text(), GHOST)
        app.open_modal(Modal(kind="text", title="Styx asks",
                             body=["which one?"]))
        self.assertEqual(app.ghost_text(), "")
        app.close_modal()
        self.assertEqual(app.ghost_text(), GHOST)

    def test_history_browsing_suppresses_and_clears(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        app.handle_key("up")
        self.assertEqual(app.editor.text, "fix the tests")
        self.assertEqual(app.ghost_text(), "")
        app.handle_key("down")
        self.assertEqual(app.editor.text, "")
        # Browsing retired the ghost; it does not resurrect.
        self.assertEqual(app.ghost_text(), "")

    def test_steer_prefill_and_nonempty_buffer_suppress(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        # Carry-over steer prefill writes the editor directly.
        app.editor.set_text("queued steer text")
        self.assertEqual(app.ghost_text(), "")
        _frame, ghost = ghost_segments(app)
        self.assertEqual(ghost, [])
        # Deleting the prefill back to empty does not resurrect.
        for _ in range(len("queued steer text")):
            app.handle_key("backspace")
        self.assertEqual(app.editor.text, "")
        self.assertEqual(app.ghost_text(), "")

    def test_setting_off_suppresses(self):
        app = make_app(next_prompt_suggestions=False)
        generation = app.set_next_prompt(GHOST)
        self.assertEqual(app.ghost_text(), "")
        self.assertFalse(
            app.apply_next_prompt("model guess", generation))
        _frame, ghost = ghost_segments(app)
        self.assertEqual(ghost, [])
        frame = app.render_frame(80, 20)
        self.assertIn("Type a task", frame.text())

    def test_apply_next_prompt_generation_and_state_checks(self):
        app = make_app()
        generation = app.set_next_prompt(GHOST)
        self.assertTrue(
            app.apply_next_prompt("Run the full suite", generation))
        self.assertEqual(app.ghost_text(), "Run the full suite")
        # Stale generation never applies.
        app.set_next_prompt(GHOST)
        self.assertFalse(
            app.apply_next_prompt("stale", generation))
        self.assertEqual(app.ghost_text(), GHOST)
        # Dismissed: a late model result does not un-dismiss.
        generation = app.set_next_prompt(GHOST)
        app.handle_key("esc")
        self.assertFalse(
            app.apply_next_prompt("late model", generation))
        self.assertEqual(app.ghost_text(), "")
        # Typing first: late result dropped, no resurrection.
        generation = app.set_next_prompt(GHOST)
        app.handle_key("x")
        self.assertFalse(
            app.apply_next_prompt("late model", generation))
        app.handle_key("backspace")
        self.assertEqual(app.ghost_text(), "")
        # Busy: dropped.
        generation = app.set_next_prompt(GHOST)
        app.set_busy(True)
        self.assertFalse(
            app.apply_next_prompt("late model", generation))
        app.set_busy(False)
        self.assertEqual(app.ghost_text(), GHOST)

    def test_submit_retires_ghost(self):
        app = make_app()
        app.set_next_prompt(GHOST)
        app.handle_key("tab")  # accept into composer
        self.assertEqual(app.handle_key("enter"), ("submit", GHOST))
        self.assertEqual(app.ghost_text(), "")


class NextPromptConfigTests(unittest.TestCase):
    def test_default_on_env_and_settings_key(self):
        self.assertTrue(StyxConfig().next_prompt_suggestions)
        with mock.patch.dict(
                os.environ,
                {"STYX_NEXT_PROMPT_SUGGESTIONS": "0"}):
            self.assertFalse(
                StyxConfig.from_env().next_prompt_suggestions)
        with mock.patch.dict(
                os.environ,
                {"STYX_NEXT_PROMPT_SUGGESTIONS": "yes"}):
            self.assertTrue(
                StyxConfig.from_env().next_prompt_suggestions)
        config = apply_config_dict(
            StyxConfig(), {"next_prompt_suggestions": False})
        self.assertFalse(config.next_prompt_suggestions)

    def test_blocked_from_untrusted_workspace_settings(self):
        # A live prediction is a model call per finished turn, so
        # an untrusted repo neither enables nor disables it.
        self.assertIn("next_prompt_suggestions",
                      UNTRUSTED_BLOCKED_KEYS)


if __name__ == "__main__":
    unittest.main()
