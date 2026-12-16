import io
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tui import (
    StreamPrinter, Theme, make_event_printer, read_multiline,
    render_approval, render_assistant, render_banner, render_diff,
    render_markdown, render_prompt, render_slash, render_tool_card,
    tui_enabled)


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
        self.assertIn("Tips for getting started", text)
        self.assertTrue(text.startswith("╭"))
        self.assertNotIn("\033[", text)
        self.assertIn("\033[", render_banner(
            self.color, "0.14.0", "/ws", "mock", "demo", "ask"))

    def test_prompt_and_assistant(self):
        self.assertEqual(render_prompt(self.plain), "│ ❯ ")
        self.assertIn("\001", render_prompt(self.color))
        self.assertEqual(render_assistant(self.plain, "hi\nthere"),
                         "\u25cf hi\n  there")

    def test_tool_card_and_diff_and_approval(self):
        card = render_tool_card(self.plain, "edit", {"path": "a.py"})
        self.assertEqual(card, "\u25cf Edit(a.py)")
        self.assertIn("\u2514", render_tool_card(
            self.plain, "edit", ok=True, summary="done"))
        self.assertIn("✗ boom", render_tool_card(
            self.plain, "bash", ok=False, summary="boom"))
        diff = render_diff(
            self.color,
            "--- a/a.py\n+++ b/a.py\n@@ -12,2 +12,2 @@\n-old\n+new")
        self.assertIn("12 - old", diff)
        self.assertIn("12 + new", diff)
        self.assertIn("+1 -1", diff)
        self.assertNotIn("a.py", diff)
        self.assertNotIn("a/a.py", diff)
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
        self.assertIn('\u25cf Grep("TODO")', events.getvalue())
        self.assertIn("\u2514", events.getvalue())

    def test_markdown_rendering(self):
        text = render_markdown(
            self.plain,
            "# Fix\nParser **rejects** `empty` input.\n"
            "- one\n1. first\n> note\n"
            "```python\nraise ValueError()\n```\n"
            "see [docs](https://example.com)")
        self.assertIn("Fix", text)
        self.assertIn("Parser rejects empty input.", text)
        self.assertNotIn("**", text)
        self.assertNotIn("`", text)
        self.assertIn("- one", text)
        self.assertIn("1. first", text)
        self.assertIn("python", text)
        self.assertIn("raise ValueError()", text)
        self.assertIn("docs (https://example.com)", text)
        colored = render_markdown(self.color, "**bold** and `code`")
        self.assertIn("\033[", colored)
        self.assertNotIn("**", colored)

    def test_stream_markdown_and_tool_elapsed(self):
        stream = io.StringIO()
        printer = StreamPrinter(self.plain, stream)
        printer.delta("**Hel")
        printer.delta("lo** world\n- item")
        printer.finish()
        self.assertEqual(stream.getvalue(),
                         "\n\u25cf Hello world\n  - item\n")
        card = render_tool_card(self.plain, "bash", ok=True,
                                summary="done", elapsed=2.34)
        self.assertIn("done", card)
        self.assertIn("2.3s", card)
        selected = render_slash(
            self.plain, [("/help", "h"), ("/model", "m")], selected=1)
        self.assertIn("\u25b8 /model", selected)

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
