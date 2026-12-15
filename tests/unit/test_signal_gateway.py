"""Signal gateway adapter: signal-cli-rest-api polling, pairing,
approvals.

Stub signal-cli-rest-api server on loopback. The registered
number is an identifier, not a credential; no registration or
key material exists in this adapter to leak.
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.gateway import (  # noqa: E402
    GatewayCore, GatewayStore, Principal, SignalAdapter,
    SignalError)
from styx_harness.persistence_cli import (  # noqa: E402
    _gateway_deliver_fn, cmd_gateway)

OWN_NUMBER = "+15550001111"
SENDER_NUMBER = "+15550002222"
SENDER_UUID = "11111111-2222-3333-4444-555555555555"


class StubSignal:
    def __init__(self):
        self.calls = []       # (method, path, body)
        self.envelopes = []   # served on every receive round
        self.send_error = ""
        self.bad_json_once = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, code, payload):
                body = payload if isinstance(payload, bytes) \
                    else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type",
                                 "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, http_method):
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get(
                    "Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                outer.calls.append(
                    (http_method, parsed.path, body))
                if outer.bad_json_once:
                    outer.bad_json_once = False
                    self._reply(200, b"not json")
                    return
                if parsed.path.startswith("/v1/receive/"):
                    self._reply(200, outer.envelopes)
                    return
                if parsed.path == "/v2/send":
                    if outer.send_error:
                        self._reply(400,
                                    {"error": outer.send_error})
                        return
                    self._reply(201, {"timestamp": "1700000099000"})
                    return
                self._reply(404, {"error": "unknown endpoint"})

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

    def sends(self):
        return [c for c in self.calls if c[1] == "/v2/send"]

    def receives(self):
        return [c for c in self.calls
                if c[1].startswith("/v1/receive/")]


def envelope(ts, text="hello", number=SENDER_NUMBER,
             uuid=SENDER_UUID, group_id="", extra=None,
             data=True):
    env = {"source": number, "sourceNumber": number,
           "sourceUuid": uuid, "sourceName": "Sender",
           "timestamp": ts}
    if data:
        message = {"timestamp": ts, "message": text}
        if group_id:
            message["groupInfo"] = {"groupId": group_id,
                                    "type": "DELIVER"}
        env["dataMessage"] = message
    env.update(extra or {})
    return {"envelope": env, "account": OWN_NUMBER}


class SignalAdapterTests(unittest.TestCase):
    def setUp(self):
        # Background approval threads may still write gateway
        # state during teardown; cleanup must not race them.
        self.tmp = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True)
        self.stub = StubSignal()
        self.store = GatewayStore(os.path.join(self.tmp.name, "gw"))
        self.adapter = SignalAdapter(
            number=OWN_NUMBER, api_base=self.stub.base)

    def tearDown(self):
        self.stub.stop()
        self.tmp.cleanup()

    def core(self, runner, approval_timeout=10.0):
        return GatewayCore(
            self.store, runner,
            lambda channel, chat, text:
                self.adapter.send_message(chat, text),
            approval_timeout=approval_timeout)

    def seed(self, core=None):
        self.stub.envelopes = []
        self.adapter.poll_once(
            core or self.core(lambda *a: {"summary": "done"}),
            wait=True)

    def test_status_configured_and_env(self):
        status = self.adapter.status()
        self.assertEqual(status["channel"], "signal")
        self.assertTrue(status["configured"])
        self.assertEqual(status["number"], OWN_NUMBER)
        self.assertEqual(status["number_source"],
                         "STYX_SIGNAL_NUMBER environment")
        self.assertIn("signal-cli-rest-api", status["receive"])
        self.assertIn("no bundled registration",
                      status["receive"])
        with mock.patch.dict(os.environ, {}, clear=True):
            bare = SignalAdapter()
        self.assertFalse(bare.configured)
        self.assertEqual(bare.api_base, "http://127.0.0.1:8080")
        self.assertEqual(bare.status()["number_source"], "not set")
        with mock.patch.dict(os.environ, {
                "STYX_SIGNAL_NUMBER": OWN_NUMBER,
                "STYX_SIGNAL_API_BASE": self.stub.base}):
            from_env = SignalAdapter()
        self.assertTrue(from_env.configured)
        self.assertEqual(from_env.api_base, self.stub.base)

    def test_seed_discards_backlog_then_dm_handled(self):
        self.store.add_principal(Principal(
            channel="signal", platform_user_id=SENDER_UUID,
            profile="alpha"))
        self.stub.envelopes = [envelope(1700000001000, "old task")]
        runs = []
        core = self.core(lambda *a: runs.append(a) or
                         {"summary": "done"})
        self.assertEqual(self.adapter.poll_once(core, wait=True),
                         [])
        self.assertEqual(runs, [])
        self.assertEqual(self.stub.sends(), [])
        # Receive path carries the URL-quoted own number.
        self.assertEqual(
            self.stub.receives()[0][1],
            "/v1/receive/" + urllib.parse.quote(OWN_NUMBER,
                                                safe=""))
        self.stub.envelopes = [
            envelope(1700000001000, "old task"),
            envelope(1700000002000, "new task")]
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual([r["profile"] for r in results],
                         ["alpha"])
        self.assertEqual(runs[0][1], SENDER_NUMBER)
        self.assertEqual(runs[0][2], "new task")
        sends = self.stub.sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][2], {
            "message": "done", "number": OWN_NUMBER,
            "recipients": [SENDER_NUMBER]})

    def test_group_chat_id_and_reply_recipient(self):
        self.store.add_principal(Principal(
            channel="signal", platform_user_id=SENDER_UUID,
            profile="alpha"))
        core = self.core(lambda *a: {"summary": "group done"})
        self.seed(core)
        self.stub.envelopes = [envelope(
            1700000003000, "group task", group_id="abc123==")]
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual(results[0]["status"], "finished")
        sends = self.stub.sends()
        self.assertEqual(sends[-1][2]["recipients"],
                         ["group.abc123=="])
        self.assertEqual(sends[-1][2]["message"], "group done")

    def test_own_sync_receipt_typing_empty_skipped(self):
        core = self.core(lambda *a: {"summary": "done"})
        self.seed(core)
        self.stub.envelopes = [
            envelope(1700000001000, "own echo",
                     number=OWN_NUMBER, uuid="own-uuid"),
            envelope(1700000002000, data=False, extra={
                "syncMessage": {"sentMessage": {
                    "message": "sent elsewhere"}}}),
            envelope(1700000003000, data=False, extra={
                "receiptMessage": {"isDelivery": True}}),
            envelope(1700000004000, data=False, extra={
                "typingMessage": {"action": "STARTED"}}),
            envelope(1700000005000, "   "),
            {"account": OWN_NUMBER},
            "not an envelope",
        ]
        self.assertEqual(self.adapter.poll_once(core, wait=True),
                         [])
        self.assertEqual(self.stub.sends(), [])

    def test_dedup_repeated_envelope_not_reprocessed(self):
        self.store.add_principal(Principal(
            channel="signal", platform_user_id=SENDER_UUID,
            profile="alpha"))
        runs = []
        core = self.core(lambda *a: runs.append(a) or
                         {"summary": "done"})
        self.seed(core)
        self.stub.envelopes = [envelope(1700000001000, "task")]
        first = self.adapter.poll_once(core, wait=True)
        second = self.adapter.poll_once(core, wait=True)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(self.stub.sends()), 1)

    def test_pairing_flow_binds_uuid(self):
        record = self.store.create_pairing_code("signal", "alpha")
        core = self.core(lambda *a: {"summary": "done"})
        self.seed(core)
        self.stub.envelopes = [envelope(
            1700000001000, "pair " + record["code"])]
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual(results[0]["status"], "paired")
        principal = self.store.find_principal(
            "signal", SENDER_UUID)
        self.assertEqual(principal.profile, "alpha")
        self.assertIn("Paired",
                      self.stub.sends()[-1][2]["message"])

    def test_allowlist_denial_reply(self):
        core = self.core(lambda *a: {"summary": "done"})
        self.seed(core)
        self.stub.envelopes = [envelope(1700000001000, "task")]
        results = self.adapter.poll_once(core, wait=True)
        self.assertEqual([r["status"] for r in results],
                         ["refused_not_allowlisted"])
        self.assertIn("styx gateway signal pair",
                      self.stub.sends()[-1][2]["message"])
        self.assertEqual(self.stub.sends()[-1][2]["recipients"],
                         [SENDER_NUMBER])

    def test_approval_reply_flow(self):
        self.store.add_principal(Principal(
            channel="signal", platform_user_id=SENDER_UUID,
            profile="alpha"))
        core_holder = {}

        def runner(principal, chat_id, text, approval_callback,
                   allowed_tools):
            verdict = approval_callback(
                "rm -rf build", "/ws", "high", ["destructive"])
            return {"summary": "verdict %s" % verdict}

        core = self.core(runner)
        core_holder["core"] = core
        self.seed(core)
        self.stub.envelopes = [
            envelope(1700000001000, "do the risky thing")]
        results = self.adapter.poll_once(core, wait=False)
        deadline = time.time() + 10
        prompt = ""
        while time.time() < deadline:
            sends = self.stub.sends()
            if sends:
                prompt = sends[-1][2]["message"]
                break
            time.sleep(0.02)
        match = re.search(r"approve ([0-9a-f]{8})", prompt)
        self.assertIsNotNone(match, prompt)
        self.stub.envelopes = [
            envelope(1700000001000, "do the risky thing"),
            envelope(1700000002000,
                     "approve " + match.group(1))]
        reply_results = self.adapter.poll_once(core, wait=True)
        self.assertEqual([r["status"] for r in reply_results],
                         ["approval_approve"])
        deadline = time.time() + 10
        while time.time() < deadline and not results:
            time.sleep(0.02)
        self.assertEqual(results[0]["reply"], "verdict True")
        # The approval ack and the verdict reply race; either
        # order is correct, so wait for the verdict send itself.
        deadline = time.time() + 10
        texts = []
        while time.time() < deadline:
            texts = [c[2]["message"] for c in self.stub.sends()]
            if "verdict True" in texts:
                break
            time.sleep(0.02)
        self.assertIn("verdict True", texts)

    def test_send_splits_at_4000(self):
        result = self.adapter.send_message(
            SENDER_NUMBER, "x" * 9000)
        sends = self.stub.sends()
        self.assertEqual(
            [len(c[2]["message"]) for c in sends],
            [4000, 4000, 1000])
        self.assertTrue(all(
            c[2]["recipients"] == [SENDER_NUMBER]
            and c[2]["number"] == OWN_NUMBER for c in sends))
        self.assertEqual(result["timestamp"], "1700000099000")

    def test_missing_number_refuses(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            bare = SignalAdapter(api_base=self.stub.base)
        core = self.core(lambda *a: {})
        with self.assertRaises(SignalError) as caught:
            bare.send_message(SENDER_NUMBER, "hi")
        self.assertIn("STYX_SIGNAL_NUMBER", str(caught.exception))
        with self.assertRaises(SignalError):
            bare.poll_once(core)
        with self.assertRaises(SignalError):
            bare.run(core, max_rounds=1)
        with self.assertRaises(SignalError):
            self.adapter.send_message("", "hi")

    def test_send_http_error_and_invalid_json(self):
        self.stub.send_error = "recipient not registered"
        with self.assertRaises(SignalError) as caught:
            self.adapter.send_message(SENDER_NUMBER, "hi")
        self.assertIn("Signal send failed with HTTP 400",
                      str(caught.exception))
        self.assertIn("recipient not registered",
                      str(caught.exception))
        self.stub.send_error = ""
        self.stub.bad_json_once = True
        with self.assertRaises(SignalError) as caught:
            self.adapter.send_message(SENDER_NUMBER, "hi")
        self.assertIn("invalid JSON", str(caught.exception))

    def test_run_loop_rounds_and_sleep(self):
        sleeps = []
        adapter = SignalAdapter(
            number=OWN_NUMBER, api_base=self.stub.base,
            sleep_fn=sleeps.append)
        rounds = adapter.run(
            self.core(lambda *a: {"summary": "done"}),
            max_rounds=3, poll_interval=0.5)
        self.assertEqual(rounds, 3)
        self.assertEqual(sleeps, [0.5, 0.5])
        self.assertEqual(len(self.stub.receives()), 3)

    def test_cron_delivery_signal_target(self):
        deliver = _gateway_deliver_fn(
            SimpleNamespace(api_base=self.stub.base))
        with mock.patch.dict(os.environ, {
                "STYX_SIGNAL_NUMBER": OWN_NUMBER}):
            outcome = deliver(
                {"delivery_target": "signal:" + SENDER_NUMBER},
                "cron summary")
        self.assertEqual(outcome,
                         "delivered to signal chat "
                         + SENDER_NUMBER)
        sends = self.stub.sends()
        self.assertEqual(sends[-1][2]["recipients"],
                         [SENDER_NUMBER])
        self.assertEqual(sends[-1][2]["message"], "cron summary")
        with self.assertRaises(ValueError) as caught:
            deliver({"delivery_target": "whatsapp:+123"}, "hi")
        self.assertIn("signal:<recipient>",
                      str(caught.exception))

    def test_cli_status_and_pair(self):
        env = {"STYX_HOME": os.path.join(self.tmp.name, "home"),
               "STYX_SIGNAL_NUMBER": OWN_NUMBER,
               "STYX_WORKSPACE": self.tmp.name}
        args = SimpleNamespace(
            channel="signal", action="status",
            api_base=self.stub.base, profile="",
            workspace=self.tmp.name)
        out = io.StringIO()
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(out):
                code = cmd_gateway(args)
        self.assertEqual(code, 0)
        status = json.loads(out.getvalue())
        self.assertEqual(status["channel"], "signal")
        self.assertTrue(status["configured"])
        self.assertEqual(status["allowlisted"], [])
        args.action = "pair"
        args.pair_permission_mode = "ask"
        args.tool = []
        out = io.StringIO()
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(out):
                code = cmd_gateway(args)
        self.assertEqual(code, 0)
        self.assertIn("Pairing code:", out.getvalue())
        self.assertIn("Signal number", out.getvalue())


if __name__ == "__main__":
    unittest.main()
