"""Stage 58: faster session search (Hermes 1.0.8 delta) + MCP page.

First FTS sync used to commit per row through a fresh connection
(~50s for 50k events) and browse materialised every event of every
listed session to extract task/status. Sync is now chunked
transactions (inserts + last_seq commit together, so crash-resume
and concurrent syncers cannot duplicate index rows) and browse
fetches only started/terminal rows for the page. Looks: desktop
MCP page gets the chat measure, section hierarchy, server cards,
and aligned prompt/tool rows instead of a 1200px sprawl.
"""
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import styx_harness.session_search as search_mod
from styx_harness.events.store import EventStore, ShortLivedConnection
from styx_harness.session_search import SessionSearch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def _store(tmp, sessions=3, per=10):
    path = os.path.join(tmp, "events.sqlite3")
    store = EventStore(path)
    for s in range(sessions):
        sid = "sess-%d" % s
        store.append(sid, "session_started", {"task": "alpha task %d" % s})
        for i in range(per - 2):
            store.append(sid, "assistant_message",
                         {"text": "alpha event %d" % i})
        store.append(sid, "session_finished", {"status": "done"})
    store.close()
    return path


def _fts_stats(path):
    conn = sqlite3.connect(path)
    try:
        total, distinct = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT seq) FROM events_fts"
        ).fetchone()
        meta = conn.execute(
            "SELECT value FROM search_index_meta WHERE key='last_seq'"
        ).fetchone()
        return total, distinct, int(meta[0]) if meta else 0
    finally:
        conn.close()


class ChunkedSyncTests(unittest.TestCase):
    def test_crash_mid_sync_resumes_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _store(tmp, sessions=2, per=10)  # 20 events
            search = SessionSearch(path)
            search.SYNC_CHUNK = 4
            real = search_mod.event_search_text
            calls = {"n": 0}

            def flaky(event_type, payload):
                calls["n"] += 1
                if calls["n"] > 10:  # third chunk blows up pre-commit
                    raise RuntimeError("simulated crash")
                return real(event_type, payload)

            with mock.patch.object(search_mod, "event_search_text", flaky):
                with self.assertRaises(RuntimeError):
                    search.sync_index()
            total, distinct, last_seq = _fts_stats(path)
            self.assertEqual(total, distinct)       # no duplicates
            self.assertEqual(total, 8)              # two chunks landed
            self.assertEqual(last_seq, 8)
            self.assertEqual(search.sync_index(), 12)
            total, distinct, last_seq = _fts_stats(path)
            self.assertEqual((total, distinct, last_seq), (20, 20, 20))
            matches = search.discovery("alpha", limit=200)["matches"]
            self.assertEqual(len(matches),
                             len({m["seq"] for m in matches}))
            search.close()

    def test_concurrent_syncers_do_not_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _store(tmp, sessions=4, per=25)  # 100 events
            errors = []

            def run():
                try:
                    search = SessionSearch(path)
                    search.SYNC_CHUNK = 7
                    search.discovery("alpha")
                    search.close()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=run) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [])
            total, distinct, last_seq = _fts_stats(path)
            self.assertEqual((total, distinct, last_seq), (100, 100, 100))

    def test_rebuild_keeps_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _store(tmp)
            search = SessionSearch(path)
            before = search.discovery("alpha", limit=200)["matches"]
            self.assertEqual(search.rebuild_index(), 30)
            after = search.discovery("alpha", limit=200)["matches"]
            self.assertEqual([m["seq"] for m in before],
                             [m["seq"] for m in after])
            total, distinct, _ = _fts_stats(path)
            self.assertEqual(total, distinct)
            search.close()

    def test_legacy_partial_sync_orphans_healed(self):
        # Pre-58 sync committed FTS rows per insert and wrote the
        # marker last: a crash left rows ahead of last_seq. The
        # first chunked sync must drop those orphans, not
        # duplicate them.
        with tempfile.TemporaryDirectory() as tmp:
            path = _store(tmp, sessions=1, per=10)  # 10 events
            search = SessionSearch(path)
            self.assertEqual(search.sync_index(), 10)
            conn = sqlite3.connect(path)
            # Simulate the legacy state: marker rewound to 4 while
            # all 10 rows sit in the index.
            conn.execute(
                "UPDATE search_index_meta SET value='4' "
                "WHERE key='last_seq'")
            conn.commit()
            conn.close()
            self.assertEqual(search.sync_index(), 6)
            total, distinct, last_seq = _fts_stats(path)
            self.assertEqual((total, distinct, last_seq), (10, 10, 10))
            search.close()

    def test_transaction_rolls_back_as_a_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.sqlite3")
            conn = ShortLivedConnection(path)
            conn.execute("CREATE TABLE t (v INTEGER)")
            with self.assertRaises(RuntimeError):
                with conn.transaction(immediate=True) as tx:
                    tx.execute("INSERT INTO t VALUES (1)")
                    raise RuntimeError("boom")
            row = conn.execute("SELECT COUNT(*) AS n FROM t").fetchone()
            self.assertEqual(row["n"], 0)


class BrowseSemanticsTests(unittest.TestCase):
    def test_fold_quirks_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events.sqlite3")
            store = EventStore(path)
            # Later empty started task must not erase the real one;
            # terminal without status leaves "running".
            store.append("a", "session_started", {"task": "real task"})
            store.append("a", "assistant_message", {"text": "x"})
            store.append("a", "session_started", {"task": ""})
            store.append("a", "session_finished", {})
            # Last truthy terminal status wins over an earlier one.
            store.append("b", "session_started", {"task": "second"})
            store.append("b", "session_failed", {"status": "failed"})
            store.append("b", "session_finished", {"status": "done"})
            store.append("b", "assistant_message", {"text": "late"})
            store.close()
            search = SessionSearch(path)
            sessions = {s["session_id"]: s
                        for s in search.browse()["sessions"]}
            self.assertEqual(sessions["a"]["task"], "real task")
            self.assertEqual(sessions["a"]["status"], "running")
            self.assertEqual(sessions["a"]["event_count"], 4)
            self.assertEqual(sessions["b"]["status"], "done")
            # Most recent session first.
            self.assertEqual(search.browse()["sessions"][0]["session_id"],
                             "b")
            self.assertEqual(search.browse(limit=1)["sessions"][0]
                             ["session_id"], "b")
            search.close()

    def test_browse_null_session_id(self):
        # Schema allows NULL session_id (legacy/foreign rows);
        # browse returned that session before the page-first
        # rewrite and must not crash on it now.
        with tempfile.TemporaryDirectory() as tmp:
            path = _store(tmp, sessions=1, per=3)
            conn = sqlite3.connect(path)
            conn.execute(
                "INSERT INTO events (session_id, event_id, type, "
                "created_at, payload_json) VALUES (NULL, 'e-null', "
                "'session_started', '2026-12-24T00:00:00Z', "
                "'{\"task\": \"orphan\"}')")
            conn.commit()
            conn.close()
            search = SessionSearch(path)
            sessions = search.browse()["sessions"]
            null_rows = [s for s in sessions
                         if s["session_id"] is None]
            self.assertEqual(len(null_rows), 1)
            self.assertEqual(null_rows[0]["task"], "orphan")
            self.assertEqual(null_rows[0]["status"], "running")
            self.assertEqual(null_rows[0]["event_count"], 1)
            search.close()


class McpPageLooksTests(unittest.TestCase):
    def _read(self, rel):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
            return fh.read()

    def test_mcp_page_measure_and_hierarchy(self):
        css = self._read("desktop/style.css")
        html = self._read("desktop/index.html")
        js = self._read("desktop/app.js")
        # Chat measure, not the 75rem secondary-page sprawl.
        self.assertIn("#page-mcp .page-body", css)
        self.assertIn("max-width:720px", css.replace(" ", ""))
        # Symmetric outline: Servers gets a heading like the rest.
        self.assertIn("<h2>Servers</h2>", html)
        self.assertIn('class="page-head"', html)
        # Server cards and aligned rows, not chat .event reuse.
        self.assertIn("mcp-card", js)
        self.assertIn("mcp-row", js)
        self.assertIn(".mcp-card", css)
        self.assertIn("#mcp-status:empty", css)


if __name__ == "__main__":
    unittest.main()
