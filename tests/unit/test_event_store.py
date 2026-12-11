"""Event store tests: append, hash chain, replay, redaction."""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.events.store import EventStore


class TestEventStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "events.db")
        self.store = EventStore(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _seed(self, session="s1"):
        self.store.append(session, "session_started",
                          {"task": "fix it", "system_prompt": "be careful"},
                          created_at="2026-12-11T00:00:00+00:00",
                          event_id=session + "-1")
        self.store.append(session, "assistant_message",
                          {"text": "", "tool_calls": [
                              {"id": "c1", "name": "read",
                               "arguments": {"path": "a.txt"}}]},
                          created_at="2026-12-11T00:00:01+00:00",
                          event_id=session + "-2")
        self.store.append(session, "tool_result",
                          {"tool_call_id": "c1", "name": "read",
                           "content": "hello"},
                          created_at="2026-12-11T00:00:02+00:00",
                          event_id=session + "-3")
        self.store.append(session, "approval_requested",
                          {"tool": "edit", "path": "a.txt"},
                          created_at="2026-12-11T00:00:03+00:00",
                          event_id=session + "-4")
        self.store.append(session, "approval_resolved",
                          {"tool": "edit", "approved": True},
                          created_at="2026-12-11T00:00:04+00:00",
                          event_id=session + "-5")
        self.store.append(session, "usage",
                          {"input_tokens": 10, "output_tokens": 5,
                           "cost_usd": 0.25},
                          created_at="2026-12-11T00:00:05+00:00",
                          event_id=session + "-6")
        self.store.append(session, "usage",
                          {"input_tokens": 3, "output_tokens": 2,
                           "cost_usd": None},
                          created_at="2026-12-11T00:00:06+00:00",
                          event_id=session + "-7")
        self.store.append(session, "session_finished",
                          {"final_text": "done"},
                          created_at="2026-12-11T00:00:07+00:00",
                          event_id=session + "-8")

    def test_append_hash_chain_and_list(self):
        self._seed()
        events = self.store.list_events("s1")
        self.assertEqual(len(events), 8)
        self.assertEqual(events[0]["prev_hash"], "0" * 64)
        for previous, current in zip(events, events[1:]):
            self.assertEqual(current["prev_hash"], previous["event_hash"])
        self.assertTrue(self.store.verify_chain("s1"))
        after = self.store.list_events("s1", after_seq=events[2]["seq"])
        self.assertEqual(len(after), 5)
        self.assertEqual(after[0]["type"], "approval_requested")

    def test_chains_are_per_session(self):
        self._seed("s1")
        self._seed("s2")
        self.assertTrue(self.store.verify_chain("s1"))
        self.assertTrue(self.store.verify_chain("s2"))
        self.assertEqual(self.store.list_events("s2")[0]["prev_hash"], "0" * 64)

    def test_replay_is_deterministic_projection(self):
        self._seed()
        first = self.store.replay("s1")
        second = self.store.replay("s1")
        self.assertEqual(first, second)
        self.assertEqual(first["event_count"], 8)
        self.assertEqual(first["status"], "finished")
        self.assertEqual(first["final_text"], "done")
        self.assertEqual(first["usage"],
                         {"input_tokens": 13, "output_tokens": 7})
        self.assertAlmostEqual(first["cost_usd"], 0.25)
        self.assertEqual([m["role"] for m in first["messages"]],
                         ["system", "user", "assistant", "tool"])
        self.assertEqual(first["messages"][1]["content"], "fix it")
        self.assertEqual(len(first["tool_calls"]), 1)
        self.assertEqual(len(first["tool_results"]), 1)
        self.assertEqual(len(first["approvals"]), 2)
        self.assertEqual(first["last_hash"],
                         self.store.list_events("s1")[-1]["event_hash"])

    def test_replay_empty_and_stopped(self):
        empty = self.store.replay("missing")
        self.assertEqual(empty["event_count"], 0)
        self.assertEqual(empty["status"], "unknown")
        self.store.append("s9", "session_started", {"task": "x"})
        self.store.append("s9", "session_stopped", {"final_text": "halted"})
        replay = self.store.replay("s9")
        self.assertEqual(replay["status"], "stopped")
        self.assertEqual(replay["final_text"], "halted")

    def test_update_and_delete_are_blocked(self):
        self._seed()
        conn = sqlite3.connect(self.path)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE events SET type = 'x' WHERE session_id = 's1'")
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM events WHERE session_id = 's1'")
            conn.rollback()
        finally:
            conn.close()
        self.assertEqual(len(self.store.list_events("s1")), 8)
        self.assertTrue(self.store.verify_chain("s1"))

    def test_payload_is_redacted_before_storage(self):
        secret = "sk-" + "a" * 20
        event = self.store.append(
            "s1", "user_message",
            {"content": "key is " + secret, "nested": {"token": "token=abc123xyz"}},
        )
        self.assertNotIn(secret, str(event["payload"]))
        stored = self.store.list_events("s1")[0]
        self.assertNotIn(secret, stored["payload_json"])
        self.assertIn("[REDACTED]", stored["payload_json"])
        self.assertTrue(self.store.verify_chain("s1"))

    def test_context_manager(self):
        path = os.path.join(self.tmp.name, "ctx.db")
        with EventStore(path) as store:
            store.append("s1", "session_started", {"task": "x"})
            self.assertEqual(store.replay("s1")["event_count"], 1)


if __name__ == "__main__":
    unittest.main()
