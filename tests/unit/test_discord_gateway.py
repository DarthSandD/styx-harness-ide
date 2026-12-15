"""Discord gateway adapter: REST polling, pairing, approvals.

Stub Discord REST server on loopback; the fake token must never
appear in state, status, or errors.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.gateway import (  # noqa: E402
    DiscordAdapter, DiscordError, GatewayCore, GatewayStore,
    Principal)

FAKE_TOKEN = "fake-discord-token-for-tests-only"


class StubDiscord:
    def __init__(self):
        self.calls = []          # (method, path, auth, body)
        self.messages = []       # served on GET, newest first
        self.rate_limit_once = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type",
                                 "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.calls.append(
                    ("GET", self.path,
                     self.headers.get("Authorization", ""), None))
                if outer.rate_limit_once:
                    outer.rate_limit_once = False
                    self._reply(429, {"message": "rate limited",
                                      "retry_after": 0.25})
                    return
                after = ""
                if "after=" in self.path:
                    after = self.path.split("after=")[1].split(
                        "&")[0]
                served = [m for m in outer.messages
                          if not after
                          or int(m["id"]) > int(after)]
                self._reply(200, served)

            def do_POST(self):
                length = int(self.headers.get(
                    "Content-Length", 0))
                body = json.loads(
                    self.rfile.read(length) or b"{}")
                outer.calls.append(
                    ("POST", self.path,
                     self.headers.get("Authorization", ""), body))
                self._reply(200, {"id": "9999",
                                  "content": body.get(
                                      "content", "")})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % \
            self.server.server_address[1]

    def stop(self):
        self.server.shutdown()


def msg(mid, content, user="42", bot=False, channel="555"):
    return {"id": str(mid), "channel_id": channel,
            "content": content,
            "author": {"id": user, "username": "op",
                       "bot": bot}}


class DiscordAdapterTests(unittest.TestCase):
    def setUp(self):
        # Background approval threads may still write gateway
        # state during teardown; cleanup must not race them.
        self.tmp = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True)
        self.stub = StubDiscord()
        self.store = GatewayStore(os.path.join(self.tmp.name, "gw"))
        self.adapter = DiscordAdapter(
            token=FAKE_TOKEN, api_base=self.stub.base,
            channels=["555"])

    def tearDown(self):
        self.stub.stop()
        self.tmp.cleanup()

    def core(self, runner):
        return GatewayCore(
            self.store, runner,
            lambda channel, chat, text:
                self.adapter.send_message(chat, text))

    def test_seed_round_never_replays_history(self):
        self.store.add_principal(Principal(
            channel="discord", platform_user_id="42",
            profile="alpha"))
        self.stub.messages = [msg(103, "old task"),
                              msg(102, "older")]
        runs = []
        core = self.core(lambda *a: runs.append(a) or
                         {"summary": "done"})
        self.assertEqual(
            self.adapter.poll_once(core, wait=True), [])
        self.assertEqual(runs, [])
        self.assertEqual(self.adapter.cursors["555"], "103")
        # A genuinely new message after the seed is handled.
        self.stub.messages = [msg(104, "new task"),
                              msg(103, "old task")]
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual([r["profile"] for r in results],
                         ["alpha"])
        self.assertEqual(runs[0][2], "new task")
        posts = [c for c in self.stub.calls if c[0] == "POST"]
        self.assertEqual(posts[-1][3]["content"], "done")
        self.assertTrue(all(
            c[2] == "Bot " + FAKE_TOKEN for c in self.stub.calls))

    def test_bot_and_empty_messages_skipped_cursor_advances(self):
        self.adapter.cursors["555"] = "100"
        self.stub.messages = [msg(103, "", user="42"),
                              msg(102, "bot chatter", bot=True),
                              msg(101, "real", user="99")]
        runs = []
        core = self.core(lambda *a: runs.append(a) or
                         {"summary": "done"})
        results = self.adapter.poll_once(core, wait=True)
        # Only the non-allowlisted human message reaches the core.
        self.assertEqual([r["status"] for r in results],
                         ["refused_not_allowlisted"])
        self.assertEqual(runs, [])
        self.assertEqual(self.adapter.cursors["555"], "103")

    def test_pairing_and_token_never_leaks(self):
        record = self.store.create_pairing_code(
            "discord", "alpha")
        self.adapter.cursors["555"] = "100"
        self.stub.messages = [
            msg(101, "pair " + record["code"])]
        core = self.core(lambda *a: {"summary": "done"})
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual(results[0]["status"], "paired")
        principal = self.store.find_principal("discord", "42")
        self.assertEqual(principal.profile, "alpha")
        self.assertNotIn(FAKE_TOKEN,
                         json.dumps(self.adapter.status()))
        for root, _dirs, files in os.walk(self.tmp.name):
            for name in files:
                with open(os.path.join(root, name)) as handle:
                    self.assertNotIn(FAKE_TOKEN, handle.read())

    def test_send_splits_at_discord_cap(self):
        self.adapter.send_message("555", "x" * 4500)
        posts = [c for c in self.stub.calls if c[0] == "POST"]
        self.assertEqual(
            [len(c[3]["content"]) for c in posts],
            [1900, 1900, 700])

    def test_missing_token_or_channels_refuses(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            bare = DiscordAdapter(api_base=self.stub.base)
        self.assertFalse(bare.configured)
        with self.assertRaises(DiscordError):
            bare.send_message("555", "hi")
        with self.assertRaises(DiscordError):
            bare.run(self.core(lambda *a: {}), max_rounds=1)
        token_only = DiscordAdapter(
            token=FAKE_TOKEN, api_base=self.stub.base,
            channels=[])
        self.assertFalse(token_only.configured)
        with self.assertRaises(DiscordError):
            token_only.poll_once(self.core(lambda *a: {}))

    def test_rate_limit_waits_and_continues(self):
        self.stub.rate_limit_once = True
        self.stub.messages = [msg(101, "seed")]
        sleeps = []
        adapter = DiscordAdapter(
            token=FAKE_TOKEN, api_base=self.stub.base,
            channels=["555"], sleep_fn=sleeps.append)
        rounds = adapter.run(
            self.core(lambda *a: {"summary": "done"}),
            max_rounds=2, poll_interval=0)
        self.assertEqual(rounds, 2)
        self.assertIn(0.25, sleeps)

    def test_env_configuration(self):
        with mock.patch.dict(os.environ, {
                "STYX_DISCORD_TOKEN": FAKE_TOKEN,
                "STYX_DISCORD_CHANNELS": "111, 222"}):
            adapter = DiscordAdapter(api_base=self.stub.base)
        self.assertTrue(adapter.configured)
        self.assertEqual(adapter.channels, ["111", "222"])


if __name__ == "__main__":
    unittest.main()
