"""Email gateway adapter: IMAP UID polling, pairing, approvals.

Stub IMAP/SMTP objects injected via factories; the fake
password must never appear in state, status, or errors.
"""
import email.message
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.gateway import (  # noqa: E402
    EmailAdapter, EmailError, GatewayCore, GatewayStore, Principal)
from styx_harness.persistence_cli import _gateway_deliver_fn  # noqa: E402

FAKE_PASSWORD = "fake-app-password-12345"
BOT = "styx@example.com"
USER = "darren@example.com"


def make_raw(sender=USER, subject="task", body="do the thing",
             extra_headers=None):
    message = email.message.EmailMessage()
    message["From"] = sender
    message["To"] = BOT
    message["Subject"] = subject
    for key, value in (extra_headers or {}).items():
        message[key] = value
    message.set_content(body)
    return message.as_bytes()


class StubImap:
    def __init__(self, mailbox):
        self.mailbox = mailbox  # uid -> raw bytes
        self.logged_in = None
        self.selected = None

    def login(self, username, password):
        self.logged_in = (username, password)
        return "OK", [b"logged in"]

    def select(self, mailbox, readonly=False):
        self.selected = (mailbox, readonly)
        return "OK", [str(len(self.mailbox)).encode()]

    def uid(self, command, *args):
        if command == "search":
            criteria = args[-1]
            if criteria == "ALL":
                uids = sorted(self.mailbox)
            else:  # "UID n:*" - IMAP returns the last message
                # even when n is past it; the adapter filters.
                start = int(criteria.split()[1].split(":")[0])
                uids = [u for u in sorted(self.mailbox)
                        if u >= start]
                if not uids and self.mailbox:
                    uids = [max(self.mailbox)]
            return "OK", [" ".join(str(u) for u in uids).encode()]
        if command == "fetch":
            uid = int(args[0])
            raw = self.mailbox.get(uid, b"")
            return "OK", [(b"%d (RFC822 {%d}" % (uid, len(raw)),
                           raw), b")"]
        return "NO", [b"unknown"]

    def logout(self):
        return "BYE", [b"bye"]


class StubSmtp:
    def __init__(self, sent):
        self.sent = sent
        self.started_tls = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        self.started_tls = True

    def login(self, username, password):
        self.sent.append(("login", username))

    def send_message(self, message):
        self.sent.append(("message", message))


def make_adapter(mailbox=None, sent=None, **kwargs):
    mailbox = {} if mailbox is None else mailbox
    sent = [] if sent is None else sent
    kwargs.setdefault("address", BOT)
    kwargs.setdefault("password", FAKE_PASSWORD)
    kwargs.setdefault("imap_host", "imap.example.com")
    kwargs.setdefault("smtp_host", "smtp.example.com")
    kwargs.setdefault(
        "imap_factory", lambda host, port: StubImap(mailbox))
    kwargs.setdefault(
        "smtp_factory", lambda host, port: StubSmtp(sent))
    return EmailAdapter(**kwargs)


class EmailGatewayTests(unittest.TestCase):
    def setUp(self):
        # Background approval threads may still write gateway
        # state during teardown; cleanup must not race them.
        self.tmp = tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True)
        self.store = GatewayStore(
            os.path.join(self.tmp.name, "gateway"))
        self.sent = []
        self.mailbox = {}
        self.tasks = []

    def tearDown(self):
        self.tmp.cleanup()

    def core(self, runner=None, approval_timeout=5.0):
        def default_runner(principal, chat_id, text,
                           approval_callback, allowed_tools):
            self.tasks.append((principal.platform_user_id, text))
            return {"summary": "done: " + text,
                    "session_id": "s1", "status": "finished"}

        def send_fn(channel, chat_id, text):
            adapter = make_adapter(self.mailbox, self.sent)
            adapter.send_message(chat_id, text)

        return GatewayCore(self.store, runner or default_runner,
                           send_fn,
                           approval_timeout=approval_timeout)

    def allowlist(self):
        self.store.add_principal(Principal(
            channel="email", platform_user_id=USER,
            profile="default", permission_mode="ask"))

    def sent_bodies(self):
        return [m.get_content() for kind, m in self.sent
                if kind == "message"]

    def test_status_never_shows_password(self):
        adapter = make_adapter()
        self.assertTrue(adapter.configured)
        status = adapter.status()
        self.assertNotIn(FAKE_PASSWORD, str(status))
        self.assertEqual(status["address"], BOT)
        self.assertIn("SPF/DKIM/DMARC", status["identity"])

    def test_unconfigured_raises_named_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            adapter = EmailAdapter()
        self.assertFalse(adapter.configured)
        with self.assertRaises(EmailError) as ctx:
            adapter.poll_once(self.core())
        self.assertIn("STYX_EMAIL_ADDRESS", str(ctx.exception))
        self.assertIn("STYX_EMAIL_PASSWORD", str(ctx.exception))

    def test_first_poll_seeds_cursor_no_replay(self):
        self.allowlist()
        self.mailbox[1] = make_raw(body="old task")
        self.mailbox[2] = make_raw(body="older approval")
        adapter = make_adapter(self.mailbox, self.sent)
        results = adapter.poll_once(self.core(), wait=True)
        self.assertEqual(results, [])
        self.assertEqual(self.tasks, [])
        self.assertEqual(adapter.cursor, 2)
        # A new message after seeding is handled.
        self.mailbox[3] = make_raw(body="new task")
        adapter.poll_once(self.core(), wait=True)
        self.assertEqual(self.tasks, [(USER, "new task")])
        self.assertTrue(any("done: new task" in body
                            for body in self.sent_bodies()))

    def test_empty_mailbox_seeds_at_zero(self):
        self.allowlist()
        adapter = make_adapter(self.mailbox, self.sent)
        adapter.poll_once(self.core(), wait=True)
        self.assertEqual(adapter.cursor, 0)
        self.mailbox[1] = make_raw(body="first task")
        adapter.poll_once(self.core(), wait=True)
        self.assertEqual(self.tasks, [(USER, "first task")])

    def test_not_allowlisted_refused(self):
        adapter = make_adapter(self.mailbox, self.sent, cursor=0)
        self.mailbox[1] = make_raw(body="do it")
        adapter.poll_once(self.core(), wait=True)
        self.assertEqual(self.tasks, [])
        self.assertTrue(any("Not allowlisted" in body
                            for body in self.sent_bodies()))

    def test_pairing_by_email_body(self):
        record = self.store.create_pairing_code(
            "email", "default")
        adapter = make_adapter(self.mailbox, self.sent, cursor=0)
        self.mailbox[1] = make_raw(
            body="pair %s\n\n-- \nDarren" % record["code"])
        adapter.poll_once(self.core(), wait=True)
        principal = self.store.find_principal("email", USER)
        self.assertIsNotNone(principal)
        self.assertTrue(any("Paired" in body
                            for body in self.sent_bodies()))

    def test_own_auto_and_dmarc_fail_skipped(self):
        self.allowlist()
        adapter = make_adapter(self.mailbox, self.sent, cursor=0)
        self.mailbox[1] = make_raw(sender=BOT, body="own reply")
        self.mailbox[2] = make_raw(
            body="bounce", extra_headers={
                "Auto-Submitted": "auto-replied"})
        self.mailbox[3] = make_raw(
            body="spoofed", extra_headers={
                "Authentication-Results":
                    "mx.example.com; dmarc=fail header.from=x"})
        self.mailbox[4] = make_raw(body="real task")
        adapter.poll_once(self.core(), wait=True)
        self.assertEqual(self.tasks, [(USER, "real task")])
        self.assertEqual(adapter.cursor, 4)

    def test_quoted_approval_reply_matches_exactly(self):
        self.allowlist()
        seen = {}

        def runner(principal, chat_id, text, approval_callback,
                   allowed_tools):
            seen["verdict"] = approval_callback(
                "bash: rm file", "/tmp", "high", ["destructive"])
            return {"summary": "ran", "session_id": "s2",
                    "status": "finished"}

        adapter = make_adapter(self.mailbox, self.sent, cursor=0)
        core = self.core(runner=runner, approval_timeout=10.0)
        self.mailbox[1] = make_raw(body="clean up")
        adapter.poll_once(core)  # task thread waits on approval
        prompt = ""
        for _ in range(100):
            bodies = self.sent_bodies()
            if bodies:
                prompt = bodies[-1]
                break
            time.sleep(0.05)
        self.assertIn("approve ", prompt)
        approval_hash = prompt.split("approve ")[1].split()[0]
        self.mailbox[2] = make_raw(
            body="approve %s\n\nOn Tue, Styx wrote:\n> %s"
                 % (approval_hash, prompt.replace("\n", "\n> ")))
        adapter.poll_once(core, wait=True)
        for _ in range(100):
            if "verdict" in seen:
                break
            time.sleep(0.05)
        self.assertIs(seen.get("verdict"), True)

    def test_send_message_headers_and_redaction(self):
        adapter = make_adapter(self.mailbox, self.sent)
        result = adapter.send_message(
            USER, "hello " + FAKE_PASSWORD)
        self.assertEqual(result["to"], USER)
        message = [m for kind, m in self.sent
                   if kind == "message"][0]
        self.assertEqual(message["From"], BOT)
        self.assertEqual(message["To"], USER)
        self.assertNotIn(FAKE_PASSWORD, message.get_content())
        with self.assertRaises(EmailError):
            adapter.send_message("not-an-address", "hi")

    def test_smtp_error_redacts_password(self):
        def bad_factory(host, port):
            raise OSError("auth failed for " + FAKE_PASSWORD)

        adapter = make_adapter(smtp_factory=bad_factory)
        with self.assertRaises(EmailError) as ctx:
            adapter.send_message(USER, "hi")
        self.assertNotIn(FAKE_PASSWORD, str(ctx.exception))

    def test_env_configuration(self):
        env = {
            "STYX_EMAIL_ADDRESS": "Bot@Example.com",
            "STYX_EMAIL_PASSWORD": FAKE_PASSWORD,
            "STYX_EMAIL_IMAP_HOST": "imap.example.com",
            "STYX_EMAIL_SMTP_HOST": "smtp.example.com",
            "STYX_EMAIL_SMTP_TLS": "starttls",
            "STYX_EMAIL_SMTP_PORT": "587",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            adapter = EmailAdapter()
        self.assertTrue(adapter.configured)
        self.assertEqual(adapter.address, "bot@example.com")
        self.assertEqual(adapter.smtp_tls, "starttls")
        self.assertEqual(adapter.smtp_port, 587)

    def test_cron_delivery_email_target(self):
        env = {
            "STYX_EMAIL_ADDRESS": BOT,
            "STYX_EMAIL_PASSWORD": FAKE_PASSWORD,
            "STYX_EMAIL_IMAP_HOST": "imap.example.com",
            "STYX_EMAIL_SMTP_HOST": "smtp.example.com",
        }
        sent = []
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch(
                    "styx_harness.gateway.EmailAdapter._connect_smtp",
                    lambda self: StubSmtp(sent)):
            deliver = _gateway_deliver_fn(SimpleNamespace())
            result = deliver(
                {"delivery_target": "email:" + USER}, "briefing")
        self.assertIn(USER, result)
        self.assertTrue(any(
            kind == "message" and "briefing" in m.get_content()
            for kind, m in sent))

    def test_run_rounds(self):
        self.allowlist()
        adapter = make_adapter(self.mailbox, self.sent,
                               sleep_fn=lambda s: None)
        rounds = adapter.run(self.core(), max_rounds=2,
                             poll_interval=0)
        self.assertEqual(rounds, 2)
        self.assertEqual(adapter.cursor, 0)


if __name__ == "__main__":
    unittest.main()
