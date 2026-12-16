import io
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tui import (
    StreamPrinter, Theme, make_event_printer, read_multiline,
    render_approval, render_assistant, render_banner, render_diff,
    render_prompt, render_slash, render_tool_card, tui_enabled)


class TuiTests(unittest.TestCase):
    def setUp(self):
        self.plain = Theme(enabled=False, ascii=False)
        self.color = Theme(enabled=True, ascii=False)

    def test_banner_box_and_facts(self):
        text = render_banner(self.plain, "0.14.0", "/ws", "mock",
                             "demo", "ask", "default")
        self.assertIn("Welcome to Styx", text)
        self.assertIn("v0.14.0", text)
        self.assertIn("mock", text)
        self.assertIn("/ws", text)
        self.assertIn("/help for commands", text)
        self.assertTrue(text.startswith("╭"))
        self.assertNotIn("\033[", text)
        self.assertIn("\033[", render_banner(
            self.color, "0.14.0", "/ws", "mock", "demo", "ask"))

    def test_prompt_and_assistant(self):
        self.assertEqual(render_prompt(self.plain), "❯ ")
        self.assertIn("\001", render_prompt(self.color))
        self.assertEqual(render_assistant(self.plain, "hi\nthere"),
                         "\u25cf hi\n  there")

    def test_tool_card_and_diff_and_approval(self):
        card = render_tool_card(self.plain, "edit", {"path": "a.py"})
        self.assertEqual(card, "\u25cf edit(a.py)")
        self.assertIn("✓", render_tool_card(
            self.plain, "edit", ok=True))
        self.assertIn("✗ boom", render_tool_card(
            self.plain, "bash", ok=False, summary="boom"))
        diff = render_diff(self.color, "-old\n+new\n@@ -1 +1 @@")
        self.assertIn("-old", diff)
        self.assertIn("+new", diff)
        self.assertIn("48;2;", diff)
        approval = render_approval(
            self.plain, "edit a.py", "/ws", "medium", ["file edit"],
            {"tool": "edit", "path": "a.py", "diff": "-old\n+new"})
        self.assertIn("Approval required (medium risk)", approval)
        self.assertIn("exact command or key only", approval)

    def test_slash_and_stream_and_events(self):
        self.assertIn("/help", render_slash(
            self.plain, [("/help", "show help")]))
        stream = io.StringIO()
        printer = StreamPrinter(self.plain, stream)
        printer.delta("Hel")
        printer.delta("lo")
        printer.finish()
        self.assertEqual(stream.getvalue(), "\n\u25cf Hello\n")
        events = io.StringIO()
        on_event = make_event_printer(self.plain, events)
        on_event({"type": "tool_call", "name": "grep",
                  "args": {"pattern": "TODO"}})
        on_event({"type": "tool_result", "name": "grep", "ok": True})
        self.assertIn("\u25cf grep(TODO)", events.getvalue())
        self.assertIn("\u2514 \u2713", events.getvalue())

    def test_multiline_and_env_gates(self):
        answers = iter(["first \\", "second"])
        self.assertEqual(
            read_multiline("❯ ", input_fn=lambda prompt: next(answers)),
            "first \nsecond")
        old = os.environ.get("STYX_TUI")
        os.environ["STYX_TUI"] = "0"
        try:
            self.assertFalse(tui_enabled(io.StringIO()))
        finally:
            if old is None:
                os.environ.pop("STYX_TUI", None)
            else:
                os.environ["STYX_TUI"] = old


if __name__ == "__main__":
    unittest.main()
