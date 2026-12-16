import os
import sys
import unittest

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.checkpoints import Checkpoint
from styx_harness.rewind import (
    RewindError, parse_rewind_args, prune_stale_points,
    render_picker, resolve_target, rewind_conversation)


def item(cid, label="x"):
    return Checkpoint(id=cid, label=label,
                      created_at="2026-12-16T20:00:00", files=1)


ITEMS = [item("aaaa1111bbbb"), item("aaaa2222cccc"),
         item("dddd3333eeee")]
MESSAGES = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "first task"},
    {"role": "assistant", "content": "done first"},
    {"role": "user", "content": "second task"},
    {"role": "assistant", "content": "",
     "tool_calls": [{"id": "c1", "type": "function",
                     "function": {"name": "write",
                                  "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1",
     "content": '{"ok": true}'},
    {"role": "assistant", "content": "done second"},
]


class ResolveTests(unittest.TestCase):
    def test_number_prefix_and_full_id(self):
        self.assertEqual(resolve_target(ITEMS, "2").id,
                         "aaaa2222cccc")
        self.assertEqual(resolve_target(ITEMS, "dddd").id,
                         "dddd3333eeee")
        self.assertEqual(resolve_target(ITEMS, "aaaa1111bbbb").id,
                         "aaaa1111bbbb")

    def test_ambiguous_and_unknown_and_range(self):
        with self.assertRaises(RewindError):
            resolve_target(ITEMS, "aaaa")
        with self.assertRaises(RewindError):
            resolve_target(ITEMS, "zzzz")
        with self.assertRaises(RewindError):
            resolve_target(ITEMS, "9")

    def test_parse_args(self):
        self.assertEqual(parse_rewind_args(""), ("", "both"))
        self.assertEqual(parse_rewind_args("2"), ("2", "both"))
        self.assertEqual(parse_rewind_args("2 code"), ("2", "code"))
        self.assertEqual(parse_rewind_args("ab summary"),
                         ("ab", "summary"))
        with self.assertRaises(RewindError):
            parse_rewind_args("code")
        with self.assertRaises(RewindError):
            parse_rewind_args("2 sideways")

    def test_picker_shows_numbers_and_points(self):
        text = render_picker(ITEMS, {"aaaa1111bbbb": 3})
        self.assertIn("[1] aaaa1111bbbb", text)
        self.assertIn("message 3", text)
        self.assertIn("not recorded", text)
        self.assertEqual(render_picker([], {}), "no checkpoints")


class ConversationTests(unittest.TestCase):
    def test_truncate_to_point(self):
        new, dropped = rewind_conversation(
            MESSAGES, {"x": 3}, "x", "conversation")
        self.assertEqual([m["content"] for m in new],
                         ["sys", "first task", "done first"])
        self.assertEqual(dropped, 4)

    def test_before_batch_point_normalizes_before_tool_turn(self):
        # Point 5 sits after the assistant tool call, before its
        # result (the before-batch checkpoint shape). Rewind must
        # land before that turn, not fabricate an interrupted
        # result for a call that did complete.
        new, dropped = rewind_conversation(
            MESSAGES, {"x": 5}, "x", "conversation")
        self.assertEqual(new[-1]["content"], "second task")
        self.assertEqual(dropped, 3)
        self.assertFalse(any(m.get("tool_calls") for m in new))

    def test_prune_stale_points(self):
        mapping = {"a": 3, "b": 12, "c": True, "d": "x"}
        self.assertEqual(prune_stale_points(mapping, 5),
                         {"a": 3})

    def test_summary_replaces_tail(self):
        new, dropped = rewind_conversation(
            MESSAGES, {"x": 3}, "x", "summary")
        self.assertEqual(dropped, 4)
        self.assertIn("Rewind summary", new[-1]["content"])
        self.assertIn("second task", new[-1]["content"])

    def test_missing_point_refuses_never_guesses(self):
        with self.assertRaises(RewindError):
            rewind_conversation(MESSAGES, {}, "x", "conversation")

    def test_out_of_range_and_empty_refuse(self):
        with self.assertRaises(RewindError):
            rewind_conversation(MESSAGES, {"x": 99}, "x",
                                "conversation")
        with self.assertRaises(RewindError):
            rewind_conversation([], {"x": 0}, "x", "conversation")
        with self.assertRaises(RewindError):
            rewind_conversation(MESSAGES, {"x": 0}, "x",
                                "conversation")


if __name__ == "__main__":
    unittest.main()
