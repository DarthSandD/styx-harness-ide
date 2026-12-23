"""Stage 57: compressed-resume durability + TUI ghost cursor.

Compaction used to live only in memory until the next tool-batch
sync or _finish: a crash during the provider call right after
compaction, or quitting right after a manual /compact, resumed
the full uncompacted history and paid for a second summarizer
call. The compaction event also carried no summary text, so the
summary was unrecoverable from the event log and replay ignored
compaction entirely. Now _maybe_compact syncs the session after
hook-context injection, the report/event carries the redacted
summary text, and replay surfaces compactions explicitly.

Looks: the fullscreen TUI never hid the hardware cursor, so
choice modals (approval cards) left it blinking on the status
row. draw() now toggles curs_set on visibility transitions only.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from styx_harness.compaction import maybe_compact
from styx_harness.events.store import EventStore
from styx_harness.hooks import HookRunner
from styx_harness.sessions.manager import SessionManager
from styx_harness.tui import FullscreenSession, Modal

from test_model_compaction import (
    SummaryProvider, long_conversation, make_runtime, summary_message)
from test_tui_fullscreen import FakeWindow, fake_curses, make_app


def reload_messages(tmp, runtime):
    data_dir = os.path.join(tmp, "data")
    session = SessionManager(data_dir).load(runtime.session["id"])
    return session.get("messages") or []


class CompactResumeTests(unittest.TestCase):
    def test_crash_after_compact_resumes_from_summary(self):
        # No _finish, no further sync: the session file on disk
        # must already hold the compacted conversation.
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(tmp, provider)
            try:
                original = long_conversation()
                runtime._maybe_compact(original, force=True)
            finally:
                runtime.context_engine.close()
            self.assertEqual(len(provider.calls), 1)
            messages = reload_messages(tmp, runtime)
            self.assertTrue(messages)
            self.assertLess(len(messages), len(original))
            self.assertIn("Decided: use read",
                          summary_message(messages))
            text = "\n".join(str(m.get("content") or "")
                             for m in messages)
            self.assertNotIn("conclusion number 0", text)

    def test_report_and_event_carry_summary_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(tmp, provider)
            try:
                compacted = runtime._maybe_compact(
                    long_conversation(), force=True)
                report = runtime.compactions[-1]
                self.assertEqual(report["summary_text"],
                                 summary_message(compacted))
                replay = runtime.event_store.replay(
                    runtime.session["id"])
            finally:
                runtime.context_engine.close()
            self.assertTrue(replay["compacted"])
            self.assertEqual(len(replay["compactions"]), 1)
            entry = replay["compactions"][0]
            self.assertEqual(entry["summary_source"], "model")
            self.assertIn("Decided: use read",
                          entry["summary_text"])

    def test_replay_keeps_transcript_and_flags_compaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(os.path.join(tmp, "events.sqlite3"))
            store.append("s1", "session_started",
                         {"task": "ship it",
                          "system_prompt": "sys"})
            store.append("s1", "assistant_message",
                         {"text": "working"})
            store.append("s1", "compaction", {
                "stage": "summarize", "compacted_messages": 9,
                "summary_source": "extractive",
                "summary_text": "[Compacted conversation "
                                "summary. ...]"})
            replay = store.replay("s1")
            self.assertTrue(replay["compacted"])
            self.assertEqual(
                replay["compactions"][0]["compacted_messages"], 9)
            contents = [m["content"] for m in replay["messages"]]
            self.assertIn("ship it", contents)
            self.assertIn("working", contents)
            plain = store.replay("missing")
            self.assertFalse(plain["compacted"])
            self.assertEqual(plain["compactions"], [])

    def test_prune_only_syncs_without_summary_text(self):
        compacted, report = maybe_compact(
            long_conversation(), window_tokens=8000)
        self.assertIsNotNone(report)
        self.assertEqual(report["stage"], "prune")
        self.assertNotIn("summary_text", report)
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(
                tmp, provider,
                config_overrides={"context_window_tokens": 8000})
            try:
                runtime._maybe_compact(long_conversation())
            finally:
                runtime.context_engine.close()
            self.assertEqual(provider.calls, [])
            messages = reload_messages(tmp, runtime)
            text = "\n".join(str(m.get("content") or "")
                             for m in messages)
            self.assertIn("tool result pruned by compaction", text)

    def test_hook_context_injected_after_compact_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(tmp, provider)
            hooks = HookRunner(cwd=tmp)
            hooks.add_callable("PostCompact", "", lambda p: {
                "additionalContext": "post-compact freeze note"})
            runtime.hooks = hooks
            try:
                runtime._maybe_compact(long_conversation(),
                                       force=True)
            finally:
                runtime.context_engine.close()
            messages = reload_messages(tmp, runtime)
            text = "\n".join(str(m.get("content") or "")
                             for m in messages)
            self.assertIn("post-compact freeze note", text)
            self.assertIn("Decided: use read", text)


class GhostCursorTests(unittest.TestCase):
    def make_recording_session(self):
        calls = []
        curses_module = fake_curses()
        curses_module.curs_set = calls.append
        window = FakeWindow([])
        session = FullscreenSession(
            make_app(), window=window,
            curses_module=curses_module, environ={})
        session.start()
        return session, window, calls

    def test_choice_modal_hides_cursor_once_and_restores(self):
        session, window, calls = self.make_recording_session()
        try:
            session.draw()  # editor frame: cursor visible
            self.assertEqual(calls, [1])
            self.assertIsNotNone(window.cursor)
            session.app.open_modal(Modal(
                kind="choice", title="Approval",
                body=["edit a.txt"],
                choices=[("1", "Approve", True),
                         ("2", "Deny", False)]))
            session.draw()
            session.draw()  # no per-frame churn
            self.assertEqual(calls, [1, 0])
            session.app.close_modal()
            session.draw()
            self.assertEqual(calls, [1, 0, 1])
            self.assertIsNotNone(window.cursor)
        finally:
            session.close()
        # close() restores visibility for the shell.
        self.assertEqual(calls[-1], 1)

    def test_text_modal_keeps_cursor_visible(self):
        session, window, calls = self.make_recording_session()
        try:
            session.app.open_modal(Modal(
                kind="text", title="Answer", body=["question?"]))
            session.draw()
            self.assertEqual(calls, [1])
            self.assertIsNotNone(window.cursor)
        finally:
            session.close()


if __name__ == "__main__":
    unittest.main()
