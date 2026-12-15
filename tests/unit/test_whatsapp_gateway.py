"""WhatsApp gateway adapter: official Cloud API send + webhook.

Stub Graph API on loopback; webhook server on loopback with a
real HMAC signature. Tokens/secrets are sentinels that must
never appear in status, errors, or replies.
"""
import contextlib
import hashlib
import hmac
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.gateway import (  # noqa: E402
    GatewayCore, GatewayStore, Principal, WhatsAppAdapter,
    WhatsAppError)
from styx_harness.persistence_cli import (  # noqa: E402
    _gateway_deliver_fn, cmd_gateway)

TOKEN = "wa-token-sentinel-123"
APP_SECRET = "wa-app-secret-sentinel"
VERIFY = "wa-verify-sentinel"
PHONE_ID = "123456789012345"
SENDER = "15550002222"


class StubGraph:
    def __init__(self):
        self.calls = []  # (path, headers, body)
        self.error = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get(
                    "Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                outer.calls.append((
                    self.path,
                    {k.lower(): v for k, v in
                     self.headers.items()},
                    body))
                if outer.error:
                    payload = json.dumps(
                        {"error": outer.error}).encode()
                    code = 400
                else:
                    payload = json.dumps({
                        "messaging_product": "whatsapp",
                        "contacts": [{"input": SENDER,
                                      "wa_id": SENDER}],
                        "messages": [{"id": "wamid.out1"}],
                    }).encode()
                    code = 200
                self.send_response(code)
                self.send_header("Content-Type",
                                 "application/json")
                self.send_header("Content-Length",
                                 str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = "http://127.0.0.1:%d" % \
            self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def payload(text="hello styx", message_id="wamid.in1",
            sender=SENDER):
    return {"object": "whatsapp_business_account", "entry": [{
        "id": "waba1", "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": PHONE_ID},
            "contacts": [{"wa_id": sender,
                          "profile": {"name": "Darren Test"}}],
            "messages": [{"from": sender, "id": message_id,
                          "timestamp": "1700000000",
                          "type": "text",
                          "text": {"body": text}}],
            "statuses": [{"id": "wamid.old",
                          "status": "delivered"}],
        }}]}]}


class WhatsAppGatewayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.stub = StubGraph()
        self.addCleanup(self.stub.close)
        self.store = GatewayStore(
            os.path.join(self.tmp.name, "gateway"))
        self.sent = []
        self.tasks = []

    def adapter(self, **kw):
        kw.setdefault("token", TOKEN)
        kw.setdefault("phone_number_id", PHONE_ID)
        kw.setdefault("verify_token", VERIFY)
        kw.setdefault("app_secret", APP_SECRET)
        kw.setdefault("api_base", self.stub.base)
        return WhatsAppAdapter(**kw)

    def core(self, runner=None):
        def default_runner(principal, chat_id, text,
                           approval_callback, allowed_tools):
            self.tasks.append(text)
            return {"summary": "did: " + text,
                    "session_id": "s1", "status": "finished",
                    "denied_actions": []}
        return GatewayCore(
            self.store, runner or default_runner,
            lambda ch, chat, text: self.sent.append(
                (ch, chat, text)),
            approval_timeout=5.0)

    def test_status_never_leaks_secrets(self):
        status = self.adapter().status()
        self.assertTrue(status["configured"])
        self.assertTrue(status["can_send"])
        blob = json.dumps(status)
        for secret in (TOKEN, APP_SECRET, VERIFY):
            self.assertNotIn(secret, blob)
        with mock.patch.dict(os.environ, {}, clear=True):
            bare = WhatsAppAdapter()
        self.assertFalse(bare.configured)
        self.assertIn("STYX_WHATSAPP_TOKEN",
                      bare.status()["detail"])

    def test_send_text_shape_and_chunking(self):
        result = self.adapter().send_message(
            "+" + SENDER, "x" * 5000)
        self.assertEqual(result["messages"][0]["id"],
                         "wamid.out1")
        self.assertEqual(len(self.stub.calls), 2)
        path, headers, body = self.stub.calls[0]
        self.assertEqual(
            path, "/v26.0/%s/messages" % PHONE_ID)
        self.assertEqual(headers["authorization"],
                         "Bearer " + TOKEN)
        self.assertEqual(body["messaging_product"], "whatsapp")
        self.assertEqual(body["to"], SENDER)
        self.assertEqual(body["type"], "text")
        self.assertEqual(len(body["text"]["body"]), 4096)
        self.assertEqual(
            len(self.stub.calls[1][2]["text"]["body"]), 904)

    def test_send_refusals(self):
        with self.assertRaises(WhatsAppError):
            self.adapter().send_message("not-a-number", "hi")
        with self.assertRaises(WhatsAppError):
            self.adapter(token="").send_message(SENDER, "hi")
        # Token must not travel over plain HTTP off loopback.
        with self.assertRaises(WhatsAppError) as caught:
            self.adapter(
                api_base="http://graph.example.com"
            ).send_message(SENDER, "hi")
        self.assertIn("plain HTTP", str(caught.exception))
        with self.assertRaises(WhatsAppError):
            self.adapter(graph_version="latest"
                         ).send_message(SENDER, "hi")

    def test_send_error_scrubs_secrets(self):
        self.stub.error = {
            "message": "bad token " + TOKEN + " secret "
                       + APP_SECRET,
            "code": 190}
        with self.assertRaises(WhatsAppError) as caught:
            self.adapter().send_message(SENDER, "hi")
        text = str(caught.exception)
        self.assertIn("HTTP 400", text)
        self.assertIn("code 190", text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(APP_SECRET, text)

    def test_parse_webhook_text_interactive_and_statuses(self):
        messages = WhatsAppAdapter.parse_webhook(payload())
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].platform_user_id, SENDER)
        self.assertEqual(messages[0].platform_username,
                         "Darren Test")
        interactive = payload()
        item = interactive["entry"][0]["changes"][0]["value"][
            "messages"][0]
        item.pop("text")
        item["type"] = "interactive"
        item["interactive"] = {
            "button_reply": {"id": "approve", "title": "Approve"}}
        messages = WhatsAppAdapter.parse_webhook(interactive)
        self.assertEqual(messages[0].text, "Approve")
        self.assertEqual(WhatsAppAdapter.parse_webhook({}), [])
        self.assertEqual(
            WhatsAppAdapter.parse_webhook({"entry": [{
                "changes": [{"value": {"statuses": [
                    {"id": "wamid.x", "status": "read"}]}}]}]}),
            [])

    def test_challenge_and_signature(self):
        adapter = self.adapter()
        self.assertEqual(adapter.verify_challenge({
            "hub.mode": "subscribe",
            "hub.verify_token": VERIFY,
            "hub.challenge": "42"}), "42")
        self.assertIsNone(adapter.verify_challenge({
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "42"}))
        raw = json.dumps(payload()).encode()
        good = "sha256=" + hmac.new(
            APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        self.assertTrue(adapter.verify_signature(raw, good))
        self.assertFalse(
            adapter.verify_signature(raw + b" ", good))
        self.assertFalse(adapter.verify_signature(raw, ""))
        self.assertFalse(self.adapter(app_secret=""
                                      ).verify_signature(raw, good))

    def test_handle_webhook_pairing_allowlist_and_dedupe(self):
        adapter = self.adapter()
        core = self.core()
        # Not allowlisted: refused, no task runs.
        results = adapter.handle_webhook(
            core, payload(message_id="wamid.a"), wait=True)
        self.assertEqual(results[0]["status"],
                         "refused_not_allowlisted")
        self.assertEqual(self.tasks, [])
        # Pair with an operator code, then a task runs.
        record = self.store.create_pairing_code(
            "whatsapp", "default")
        results = adapter.handle_webhook(
            core, payload("pair " + record["code"],
                          message_id="wamid.b"), wait=True)
        self.assertEqual(results[0]["status"], "paired")
        results = adapter.handle_webhook(
            core, payload("summarize the repo",
                          message_id="wamid.c"), wait=True)
        self.assertEqual(results[0]["status"], "finished")
        self.assertEqual(self.tasks, ["summarize the repo"])
        self.assertIn("did: summarize the repo",
                      self.sent[-1][2])
        # Meta retry of the same delivery: deduplicated.
        results = adapter.handle_webhook(
            core, payload("summarize the repo",
                          message_id="wamid.c"), wait=True)
        self.assertEqual(results, [])
        self.assertEqual(self.tasks, ["summarize the repo"])

    def test_approval_reply_flow(self):
        adapter = self.adapter()
        self.store.add_principal(Principal(
            channel="whatsapp", platform_user_id=SENDER))
        verdicts = []

        def runner(principal, chat_id, text, approval_callback,
                   allowed_tools):
            verdicts.append(approval_callback(
                "bash:rm x", self.tmp.name, "high", []))
            return {"summary": "done", "session_id": "s2",
                    "status": "finished", "denied_actions": []}

        core = self.core(runner)
        adapter.handle_webhook(
            core, payload("clean up", message_id="wamid.t1"))
        deadline = time.time() + 5
        prompt = ""
        while time.time() < deadline:
            for _ch, _chat, text in self.sent:
                if "approve " in text:
                    prompt = text
            if prompt:
                break
            time.sleep(0.02)
        self.assertTrue(prompt, "approval prompt was sent")
        digest = prompt.split("approve ")[1].split()[0]
        # A bare yes approves nothing (treated as a new task
        # only after the pending approval times out, so send
        # the exact hash reply instead).
        adapter.handle_webhook(
            core, payload("approve " + digest,
                          message_id="wamid.t2"), wait=True)
        deadline = time.time() + 5
        while not verdicts and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(verdicts, [True])

    def test_webhook_server_handshake_signature_and_ack(self):
        adapter = self.adapter()
        self.store.add_principal(Principal(
            channel="whatsapp", platform_user_id=SENDER))
        server = adapter.make_server(
            self.core(), host="127.0.0.1", port=0)
        thread = threading.Thread(
            target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:%d" % server.server_address[1]
        query = urllib.parse.urlencode({
            "hub.mode": "subscribe",
            "hub.verify_token": VERIFY,
            "hub.challenge": "challenge-9"})
        with urllib.request.urlopen(
                base + "/webhook?" + query, timeout=5) as resp:
            self.assertEqual(resp.read().decode(), "challenge-9")
        bad = urllib.parse.urlencode({
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "challenge-9"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(
                base + "/webhook?" + bad, timeout=5)
        self.assertEqual(caught.exception.code, 403)
        raw = json.dumps(payload(
            "via webhook", message_id="wamid.w1")).encode()
        unsigned = urllib.request.Request(
            base + "/webhook", data=raw, method="POST",
            headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(unsigned, timeout=5)
        self.assertEqual(caught.exception.code, 401)
        self.assertEqual(self.tasks, [])
        signature = "sha256=" + hmac.new(
            APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        signed = urllib.request.Request(
            base + "/webhook", data=raw, method="POST",
            headers={"Content-Type": "application/json",
                     "X-Hub-Signature-256": signature})
        with urllib.request.urlopen(signed, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
        deadline = time.time() + 5
        while not self.tasks and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.tasks, ["via webhook"])

    def test_run_requires_all_four_env_values(self):
        with self.assertRaises(WhatsAppError) as caught:
            self.adapter(app_secret="").run(self.core(),
                                            max_rounds=1)
        self.assertIn("STYX_WHATSAPP_APP_SECRET",
                      str(caught.exception))

    def test_cron_delivery_and_cli_status_pair(self):
        env = {"STYX_WHATSAPP_TOKEN": TOKEN,
               "STYX_WHATSAPP_PHONE_NUMBER_ID": PHONE_ID,
               "STYX_WHATSAPP_VERIFY_TOKEN": VERIFY,
               "STYX_WHATSAPP_APP_SECRET": APP_SECRET,
               "STYX_HOME": os.path.join(self.tmp.name, "home"),
               "STYX_WORKSPACE": self.tmp.name}
        args = SimpleNamespace(api_base=self.stub.base)
        deliver = _gateway_deliver_fn(args)
        with mock.patch.dict(os.environ, env):
            outcome = deliver(
                {"delivery_target": "whatsapp:+" + SENDER},
                "cron summary")
        self.assertEqual(outcome,
                         "delivered to whatsapp chat +" + SENDER)
        self.assertEqual(
            self.stub.calls[-1][2]["text"]["body"],
            "cron summary")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError) as caught:
                deliver({"delivery_target":
                         "whatsapp:" + SENDER}, "hi")
        self.assertIn("STYX_WHATSAPP_TOKEN",
                      str(caught.exception))
        cli_args = SimpleNamespace(
            channel="whatsapp", action="status",
            api_base=self.stub.base, profile="",
            workspace=self.tmp.name)
        out = io.StringIO()
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(out):
                code = cmd_gateway(cli_args)
        self.assertEqual(code, 0)
        status = json.loads(out.getvalue())
        self.assertEqual(status["channel"], "whatsapp")
        self.assertTrue(status["configured"])
        self.assertNotIn(TOKEN, out.getvalue())
        cli_args.action = "pair"
        cli_args.pair_permission_mode = "ask"
        cli_args.tool = []
        out = io.StringIO()
        with mock.patch.dict(os.environ, env):
            with contextlib.redirect_stdout(out):
                code = cmd_gateway(cli_args)
        self.assertEqual(code, 0)
        self.assertIn("Pairing code:", out.getvalue())
        self.assertIn("WhatsApp business number",
                      out.getvalue())


if __name__ == "__main__":
    unittest.main()
