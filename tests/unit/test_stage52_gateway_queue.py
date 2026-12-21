"""Stage 52: per-chat gateway event queue.

Hermes v1.0.8: "webhooks can queue distinct events for a single
run". Styx: one run at a time per chat, distinct events arriving
during a run queue and combine into a single follow-up run,
redelivered message ids drop, approval/pairing bypass.
"""
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.gateway import (  # noqa: E402
    MAX_QUEUED_PER_CHAT, GatewayCore, GatewayStore,
    InboundMessage, Principal, approval_hash)


class GatewayQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = GatewayStore(os.path.join(self.tmp.name, "gw"))
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="42",
            profile="alpha"))
        self.sent = []
        self.runs = []

    def tearDown(self):
        self.tmp.cleanup()

    def _core(self, runner):
        return GatewayCore(
            self.store, runner,
            lambda channel, chat, text: self.sent.append(
                (channel, chat, text)),
            approval_timeout=5.0)

    def _message(self, text, user="42", chat="100", mid=""):
        return InboundMessage(
            channel="telegram", platform_user_id=user,
            chat_id=chat, text=text, message_id=mid)

    def _blocking_runner(self, gate, started):
        def runner(principal, chat_id, text, callback, tools):
            self.runs.append((principal.profile, chat_id, text))
            started.set()
            gate.wait(10)
            return {"status": "finished",
                    "summary": "done: %s" % text.splitlines()[0],
                    "session_id": "sess-%s" % chat_id}
        return runner

    def test_queued_distinct_events_combine_into_single_run(self):
        gate, started = threading.Event(), threading.Event()
        core = self._core(self._blocking_runner(gate, started))
        results = {}
        leader = threading.Thread(target=lambda: results.update(
            leader=core.handle_message(
                self._message("first", mid="1"))))
        leader.start()
        self.assertTrue(started.wait(5))
        waiters = []
        # Start waiters one at a time, waiting for each to
        # enqueue: thread scheduling must not decide batch order.
        for index, (text, mid) in enumerate(
                (("second", "2"), ("third", "3")), 1):
            waiter = threading.Thread(
                target=lambda t=text, m=mid: results.update(
                    {t: core.handle_message(
                        self._message(t, mid=m))}))
            waiter.start()
            waiters.append(waiter)
            for _ in range(100):
                if core.queue_status().get(
                        "telegram:100", {}).get("queued") == index:
                    break
                threading.Event().wait(0.02)
        self.assertEqual(
            core.queue_status()["telegram:100"],
            {"running": True, "queued": 2})
        self.assertEqual(len(self.runs), 1)
        gate.set()
        leader.join(5)
        for waiter in waiters:
            waiter.join(5)
        # One follow-up run carrying both distinct events in order.
        self.assertEqual(len(self.runs), 2)
        self.assertIn("2 messages arrived", self.runs[1][2])
        self.assertIn("1. second", self.runs[1][2])
        self.assertIn("2. third", self.runs[1][2])
        self.assertFalse(results["leader"]["queued"])
        self.assertTrue(results["second"]["queued"])
        self.assertEqual(results["second"]["batch_size"], 2)
        self.assertEqual(results["third"]["batch_size"], 2)
        # One reply per run, not per queued message.
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(core.queue_status(), {})

    def test_duplicate_message_id_dropped_queued_and_recent(self):
        gate, started = threading.Event(), threading.Event()
        core = self._core(self._blocking_runner(gate, started))
        leader = threading.Thread(target=lambda: core.handle_message(
            self._message("first", mid="1")))
        leader.start()
        self.assertTrue(started.wait(5))
        # Redelivery of the running event drops immediately.
        dup = core.handle_message(self._message("first", mid="1"))
        self.assertEqual(dup["status"], "duplicate_dropped")
        gate.set()
        leader.join(5)
        # Redelivery after finishing also drops; no second run.
        dup = core.handle_message(self._message("first", mid="1"))
        self.assertEqual(dup["status"], "duplicate_dropped")
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(len(self.sent), 1)
        # Same text with a new id is a distinct event and runs.
        result = core.handle_message(
            self._message("first", mid="2"))
        self.assertEqual(result["status"], "finished")
        self.assertEqual(len(self.runs), 2)

    def test_same_message_id_different_sender_is_distinct(self):
        # Signal ids are timestamps: two senders in one group
        # chat can share one and must not drop each other.
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="43",
            profile="beta"))
        core = self._core(lambda p, c, t, cb, tools: {
            "status": "finished", "summary": "ok",
            "session_id": "s"})
        first = core.handle_message(
            self._message("alpha", mid="1700000000000"))
        second = core.handle_message(self._message(
            "beta", user="43", mid="1700000000000"))
        self.assertEqual(first["status"], "finished")
        self.assertEqual(second["status"], "finished")

    def test_other_chat_runs_concurrently(self):
        gate, started = threading.Event(), threading.Event()

        def runner(principal, chat_id, text, callback, tools):
            self.runs.append((chat_id, text))
            if chat_id == "100":
                started.set()
                gate.wait(10)
            return {"status": "finished", "summary": "ok",
                    "session_id": "s"}

        core = self._core(runner)
        leader = threading.Thread(target=lambda: core.handle_message(
            self._message("slow", chat="100", mid="1")))
        leader.start()
        self.assertTrue(started.wait(5))
        result = core.handle_message(
            self._message("fast", chat="200", mid="1"))
        self.assertEqual(result["status"], "finished")
        gate.set()
        leader.join(5)

    def test_approval_reply_bypasses_queue(self):
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="43",
            profile="beta"))
        verdicts = []

        def runner(principal, chat_id, text, callback, tools):
            self.runs.append(text)
            if text == "clean up":
                verdicts.append(callback(
                    "rm -rf build", "/ws", "high", []))
            return {"status": "finished", "summary": "ok",
                    "session_id": "s"}

        core = self._core(runner)
        leader = threading.Thread(target=lambda: core.handle_message(
            self._message("clean up", mid="1")))
        leader.start()
        digest = approval_hash("rm -rf build", "/ws")
        for _ in range(100):
            if any(digest in text for _c, _chat, text in self.sent):
                break
            threading.Event().wait(0.02)
        # A queued task waits, but the approval still gets through.
        queued = threading.Thread(
            target=lambda: core.handle_message(
                self._message("later", mid="2")))
        queued.start()
        result = core.handle_message(
            self._message("approve %s" % digest, mid="3"))
        self.assertEqual(result["status"], "approval_approve")
        leader.join(5)
        queued.join(5)
        self.assertEqual(verdicts, [True])
        self.assertEqual(self.runs, ["clean up", "later"])

    def test_different_principals_never_combine(self):
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="43",
            profile="beta"))
        gate, started = threading.Event(), threading.Event()
        core = self._core(self._blocking_runner(gate, started))
        threads = [threading.Thread(
            target=lambda: core.handle_message(
                self._message("first", mid="1")))]
        threads[0].start()
        self.assertTrue(started.wait(5))
        threads.append(threading.Thread(
            target=lambda: core.handle_message(
                self._message("alpha task", mid="2"))))
        threads.append(threading.Thread(
            target=lambda: core.handle_message(
                self._message("beta task", user="43", mid="3"))))
        for thread in threads[1:]:
            thread.start()
        for _ in range(100):
            if core.queue_status().get(
                    "telegram:100", {}).get("queued") == 2:
                break
            threading.Event().wait(0.02)
        gate.set()
        for thread in threads:
            thread.join(5)
        # Separate follow-up runs under their own profiles.
        self.assertEqual(len(self.runs), 3)
        profiles = [run[0] for run in self.runs[1:]]
        self.assertEqual(sorted(profiles), ["alpha", "beta"])
        for _profile, _chat, text in self.runs[1:]:
            self.assertNotIn("messages arrived", text)

    def test_queue_cap_refuses_plainly(self):
        gate, started = threading.Event(), threading.Event()
        core = self._core(self._blocking_runner(gate, started))
        leader = threading.Thread(target=lambda: core.handle_message(
            self._message("first", mid="0")))
        leader.start()
        self.assertTrue(started.wait(5))
        waiters = [threading.Thread(
            target=lambda i=i: core.handle_message(
                self._message("task %d" % i, mid=str(i + 1))))
            for i in range(MAX_QUEUED_PER_CHAT)]
        for waiter in waiters:
            waiter.start()
        for _ in range(200):
            if core.queue_status().get(
                    "telegram:100", {}).get("queued") \
                    == MAX_QUEUED_PER_CHAT:
                break
            threading.Event().wait(0.02)
        result = core.handle_message(
            self._message("one too many", mid="overflow"))
        self.assertEqual(result["status"], "queue_full")
        self.assertIn("Queue full", result["reply"])
        gate.set()
        leader.join(10)
        for waiter in waiters:
            waiter.join(10)
        # The capped batch still ran as one follow-up run.
        self.assertEqual(len(self.runs), 2)
        self.assertIn("%d messages arrived" % MAX_QUEUED_PER_CHAT,
                      self.runs[1][2])

    def test_runner_failure_does_not_wedge_queue(self):
        gate, started = threading.Event(), threading.Event()
        calls = []

        def runner(principal, chat_id, text, callback, tools):
            calls.append(text)
            if len(calls) == 1:
                started.set()
                gate.wait(10)
                raise RuntimeError("boom")
            return {"status": "finished", "summary": "recovered",
                    "session_id": "s"}

        core = self._core(runner)
        results = {}
        leader = threading.Thread(target=lambda: results.update(
            leader=core.handle_message(
                self._message("first", mid="1"))))
        leader.start()
        self.assertTrue(started.wait(5))
        waiter = threading.Thread(target=lambda: results.update(
            waiter=core.handle_message(
                self._message("second", mid="2"))))
        waiter.start()
        gate.set()
        leader.join(5)
        waiter.join(5)
        self.assertEqual(results["leader"]["status"], "error")
        self.assertIn("boom", results["leader"]["reply"])
        self.assertEqual(results["waiter"]["status"], "finished")
        self.assertEqual(core.queue_status(), {})


if __name__ == "__main__":
    unittest.main()
