import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tui import (
    Theme, render_banner, render_final, render_run_footer,
    render_run_header)


class LooksTests(unittest.TestCase):
    def setUp(self):
        self.plain = Theme(enabled=False, ascii=False)

    def test_run_header_is_two_lines_not_a_dump(self):
        text = render_run_header(self.plain, "0.33.0", "demo", "mock",
                                 "ask", "/ws/demo")
        self.assertEqual(len(text.splitlines()), 2)
        self.assertIn("Styx", text)
        self.assertIn("demo", text)
        self.assertNotIn("Provider:", text)
        self.assertNotIn("Profile:", text)

    def test_final_omits_empty_facts(self):
        text = render_final(self.plain, "Done.",
                            files="none detected by workspace diff",
                            commands=[], failures=[])
        self.assertEqual(text, "\u25cf Done.")
        rich = render_final(self.plain, "Done.",
                            files="changed or created: a.py",
                            commands=["pytest -q"], failures=["boom"])
        self.assertIn("a.py", rich)
        self.assertIn("ran: pytest -q", rich)
        self.assertIn("\u2717 boom", rich)

    def test_footer_omits_unknown_cost_and_zero_usage(self):
        text = render_run_footer(self.plain, "finished", 0, {},
                                 False, 0.0, "abc123def4567")
        self.assertIn("\u2713 done", text)
        self.assertIn("session abc123def456", text)
        self.assertNotIn("unknown", text)
        self.assertNotIn("tokens", text)
        rich = render_run_footer(self.plain, "finished", 3,
                                 {"total_tokens": 12345},
                                 True, 0.0123, "abc")
        self.assertIn("3 tools", rich)
        self.assertIn("12.3k tokens", rich)
        self.assertIn("$0.0123", rich)

    def test_banner_mark_no_crude_boat(self):
        text = render_banner(self.plain, "0.33.0", "/ws", "mock",
                             "demo", "ask", "default")
        self.assertNotIn("_o_o_", text)
        self.assertNotIn("~~~~~~~~~~~", text)
        self.assertIn("~ ~ ~", text)


if __name__ == "__main__":
    unittest.main()
