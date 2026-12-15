"""Slack gateway adapter: REST polling, pairing, approvals.

Stub Slack Web API server on loopback; the fake token must never
appear in state, status, or errors.
"""
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.gateway import (  # noqa: E402
    GatewayCore, GatewayStore, Principal, SlackAdapter, SlackError)
from styx_harness.persistence_cli import _gateway_deliver_fn  # noqa: E402

FAKE_TOKEN = "xoxb-fake-slack-token-for-tests-only"
BOT_USER = "UBOT"
CHANNEL = "C123"


class StubSlack:
    def __init__(self):
        self.calls = []       # (method, path, query, auth, body)
        self.messages = []    # served on history, newest first
        self.rate_limit_once = False
        self.auth_ok = True
        self.post_error = ""
        self.bad_json_once = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, code, payload, headers=None):
                body = payload if isinstance(payload, bytes) \
                    else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type",
                                 "application/json")
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, http_method):
                parsed = urllib.parse.urlparse(self.path)
                query = dict(urllib.parse.parse_qsl(parsed.query))
                length = int(self.headers.get(
                    "Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                outer.calls.append(
                    (http_method, parsed.path, query,
                     self.headers.get("Authorization", ""), body))
                if outer.bad_json_once:
                    outer.bad_json_once = False
                    self._reply(200, b"not json")
                    return
                if parsed.path.endswith("/auth.test"):
                    if not outer.auth_ok:
                        self._reply(200, {"ok": False,
                                          "error": "invalid_auth"})
                        return
                    self._reply(200, {"ok": True,
                                      "user_id": BOT_USER,
                                      "user": "styx"})
                    return
                if parsed.path.endswith("/conversations.history"):
                    if outer.rate_limit_once:
                        outer.rate_limit_once = False
                        self._reply(
                            429, {"ok": False,
                                  "error": "ratelimited"},
                            headers={"Retry-After": "2"})
                        return
                    oldest = query.get("oldest", "")
                    inclusive = query.get("inclusive") == "true"
                    served = []
                    for item in outer.messages:
                        if oldest:
                            ts = Decimal(item["ts"])
                            bound = Decimal(oldest)
                            if ts < bound or (
                                    ts == bound and not inclusive):
                                continue
                        served.append(item)
                    self._reply(200, {"ok": True,
                                      "messages": served})
                    return
                if parsed.path.endswith("/chat.postMessage"):
                    if outer.post_error:
                        self._reply(200, {"ok": False,
                                          "error": outer.post_error})
                        return
                    self._reply(200, {"ok": True,
                                      "channel": body.get(
                                          "channel", ""),
                                      "ts": "1700000099.000001",
                                      "message": {
                                          "text": body.get(
                                              "text", "")}})
                    return
                self._reply(404, {"ok": False,
                                  "error": "unknown_method"})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(
                poll_interval=0.02), daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % \
            self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def posts(self):
        return [c for c in self.calls
                if c[1].endswith("/chat.postMessage")]

    def history_calls(self):
        return [c for c in self.calls
                if c[1].endswith("/conversations.history")]

    def auth_calls(self):
        return [c for c in self.calls
                if c[1].endswith("/auth.test")]


def msg(ts, text, user="U42", **extra):
    item = {"type": "message", "ts": ts, "text": text,
            "user": user}
    item.update(extra)
    return item


class SlackAdapterTests(unittest.TestCase):
    def setUp(self):
        # Background approval threads may still write gateway
        # state during teardown; cleanup must not race them.
        self.tmp = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True)
        self.stub = StubSlack()
        self.store = GatewayStore(os.path.join(self.tmp.name, "gw"))
        self.adapter = SlackAdapter(
            token=FAKE_TOKEN, api_base=self.stub.base,
            channels=[CHANNEL])

    def tearDown(self):
        self.stub.stop()
        self.tmp.cleanup()

    def core(self, runner, approval_timeout=10.0):
        return GatewayCore(
            self.store, runner,
            lambda channel, chat, text:
                self.adapter.send_message(chat, text),
            approval_timeout=approval_timeout)

    def test_seed_round_never_replays_history_then_new_handled(self):
        self.store.add_principal(Principal(
            channel="slack", platform_user_id="U42",
            profile="alpha"))
        self.stub.messages = [msg("1700000003.000003", "old task"),
                              msg("1700000002.000002", "older")]
        runs = []
        core = self.core(lambda *a: runs.append(a) or
                         {"summary": "done"})
        self.assertEqual(
            self.adapter.poll_once(core, wait=True), [])
        self.assertEqual(runs, [])
        self.assertEqual(self.adapter.cursors[CHANNEL],
                         "1700000003.000003")
        # A genuinely new message after the seed is handled.
        self.stub.messages = [msg("1700000004.000004", "new task"),
                              msg("1700000003.000003", "old task")]
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual([r["profile"] for r in results],
                         ["alpha"])
        self.assertEqual(runs[0][1], CHANNEL)
        self.assertEqual(runs[0][2], "new task")
        posts = self.stub.posts()
        self.assertEqual(posts[-1][4]["channel"], CHANNEL)
        self.assertEqual(posts[-1][4]["text"], "done")
        # Cursor is passed as oldest with inclusive=false, the
        # token rides the Authorization header only, and
        # auth.test is resolved once and cached.
        history = self.stub.history_calls()
        self.assertNotIn("oldest", history[0][2])
        self.assertEqual(history[1][2]["oldest"],
                         "1700000003.000003")
        self.assertEqual(history[1][2]["inclusive"], "false")
        self.assertEqual(len(self.stub.auth_calls()), 1)
        for call in self.stub.calls:
            self.assertEqual(call[3], "Bearer " + FAKE_TOKEN)
            self.assertNotIn(FAKE_TOKEN, call[1])
            self.assertNotIn(FAKE_TOKEN, json.dumps(call[2]))

    def test_empty_channel_seed_then_first_message_handled(self):
        self.stub.messages = []
        core = self.core(lambda *a: {"summary": "done"})
        self.assertEqual(
            self.adapter.poll_once(core, wait=True), [])
        self.assertEqual(self.adapter.cursors[CHANNEL], "0")
        self.stub.messages = [msg("1700000001.000001", "hello")]
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual([r["status"] for r in results],
                         ["refused_not_allowlisted"])

    def test_bot_subtype_own_empty_skipped_cursor_advances(self):
        self.adapter.cursors[CHANNEL] = "1700000000.000000"
        self.stub.messages = [
            msg("1700000006.000006", "join noise", user="U42",
                subtype="channel_join"),
            msg("1700000005.000005", "", user="U42"),
            msg("1700000004.000004", "own post", user=BOT_USER),
            msg("1700000003.000003", "bot chatter", user="U99",
                bot_id="B123"),
            msg("1700000002.000002", "real", user="U99"),
        ]
        runs = []
        core = self.core(lambda *a: runs.append(a) or
                         {"summary": "done"})
        results = self.adapter.poll_once(core, wait=True)
        # Only the non-allowlisted human message reaches the core.
        self.assertEqual([r["status"] for r in results],
                         ["refused_not_allowlisted"])
        self.assertEqual(runs, [])
        self.assertEqual(self.adapter.cursors[CHANNEL],
                         "1700000006.000006")
        posts = self.stub.posts()
        self.assertEqual(len(posts), 1)
        self.assertIn("styx gateway slack pair",
                      posts[0][4]["text"])

    def test_pairing_and_token_never_leaks(self):
        record = self.store.create_pairing_code("slack", "alpha")
        self.adapter.cursors[CHANNEL] = "1700000000.000000"
        self.stub.messages = [
            msg("1700000001.000001", "pair " + record["code"])]
        core = self.core(lambda *a: {"summary": "done"})
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual(results[0]["status"], "paired")
        principal = self.store.find_principal("slack", "U42")
        self.assertEqual(principal.profile, "alpha")
        self.assertNotIn(FAKE_TOKEN,
                         json.dumps(self.adapter.status()))
        for root, _dirs, files in os.walk(self.tmp.name):
            for name in files:
                with open(os.path.join(root, name)) as handle:
                    self.assertNotIn(FAKE_TOKEN, handle.read())

    def test_approval_reply_flow(self):
        self.store.add_principal(Principal(
            channel="slack", platform_user_id="U42",
            profile="alpha"))
        self.adapter.cursors[CHANNEL] = "1700000000.000000"
        self.stub.messages = [
            msg("1700000001.000001", "do the risky thing")]

        def runner(principal, chat_id, text, approval_callback,
                   allowed_tools):
            verdict = approval_callback(
                "rm -rf build", "/ws", "high", ["destructive"])
            return {"summary": "verdict %s" % verdict}

        core = self.core(runner)
        results = self.adapter.poll_once(core, wait=False)
        # Wait for the approval prompt to be posted.
        deadline = time.time() + 10
        prompt = ""
        while time.time() < deadline:
            posts = self.stub.posts()
            if posts:
                prompt = posts[-1][4]["text"]
                break
            time.sleep(0.02)
        match = re.search(r"approve ([0-9a-f]{8})", prompt)
        self.assertIsNotNone(match, prompt)
        self.stub.messages = [
            msg("1700000002.000002",
                "approve " + match.group(1)),
            msg("1700000001.000001", "do the risky thing"),
        ]
        reply_results = self.adapter.poll_once(core, wait=True)
        self.assertEqual([r["status"] for r in reply_results],
                         ["approval_approve"])
        deadline = time.time() + 10
        while time.time() < deadline and not results:
            time.sleep(0.02)
        self.assertEqual(results[0]["reply"], "verdict True")
        # The approval ack and the verdict reply race; either
        # order is correct, so wait for the verdict post itself.
        deadline = time.time() + 10
        texts = []
        while time.time() < deadline:
            texts = [c[4]["text"] for c in self.stub.posts()]
            if "verdict True" in texts:
                break
            time.sleep(0.02)
        self.assertIn("verdict True", texts)

    def test_send_splits_at_4000_and_returns_last(self):
        result = self.adapter.send_message(CHANNEL, "x" * 9000)
        posts = self.stub.posts()
        self.assertEqual(
            [len(c[4]["text"]) for c in posts],
            [4000, 4000, 1000])
        self.assertTrue(all(
            c[4]["channel"] == CHANNEL for c in posts))
        self.assertTrue(result["ok"])

    def test_missing_token_or_channels_refuses(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            bare = SlackAdapter(api_base=self.stub.base)
        self.assertFalse(bare.configured)
        with self.assertRaises(SlackError):
            bare.send_message(CHANNEL, "hi")
        with self.assertRaises(SlackError):
            bare.run(self.core(lambda *a: {}), max_rounds=1)
        token_only = SlackAdapter(
            token=FAKE_TOKEN, api_base=self.stub.base, channels=[])
        self.assertFalse(token_only.configured)
        with self.assertRaises(SlackError):
            token_only.poll_once(self.core(lambda *a: {}))
        with self.assertRaises(SlackError):
            token_only.run(self.core(lambda *a: {}), max_rounds=1)

    def test_ok_false_error_names_method_and_code_no_token(self):
        self.stub.post_error = "channel_not_found"
        with self.assertRaises(SlackError) as caught:
            self.adapter.send_message(CHANNEL, "hi")
        self.assertIn("chat.postMessage", str(caught.exception))
        self.assertIn("channel_not_found", str(caught.exception))
        self.assertNotIn(FAKE_TOKEN, str(caught.exception))

    def test_auth_test_failure_surfaces(self):
        self.stub.auth_ok = False
        with self.assertRaises(SlackError) as caught:
            self.adapter.poll_once(self.core(lambda *a: {}))
        self.assertIn("auth.test", str(caught.exception))
        self.assertIn("invalid_auth", str(caught.exception))
        self.assertNotIn(FAKE_TOKEN, str(caught.exception))

    def test_invalid_json_is_slack_error(self):
        self.stub.bad_json_once = True
        with self.assertRaises(SlackError) as caught:
            self.adapter.send_message(CHANNEL, "hi")
        self.assertIn("invalid JSON", str(caught.exception))
        self.assertNotIn(FAKE_TOKEN, str(caught.exception))

    def test_rate_limit_retry_after_and_run_backs_off(self):
        self.stub.rate_limit_once = True
        with self.assertRaises(SlackError) as caught:
            self.adapter.poll_once(self.core(lambda *a: {}))
        self.assertEqual(caught.exception.retry_after, 2.0)
        self.assertIn("ratelimited", str(caught.exception))
        self.assertNotIn(FAKE_TOKEN, str(caught.exception))
        # run() waits the server-stated delay and keeps polling.
        self.stub.rate_limit_once = True
        self.stub.messages = [msg("1700000001.000001", "seed")]
        sleeps = []
        adapter = SlackAdapter(
            token=FAKE_TOKEN, api_base=self.stub.base,
            channels=[CHANNEL], sleep_fn=sleeps.append)
        rounds = adapter.run(
            self.core(lambda *a: {"summary": "done"}),
            max_rounds=2, poll_interval=0)
        self.assertEqual(rounds, 2)
        self.assertIn(2.0, sleeps)

    def test_env_configuration(self):
        with mock.patch.dict(os.environ, {
                "STYX_SLACK_TOKEN": FAKE_TOKEN,
                "STYX_SLACK_CHANNELS": "C111, C222",
                "STYX_SLACK_API_BASE": self.stub.base}):
            adapter = SlackAdapter()
        self.assertTrue(adapter.configured)
        self.assertEqual(adapter.channels, ["C111", "C222"])
        self.assertEqual(adapter.api_base, self.stub.base)
        status = adapter.status()
        self.assertEqual(status["channel"], "slack")
        self.assertEqual(status["token_source"],
                         "STYX_SLACK_TOKEN environment")
        self.assertNotIn(FAKE_TOKEN, json.dumps(status))

    def test_cron_delivery_slack_target(self):
        deliver = _gateway_deliver_fn(
            SimpleNamespace(api_base=self.stub.base))
        with mock.patch.dict(os.environ, {
                "STYX_SLACK_TOKEN": FAKE_TOKEN}):
            outcome = deliver(
                {"delivery_target": "slack:" + CHANNEL},
                "cron summary")
        self.assertEqual(outcome,
                         "delivered to slack chat " + CHANNEL)
        posts = self.stub.posts()
        self.assertEqual(posts[-1][4]["channel"], CHANNEL)
        self.assertEqual(posts[-1][4]["text"], "cron summary")
        with self.assertRaises(ValueError) as caught:
            deliver({"delivery_target": "whatsapp:+123"}, "hi")
        self.assertIn("slack:<channel_id>",
                      str(caught.exception))


if __name__ == "__main__":
    unittest.main()
