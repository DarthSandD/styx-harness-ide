"""Stage 5 persistence surfaces tests.

Profiles, durable cron, messaging gateway, recipes and DAG, MCP
full scopes, code plugins, terminal backends. Everything runs
against local stubs and scripted providers: STYX_API_KEY is not
set in this environment and no real message is ever sent. The
Telegram tests use a stub Bot API server on loopback; the token
is a fake test value that must never appear in state or output.
"""
import hashlib
import json
import os
import sys
import tempfile
import textwrap
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.cronjobs import (
    CronSchedule, CronStore, daemon_loop, run_job_once, tick)
from styx_harness.gateway import (
    GatewayCore, GatewayStore, InboundMessage, Principal,
    TelegramAdapter, WhatsAppAdapter, approval_hash)
from styx_harness.instructions import MemoryInbox
from styx_harness.logging.audit import redact_text
from styx_harness.mcp import McpRegistry, merge_scopes
from styx_harness.plugins import PluginRegistry
from styx_harness.profiles import ProfileStore, strip_secrets
from styx_harness.recipes import (
    RecipeLibrary, RecipeRunner, parse_yaml_subset, validate_recipe)
from styx_harness.sessions.manager import SessionManager
from styx_harness.skills import SkillLibrary
from styx_harness.terminal_backends import TerminalBackend

FAKE_TOKEN = "123456789:AAFakeTestTokenValue0123456789abcd"


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_json(path, data):
    write(path, json.dumps(data))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.tmp.name, "styx")
        self.store = ProfileStore(base=self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_profile_preserves_legacy_paths(self):
        profile = self.store.resolve("default")
        self.assertEqual(profile.home, self.base)
        self.assertEqual(profile.data_dir, os.path.join(".", "data"))
        self.assertTrue(profile.is_default)

    def test_create_use_and_selection_order(self):
        self.store.create("alpha")
        self.store.create("beta")
        self.assertEqual(
            [p.name for p in self.store.list_profiles()],
            ["default", "alpha", "beta"])
        self.store.use("alpha")
        self.assertEqual(self.store.selected_name(), "alpha")
        with mock.patch.dict(os.environ, {"STYX_PROFILE": "beta"}):
            self.assertEqual(self.store.selected_name(), "beta")
            self.assertEqual(
                self.store.selected_name("alpha"), "alpha")
        with self.assertRaises(ValueError):
            self.store.create("alpha")
        with self.assertRaises(ValueError):
            self.store.create("Bad Name!")
        with self.assertRaises(ValueError):
            self.store.use("ghost")

    def test_delete_needs_explicit_confirm(self):
        self.store.create("alpha")
        with self.assertRaises(ValueError):
            self.store.delete("alpha")
        self.assertTrue(os.path.isdir(
            os.path.join(self.base, "profiles", "alpha")))
        self.store.use("alpha")
        result = self.store.delete("alpha", confirm=True)
        self.assertTrue(result["current_reset_to_default"])
        self.assertEqual(self.store.current_name(), "default")
        with self.assertRaises(ValueError):
            self.store.delete("default", confirm=True)

    def test_isolation_memory_skill_session(self):
        alpha = self.store.create("alpha")
        beta = self.store.create("beta")
        workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(workspace)
        # Memory in alpha only.
        memory_a = MemoryInbox(alpha.data_dir, styx_home=alpha.home)
        entry = memory_a.propose("memory", "alpha-only fact",
                                 source="test")
        memory_a.approve(entry["id"])
        memory_b = MemoryInbox(beta.data_dir, styx_home=beta.home)
        self.assertIn("alpha-only fact",
                      memory_a.snapshot()["memory"])
        self.assertNotIn("alpha-only fact",
                         memory_b.snapshot()["memory"])
        # Skill in alpha only.
        write(os.path.join(alpha.home, "skills", "alpha-skill",
                           "SKILL.md"),
              "---\nname: alpha-skill\ndescription: alpha only\n"
              "---\nBody.\n")
        skills_a = SkillLibrary.discover(
            workspace, trusted=False, styx_home=alpha.home)
        skills_b = SkillLibrary.discover(
            workspace, trusted=False, styx_home=beta.home)
        self.assertIn("alpha-skill", skills_a.names())
        self.assertNotIn("alpha-skill", skills_b.names())
        # Session in alpha only.
        sessions_a = SessionManager(alpha.data_dir)
        session = sessions_a.new_session("alpha task")
        sessions_b = SessionManager(beta.data_dir)
        self.assertEqual(
            [s["id"] for s in sessions_a.list_sessions()],
            [session["id"]])
        self.assertEqual(sessions_b.list_sessions(), [])

    def test_clone_copies_identity_not_sessions_or_secrets(self):
        alpha = self.store.create("alpha", description="source")
        write(os.path.join(alpha.home, "skills", "s1", "SKILL.md"),
              "---\nname: s1\ndescription: d\n---\nBody.\n")
        write(os.path.join(alpha.home, "memory", "MEMORY.md"),
              "remember this\n")
        write(os.path.join(alpha.home, "agents", "helper.md"),
              "---\nname: helper\ndescription: d\n---\nBody.\n")
        write(os.path.join(alpha.home, "data", "sessions", "x.json"),
              "{}")
        write(os.path.join(alpha.home, "trusted.json"),
              json.dumps({"workspaces": ["/tmp/ws"]}))
        write(os.path.join(alpha.home, "gateway", "allowlist.json"),
              json.dumps({"principals": []}))
        write(os.path.join(alpha.home, "bot.token"), FAKE_TOKEN)
        write_json(os.path.join(alpha.home, "settings.json"), {
            "permission_mode": "ask",
            "telegram_token": FAKE_TOKEN,
            "nested": {"api_key": "secret-value", "keep": 1},
        })
        result = self.store.clone("alpha", "gamma")
        gamma = self.store.resolve("gamma")
        self.assertTrue(os.path.isfile(os.path.join(
            gamma.home, "skills", "s1", "SKILL.md")))
        self.assertTrue(os.path.isfile(os.path.join(
            gamma.home, "memory", "MEMORY.md")))
        self.assertTrue(os.path.isfile(os.path.join(
            gamma.home, "agents", "helper.md")))
        self.assertFalse(os.path.exists(os.path.join(
            gamma.home, "data", "sessions", "x.json")))
        self.assertFalse(os.path.exists(os.path.join(
            gamma.home, "trusted.json")))
        self.assertFalse(os.path.exists(os.path.join(
            gamma.home, "gateway", "allowlist.json")))
        self.assertFalse(os.path.exists(os.path.join(
            gamma.home, "bot.token")))
        with open(os.path.join(gamma.home, "settings.json")) as fh:
            settings = json.load(fh)
        self.assertEqual(settings["permission_mode"], "ask")
        self.assertEqual(settings["nested"], {"keep": 1})
        self.assertNotIn("telegram_token", settings)
        excluded = " ".join(result["excluded"])
        self.assertIn("settings.json:telegram_token", excluded)
        self.assertIn("settings.json:nested.api_key", excluded)
        self.assertIn("bot.token", excluded)
        self.assertEqual(gamma.identity["cloned_from"], "alpha")

    def test_strip_secrets_lists_paths_not_values(self):
        clean, excluded = strip_secrets(
            {"a": {"token": "x", "b": 2}, "password": "y"})
        self.assertEqual(clean, {"a": {"b": 2}})
        self.assertEqual(sorted(excluded), ["a.token", "password"])


class CronScheduleTests(unittest.TestCase):
    def test_next_fire_basics(self):
        schedule = CronSchedule("30 9 * * 1")
        after = datetime(2026, 12, 11, 10, 0,
                         tzinfo=timezone.utc)  # Friday
        fire = schedule.next_fire(after)
        self.assertEqual(
            (fire.weekday(), fire.hour, fire.minute), (0, 9, 30))

    def test_steps_ranges_lists(self):
        schedule = CronSchedule("*/15 9-17 * * 1,3,5")
        after = datetime(2026, 12, 14, 9, 7,
                         tzinfo=timezone.utc)  # Monday
        self.assertEqual(schedule.next_fire(after).minute, 15)
        schedule = CronSchedule("0 0 1,15 * *")
        after = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(schedule.next_fire(after).day, 15)
        schedule = CronSchedule("5/20 * * * *")
        after = datetime(2026, 12, 2, 0, 6, tzinfo=timezone.utc)
        self.assertEqual(schedule.next_fire(after).minute, 25)

    def test_dom_dow_or_semantics(self):
        # 1st of month OR Monday: Dec 2026, after Wed Dec 2 the
        # next Monday is Dec 7, before Jan 1.
        schedule = CronSchedule("0 0 1 * 1")
        after = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
        fire = schedule.next_fire(after)
        self.assertEqual((fire.month, fire.day), (12, 7))

    def test_sunday_zero_and_seven(self):
        for expr in ("0 0 * * 0", "0 0 * * 7"):
            schedule = CronSchedule(expr)
            after = datetime(2026, 12, 12, 0, 0,
                             tzinfo=timezone.utc)  # Saturday
            self.assertEqual(schedule.next_fire(after).weekday(), 6)

    def test_invalid_schedules_error_clearly(self):
        for expr in ("* * * *", "61 * * * *", "0 0 * * mon",
                     "@daily", "*/0 * * * *", "5-2 * * * *",
                     "0 0 32 * *"):
            with self.assertRaises(ValueError, msg=expr):
                CronSchedule(expr)


def make_job(**overrides):
    job = {
        "id": "job1", "schedule": "* * * * *",
        "prompt": "do the thing", "profile": "alpha",
    }
    job.update(overrides)
    return job


class CronStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CronStore(os.path.join(self.tmp.name, "cron"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_job_validation(self):
        with self.assertRaises(ValueError):
            self.store.add_job(make_job(prompt="", recipe="x",
                                        skill="y"))
        with self.assertRaises(ValueError):
            self.store.add_job(make_job(
                tool_policy={"permission_mode": "trusted"}))
        with self.assertRaises(ValueError):
            self.store.add_job(make_job(delivery="pigeon"))
        job = self.store.add_job(make_job())
        self.assertEqual(job["profile"], "alpha")
        with self.assertRaises(ValueError):
            self.store.add_job(make_job())

    def test_tick_runs_due_job_and_delivers_file(self):
        self.store.add_job(make_job())
        now = datetime.now().astimezone().replace(second=30)
        # Baseline tick: first sight records, does not fire.
        self.assertEqual(
            tick(self.store, lambda job: {"status": "finished"}),
            [])
        later = now + timedelta(minutes=1)
        results = tick(
            self.store,
            lambda job: {"status": "finished",
                         "summary": "done it",
                         "session_id": "s1"},
            now=later)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "finished")
        delivery = results[0]["delivery"]
        self.assertTrue(delivery["ok"])
        with open(delivery["detail"]) as handle:
            self.assertIn("done it", handle.read())
        history = self.store.history(job_id="job1")
        self.assertEqual(history[-1]["profile"], "alpha")

    def test_idempotency_same_fire_never_twice(self):
        job = self.store.add_job(make_job())
        fire = datetime.now().astimezone()
        calls = []
        runner = lambda j: calls.append(1) or {
            "status": "finished", "summary": "ok"}
        first = run_job_once(self.store, job, runner, fire)
        second = run_job_once(self.store, job, runner, fire)
        self.assertEqual(first["status"], "finished")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(len(calls), 1)

    def test_missed_skip_and_run_once(self):
        self.store.add_job(make_job(id="skipper", missed="skip"))
        self.store.add_job(make_job(id="catcher",
                                    missed="run_once"))
        base = datetime.now().astimezone().replace(
            second=0, microsecond=0)
        for job in self.store.load_jobs():
            self.store._update_job(
                job["id"],
                last_tick_at=(base - timedelta(minutes=10))
                .astimezone(timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ"))
        results = tick(
            self.store,
            lambda job: {"status": "finished", "summary": "ran"},
            now=base + timedelta(seconds=30))
        by_id = {r["job_id"]: r["status"] for r in results}
        # skipper: the current minute fire is on time, runs once.
        # catcher: one catch-up run for all missed fires.
        self.assertEqual(by_id.get("catcher"), "finished")
        self.assertEqual(len(results), 2)
        # A tick 5 minutes later with no tick in between: skipper
        # drops the stale fires, catcher runs once.
        results = tick(
            self.store,
            lambda job: {"status": "finished", "summary": "ran"},
            now=base + timedelta(minutes=5, seconds=30))
        self.assertEqual(len(results), 2)

    def test_overlap_skip_and_queue(self):
        self.store.add_job(make_job(id="skipper", overlap="skip"))
        self.store.add_job(make_job(id="queuer", overlap="queue"))
        # Simulate both already running.
        for job_id in ("skipper", "queuer"):
            self.store._append_history({
                "job_id": job_id, "status": "running",
                "profile": "alpha"})
        base = datetime.now().astimezone().replace(
            second=0, microsecond=0)
        for job in self.store.load_jobs():
            self.store._update_job(
                job["id"],
                last_tick_at=(base - timedelta(minutes=1))
                .astimezone(timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ"))
        results = tick(
            self.store,
            lambda job: {"status": "finished"},
            now=base + timedelta(seconds=10))
        by_id = {r["job_id"]: r["status"] for r in results}
        self.assertEqual(by_id["skipper"], "skipped")
        self.assertEqual(by_id["queuer"], "queued")
        # The queued run executes once the runner is free.
        self.store._append_history({
            "job_id": "queuer", "status": "finished",
            "profile": "alpha"})
        results = tick(
            self.store,
            lambda job: {"status": "finished", "summary": "queued"},
            now=base + timedelta(minutes=1, seconds=10))
        queued = [r for r in results if r["job_id"] == "queuer"]
        self.assertTrue(queued)
        self.assertEqual(queued[0]["status"], "finished")

    def test_dry_run_and_gateway_delivery_undelivered(self):
        job = self.store.add_job(make_job(delivery="gateway",
                                          delivery_target=""))
        base = datetime.now().astimezone().replace(second=0)
        self.store._update_job(
            "job1",
            last_tick_at=(base - timedelta(minutes=1))
            .astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        dry = tick(self.store, lambda j: {"status": "finished"},
                   now=base, dry_run=True)
        self.assertEqual(dry[0]["status"], "would_run")
        self.assertEqual(self.store.history(), [])
        record = run_job_once(
            self.store, job,
            lambda j: {"status": "finished", "summary": "hi"},
            base, trigger="manual")
        self.assertFalse(record["delivery"]["ok"])
        self.assertIn("no gateway is configured",
                      record["delivery"]["detail"])

    def test_daemon_lock_and_heartbeat(self):
        ticks = daemon_loop(
            self.store, lambda job: {"status": "finished"},
            interval_seconds=1, max_ticks=2,
            sleep_fn=lambda _s: None)
        self.assertEqual(ticks, 2)
        self.assertTrue(os.path.isfile(self.store.heartbeat_path))
        self.assertFalse(os.path.exists(self.store.lock_path))
        # A live lock holder blocks a second daemon.
        write_json(self.store.lock_path, {"pid": os.getpid()})
        other = CronStore(self.store.cron_dir)
        # Same pid is treated as own stale lock; use a live
        # foreign pid: the parent process.
        write_json(self.store.lock_path, {"pid": os.getppid()})
        with self.assertRaises(ValueError):
            daemon_loop(other, lambda job: {}, max_ticks=1,
                        sleep_fn=lambda _s: None)


class GatewayCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = GatewayStore(os.path.join(self.tmp.name, "gw"))
        self.sent = []
        self.runs = []

    def tearDown(self):
        self.tmp.cleanup()

    def _core(self, runner=None, timeout=5.0):
        def default_runner(principal, chat_id, text, callback,
                           tools):
            self.runs.append((principal.profile, chat_id, text,
                              tools))
            return {"status": "finished",
                    "summary": "ran for %s" % principal.profile,
                    "session_id": "sess-%s" % chat_id}
        return GatewayCore(
            self.store, runner or default_runner,
            lambda channel, chat, text: self.sent.append(
                (channel, chat, text)),
            approval_timeout=timeout)

    def _message(self, user="42", chat="100", text="hello"):
        return InboundMessage(channel="telegram",
                              platform_user_id=user,
                              chat_id=chat, text=text)

    def test_non_allowlisted_refused_and_pairing_flow(self):
        core = self._core()
        result = core.handle_message(self._message())
        self.assertEqual(result["status"],
                         "refused_not_allowlisted")
        self.assertEqual(self.runs, [])
        record = self.store.create_pairing_code("telegram", "alpha")
        result = core.handle_message(
            self._message(text="pair 000000"))
        self.assertEqual(result["status"], "pairing_refused")
        result = core.handle_message(
            self._message(text="pair %s" % record["code"]))
        self.assertEqual(result["status"], "paired")
        self.assertEqual(result["profile"], "alpha")
        # Code is one-use.
        result = core.handle_message(
            self._message(user="43", text="pair %s" % record["code"]))
        self.assertEqual(result["status"], "pairing_refused")

    def test_message_routes_to_correct_profile_and_session(self):
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="42",
            profile="alpha", allowed_tools=["read", "bash"]))
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="43",
            profile="beta"))
        core = self._core()
        core.handle_message(self._message(user="42", chat="100"))
        core.handle_message(self._message(user="43", chat="200"))
        self.assertEqual(self.runs[0][0], "alpha")
        self.assertEqual(self.runs[1][0], "beta")
        self.assertEqual(self.runs[0][3], ["bash", "read"])
        binding = self.store.chat_session("telegram", "100")
        self.assertEqual(binding["profile"], "alpha")
        self.assertEqual(binding["session_id"], "sess-100")

    def test_approval_approve_and_deny_bound_to_hash(self):
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="42",
            profile="alpha"))
        verdicts = []

        def runner(principal, chat_id, text, callback, tools):
            verdict = callback("rm -rf build", "/ws", "high",
                               ["destructive"])
            verdicts.append(verdict)
            return {"status": "finished",
                    "summary": "verdict %s" % verdict,
                    "session_id": "s1"}

        core = self._core(runner=runner)
        digest = approval_hash("rm -rf build", "/ws")

        def run_task():
            core.handle_message(self._message(text="clean up"))

        thread = threading.Thread(target=run_task)
        thread.start()
        # Wait for the prompt, then approve with the exact hash.
        for _ in range(100):
            if any(digest in text for _c, _chat, text in self.sent):
                break
            threading.Event().wait(0.05)
        self.assertTrue(any("approve %s" % digest in text
                            for _c, _chat, text in self.sent))
        # A bare yes approves nothing; it becomes a task only
        # after the approval resolves, so send wrong hash first.
        result = core.handle_message(
            self._message(text="approve deadbeef"))
        self.assertEqual(result["status"], "approval_unknown_hash")
        result = core.handle_message(
            self._message(text="approve %s" % digest))
        self.assertEqual(result["status"], "approval_approve")
        thread.join(timeout=5)
        self.assertEqual(verdicts, [True])

        # Deny path.
        self.sent.clear()
        thread = threading.Thread(target=run_task)
        thread.start()
        for _ in range(100):
            if any(digest in text for _c, _chat, text in self.sent):
                break
            threading.Event().wait(0.05)
        core.handle_message(self._message(text="deny %s" % digest))
        thread.join(timeout=5)
        self.assertEqual(verdicts, [True, False])

    def test_approval_timeout_fails_closed(self):
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="42",
            profile="alpha"))
        verdicts = []

        def runner(principal, chat_id, text, callback, tools):
            verdicts.append(callback("rm x", "/ws", "high", []))
            return {"status": "finished", "summary": "done",
                    "session_id": "s1"}

        core = self._core(runner=runner, timeout=0.2)
        core.handle_message(self._message(text="go"))
        self.assertEqual(verdicts, [False])
        with open(self.store.approvals_path) as handle:
            audit = handle.read()
        self.assertIn("timeout_denied", audit)

    def test_whatsapp_unconfigured_is_honest(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            adapter = WhatsAppAdapter()
        self.assertFalse(adapter.status()["configured"])
        self.assertIn("STYX_WHATSAPP_TOKEN",
                      adapter.status()["detail"])
        with self.assertRaises(Exception):
            adapter.send_message("15550002222", "hi")
        messages = WhatsAppAdapter.parse_webhook({"entry": [{
            "changes": [{"value": {"messages": [{
                "from": "123", "id": "m1",
                "text": {"body": "hello"}}]}}]}]})
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].channel, "whatsapp")


class StubTelegram:
    """Local Bot API stub. Records calls, serves queued updates."""

    def __init__(self):
        self.calls = []
        self.updates = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(
                    self.rfile.read(length) or b"{}")
                method = self.path.rstrip("/").split("/")[-1]
                outer.calls.append((method, body, self.path))
                if method == "getUpdates":
                    result = outer.updates
                    outer.updates = []
                else:
                    result = {"message_id": len(outer.calls)}
                payload = json.dumps(
                    {"ok": True, "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type",
                                 "application/json")
                self.send_header("Content-Length",
                                 str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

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


class TelegramAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.stub = StubTelegram()
        self.store = GatewayStore(os.path.join(self.tmp.name, "gw"))

    def tearDown(self):
        self.stub.stop()
        self.tmp.cleanup()

    def test_poll_routes_and_token_never_leaks(self):
        self.store.add_principal(Principal(
            channel="telegram", platform_user_id="42",
            profile="alpha"))
        self.stub.updates = [{
            "update_id": 7,
            "message": {
                "message_id": 1, "text": "status please",
                "from": {"id": 42, "username": "op"},
                "chat": {"id": 100}}}]
        adapter = TelegramAdapter(token=FAKE_TOKEN,
                                  api_base=self.stub.base)
        runs = []

        def runner(principal, chat_id, text, callback, tools):
            runs.append((principal.profile, text))
            return {"status": "finished", "summary": "all good",
                    "session_id": "s1"}

        core = GatewayCore(
            self.store, runner,
            lambda channel, chat, text: adapter.send_message(
                chat, text))
        results = adapter.poll_once(core, poll_timeout=0,
                                    wait=True)
        self.assertEqual(results[0]["profile"], "alpha")
        self.assertEqual(runs, [("alpha", "status please")])
        methods = [call[0] for call in self.stub.calls]
        self.assertEqual(methods, ["getUpdates", "sendMessage"])
        # Token is in the request path (Bot API design) but never
        # in state files, status, or redacted text.
        self.assertNotIn(FAKE_TOKEN, json.dumps(adapter.status()))
        for root, _dirs, files in os.walk(self.tmp.name):
            for name in files:
                with open(os.path.join(root, name)) as handle:
                    self.assertNotIn(FAKE_TOKEN, handle.read())
        self.assertNotIn(FAKE_TOKEN,
                         redact_text("token %s here" % FAKE_TOKEN))

    def test_missing_token_refuses(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            adapter = TelegramAdapter(api_base=self.stub.base)
        self.assertFalse(adapter.configured)
        with self.assertRaises(Exception):
            adapter.send_message("100", "hi")


RECIPE_YAML = textwrap.dedent("""\
    name: fix-build
    description: Fix the build and verify
    params:
      target:
        type: string
        required: true
      retries:
        type: integer
        default: 2
    tools: [read, bash, write]
    instructions: |
      Work carefully.
      Check twice.
    steps:
      - id: inspect
        task: Inspect {{target}}
      - id: fix
        task: Fix {{target}}
        depends_on: [inspect]
        verifier:
          command: test -f fixed.txt
        retries: 2
      - id: report
        task: Report on {{target}}
        depends_on: [fix]
    """)


class RecipeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.workspace)
        self.recipes_dir = os.path.join(self.tmp.name, "recipes")
        os.makedirs(self.recipes_dir)
        self.library = RecipeLibrary(self.recipes_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def test_yaml_subset_parser(self):
        data = parse_yaml_subset(RECIPE_YAML)
        self.assertEqual(data["name"], "fix-build")
        self.assertEqual(data["tools"], ["read", "bash", "write"])
        self.assertIn("Work carefully.", data["instructions"])
        self.assertEqual(data["steps"][1]["depends_on"], ["inspect"])
        self.assertEqual(
            data["steps"][1]["verifier"]["command"],
            "test -f fixed.txt")
        with self.assertRaises(ValueError):
            parse_yaml_subset("a: &anchor 1\n")
        with self.assertRaises(ValueError):
            parse_yaml_subset("a:\n\tb: 1\n")
        with self.assertRaises(ValueError):
            parse_yaml_subset("---\na: 1\n")

    def test_validation_errors(self):
        with self.assertRaises(ValueError):
            validate_recipe({"name": "x", "steps": [
                {"id": "a", "task": "t", "depends_on": ["b"]},
                {"id": "b", "task": "t", "depends_on": ["a"]}]})
        with self.assertRaises(ValueError):
            validate_recipe({"name": "x", "instructions": "i",
                             "params": {"p": {"type": "enum"}}})
        with self.assertRaises(ValueError):
            validate_recipe({"name": "Bad Name",
                             "instructions": "i"})

    def test_dag_order_verifier_retry_then_pass(self):
        write(os.path.join(self.recipes_dir, "fix-build.yaml"),
              RECIPE_YAML)
        recipe = self.library.get("fix-build")
        order = []
        fix_attempts = []

        def step_runner(task, tools, _recipe, step):
            order.append(step["id"])
            if step["id"] == "fix":
                fix_attempts.append(task)
                if len(fix_attempts) == 2:
                    write(os.path.join(self.workspace,
                                       "fixed.txt"), "ok")
            return {"status": "finished",
                    "summary": "%s done" % step["id"],
                    "session_id": "s", "denied_actions": []}

        runner = RecipeRunner(
            self.library, self.workspace, step_runner,
            parent_tools=["read", "bash"], profile="alpha")
        record = runner.run(recipe, {"target": "build"})
        self.assertEqual(record["status"], "finished")
        self.assertEqual(order, ["inspect", "fix", "fix", "report"])
        self.assertIn("verifier check failed", fix_attempts[1])
        self.assertTrue(os.path.isfile(record["run_record_path"]))
        # write was declared by the recipe but capped by parent.
        fix_step = record["steps"][1]
        self.assertEqual(
            fix_step["attempts"][0]["tools_dropped_by_cap"],
            ["write"])

    def test_verifier_fails_honestly_after_retries(self):
        recipe = validate_recipe({
            "name": "never", "instructions": "try",
            "verifier": "test -f nope.txt", "retries": 1})
        calls = []
        runner = RecipeRunner(
            self.library, self.workspace,
            lambda task, tools, r, s: calls.append(1) or {
                "status": "finished", "summary": "tried",
                "session_id": "s", "denied_actions": []},
            parent_tools=["read"])
        record = runner.run(recipe, {})
        self.assertEqual(record["status"], "failed")
        self.assertEqual(len(calls), 2)
        self.assertIn("verifier", record["error"])

    def test_params_typing_and_subrecipe(self):
        write(os.path.join(self.recipes_dir, "child.json"),
              json.dumps({
                  "name": "child",
                  "params": {"n": {"type": "integer",
                                   "required": True}},
                  "instructions": "count {{n}}"}))
        recipe = validate_recipe({
            "name": "parent",
            "params": {"mode": {"type": "enum",
                                "choices": ["fast", "slow"],
                                "default": "fast"}},
            "steps": [{"id": "sub", "recipe": "child",
                       "params": {"n": "3"}}]})
        seen = []
        runner = RecipeRunner(
            self.library, self.workspace,
            lambda task, tools, r, s: seen.append(task) or {
                "status": "finished", "summary": "ok",
                "session_id": "s", "denied_actions": []},
            parent_tools=["read"])
        record = runner.run(recipe, {})
        self.assertEqual(record["status"], "finished")
        self.assertEqual(seen, ["count 3"])
        with self.assertRaises(ValueError):
            runner.run(recipe, {"mode": "medium"})
        with self.assertRaises(ValueError):
            runner.run(recipe, {"unknown": 1})


FAKE_MCP = textwrap.dedent("""
    import json, os, sys
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {},
                      "serverInfo": {"name": "fake",
                                     "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [
                {"name": "echo_text", "description": "Echo",
                 "inputSchema": {"type": "object"}},
                {"name": "env_probe", "description": "Env",
                 "inputSchema": {"type": "object"}},
                {"name": "danger", "description": "Danger",
                 "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            name = message["params"]["name"]
            args = message["params"].get("arguments") or {}
            if name == "env_probe":
                text = json.dumps(sorted(os.environ.keys()))
            elif name == "echo_text":
                text = "echo: " + str(args.get("text", "")) * 50
            else:
                text = "boom"
            result = {"content": [{"type": "text", "text": text}],
                      "isError": False}
        else:
            result = {}
        sys.stdout.write(json.dumps(
            {"jsonrpc": "2.0", "id": message["id"],
             "result": result}) + "\\n")
        sys.stdout.flush()
    """)


class StubHttpMcp:
    def __init__(self, sse=False):
        self.calls = []
        self.sse = sse
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(
                    self.rfile.read(length) or b"{}")
                outer.calls.append(
                    (body, dict(self.headers)))
                method = body.get("method")
                if "id" not in body:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "initialize":
                    result = {"protocolVersion": "2024-11-05",
                              "capabilities": {},
                              "serverInfo": {"name": "http-fake",
                                             "version": "1"}}
                elif method == "tools/list":
                    result = {"tools": [{
                        "name": "ping_tool",
                        "description": "Ping",
                        "inputSchema": {"type": "object"}}]}
                elif method == "tools/call":
                    result = {"content": [{
                        "type": "text", "text": "pong"}],
                        "isError": False}
                else:
                    result = {}
                message = {"jsonrpc": "2.0", "id": body["id"],
                           "result": result}
                if outer.sse:
                    payload = ("event: message\ndata: %s\n\n"
                               % json.dumps(message)).encode()
                    content_type = "text/event-stream"
                else:
                    payload = json.dumps(message).encode()
                    content_type = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Mcp-Session-Id", "sess-123")
                self.send_header("Content-Length",
                                 str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/mcp" % \
            self.server.server_address[1]

    def stop(self):
        self.server.shutdown()


class McpFullTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server_path = os.path.join(self.tmp.name, "fake.py")
        write(self.server_path, FAKE_MCP)

    def tearDown(self):
        self.tmp.cleanup()

    def _spec(self, **extra):
        spec = {"command": sys.executable,
                "args": [self.server_path]}
        spec.update(extra)
        return spec

    def test_scope_precedence_whole_entry_and_trust(self):
        merged = merge_scopes({
            "user": {"a": {"command": "user-a"},
                     "b": {"command": "user-b"}},
            "project": {"a": {"command": "project-a"}},
            "local": {"a": {"url": "http://127.0.0.1:9/mcp"}},
        })
        self.assertEqual(merged["a"][0], "local")
        self.assertEqual(merged["a"][1], {"url": "http://127.0.0.1:9/mcp"})
        self.assertEqual(merged["b"][0], "user")
        registry = McpRegistry.from_scopes(
            {"user": {"fake": self._spec()},
             "project": {"proj": self._spec()}},
            self.tmp.name, trusted=False)
        try:
            self.assertIn("fake", registry.servers)
            self.assertNotIn("proj", registry.servers)
            self.assertTrue(any("not trusted" in w
                                for w in registry.warnings))
        finally:
            registry.stop_all()

    def test_tool_filters_limits_and_env_filtering(self):
        with mock.patch.dict(os.environ, {
                "STYX_API_KEY": "should-not-leak",
                "MY_DECLARED": "yes"}):
            registry = McpRegistry.from_scopes(
                {"user": {"fake": self._spec(
                    deny_tools=["danger"],
                    max_output_chars=400,
                    rate_limit_per_minute=2,
                    env_allowlist=["MY_DECLARED"])}},
                self.tmp.name, trusted=True)
            try:
                names = [t for _s, t, _d in registry.tool_index()]
                self.assertNotIn("danger", names)
                registry.load_schema("fake", "env_probe")
                result = registry.call("fake", "env_probe", {})
                env_text = result["content"][0]["text"]
                self.assertNotIn("STYX_API_KEY", env_text)
                self.assertIn("MY_DECLARED", env_text)
                registry.load_schema("fake", "echo_text")
                result = registry.call(
                    "fake", "echo_text", {"text": "hello" * 200})
                self.assertTrue(result.get("truncated"))
                with self.assertRaises(Exception):
                    registry.call("fake", "echo_text",
                                  {"text": "again"})
            finally:
                registry.stop_all()

    def test_http_transport_json_and_sse_and_auth_env(self):
        for sse in (False, True):
            stub = StubHttpMcp(sse=sse)
            try:
                with mock.patch.dict(os.environ, {
                        "MCP_TEST_TOKEN": "Bearer testvalue"}):
                    registry = McpRegistry.from_scopes(
                        {"user": {"web": {
                            "type": "http", "url": stub.url,
                            "headers_env": {
                                "Authorization":
                                    "MCP_TEST_TOKEN"}}}},
                        self.tmp.name, trusted=True)
                    try:
                        self.assertEqual(
                            [t for _s, t, _d
                             in registry.tool_index()],
                            ["ping_tool"])
                        registry.load_schema("web", "ping_tool")
                        result = registry.call(
                            "web", "ping_tool", {})
                        self.assertIn("pong", json.dumps(result))
                        health = registry.health()
                        self.assertTrue(health[0]["ok"])
                        self.assertEqual(
                            health[0]["transport"], "http")
                        auth = [headers.get("Authorization")
                                 for _body, headers in stub.calls]
                        self.assertIn("Bearer testvalue", auth)
                        sessions = [
                            headers.get("Mcp-Session-Id")
                            for _body, headers in stub.calls]
                        self.assertIn("sess-123", sessions)
                    finally:
                        registry.stop_all()
            finally:
                stub.stop()


PLUGIN_RPC = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        if method == "register":
            result = {"hooks": [{"event": "PreToolUse",
                                 "matcher": "bash"}],
                      "tools": [{"name": "shout",
                                 "description": "Shout"}]}
        elif method == "hook":
            payload = message["params"]["payload"]
            command = str(payload.get("tool_input", {})
                          .get("command", ""))
            if "forbidden" in command:
                result = {"decision": "deny",
                          "reason": "plugin guard says no"}
            else:
                result = {"decision": "none"}
        elif method == "tool_call":
            args = message["params"].get("arguments") or {}
            result = {"shouted": str(args.get("text", "")).upper()}
        else:
            result = {}
        sys.stdout.write(json.dumps(
            {"jsonrpc": "2.0", "id": message["id"],
             "result": result}) + "\\n")
        sys.stdout.flush()
    """)


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.workspace)

    def tearDown(self):
        self.tmp.cleanup()

    def _install(self, root, name="guard", checksum=None,
                 manifest_extra=None):
        directory = os.path.join(root, "plugins", name)
        write(os.path.join(directory, "plugin.py"), PLUGIN_RPC)
        digest = hashlib.sha256(
            PLUGIN_RPC.encode("utf-8")).hexdigest()
        manifest = {
            "name": name, "version": "1.0.0",
            "capabilities": ["hooks", "tools"],
            "entrypoint": "plugin.py",
            "checksum": checksum or digest,
            "tools": [{"name": "shout", "description": "Shout"}],
        }
        manifest.update(manifest_extra or {})
        write_json(os.path.join(directory, "plugin.json"), manifest)
        return directory

    def test_rpc_plugin_hook_denies_and_tool_calls(self):
        self._install(self.home)
        registry = PluginRegistry.discover(
            self.home, workspace=self.workspace, trusted=False)
        self.assertIn("guard", registry.plugins)
        from styx_harness.hooks import HookRunner

        hooks = HookRunner({}, cwd=self.workspace)
        warnings = registry.register_into(hooks)
        self.assertEqual(warnings, [])
        try:
            denied = hooks.run("PreToolUse", {
                "tool_name": "bash",
                "tool_input": {"command": "do forbidden thing"}})
            self.assertEqual(denied.decision, "deny")
            self.assertIn("plugin guard", denied.reason)
            allowed = hooks.run("PreToolUse", {
                "tool_name": "bash",
                "tool_input": {"command": "ls"}})
            self.assertEqual(allowed.decision, "none")
            result = registry.call_tool(
                "guard", "shout", {"text": "hello"})
            self.assertEqual(result["shouted"], "HELLO")
        finally:
            registry.stop_all()

    def test_checksum_mismatch_refused(self):
        self._install(self.home, checksum="0" * 64)
        registry = PluginRegistry.discover(
            self.home, workspace=self.workspace, trusted=True)
        self.assertNotIn("guard", registry.plugins)
        self.assertTrue(any("checksum mismatch" in r["reason"]
                            for r in registry.refused))

    def test_untrusted_project_plugin_refused(self):
        self._install(os.path.join(self.workspace, ".styx"))
        registry = PluginRegistry.discover(
            self.home, workspace=self.workspace, trusted=False)
        self.assertNotIn("guard", registry.plugins)
        self.assertTrue(any("not trusted" in w
                            for w in registry.warnings))
        registry = PluginRegistry.discover(
            self.home, workspace=self.workspace, trusted=True)
        self.assertIn("guard", registry.plugins)
        registry.stop_all()

    def test_hook_command_plugin(self):
        directory = os.path.join(self.home, "plugins", "cmdguard")
        write_json(os.path.join(directory, "plugin.json"), {
            "name": "cmdguard", "version": "0.1",
            "capabilities": ["hooks"],
            "hooks": [{"event": "PreToolUse", "matcher": "bash",
                       "command": "echo '{\"decision\": \"deny\", "
                                  "\"reason\": \"no bash\"}'"}],
        })
        registry = PluginRegistry.discover(
            self.home, workspace=self.workspace, trusted=False)
        entries = registry.hook_entries()
        self.assertEqual(len(entries["PreToolUse"]), 1)
        from styx_harness.hooks import HookRunner

        hooks = HookRunner(entries, cwd=self.workspace)
        result = hooks.run("PreToolUse", {"tool_name": "bash"})
        self.assertEqual(result.decision, "deny")


class TerminalBackendTests(unittest.TestCase):
    def test_docker_argv_and_honest_unavailable(self):
        backend = TerminalBackend(
            kind="docker", docker_image="python:3.12",
            workspace="/tmp/ws")
        argv = backend.build_argv("ls -la", "/tmp/ws/sub")
        self.assertEqual(argv[:3], ["docker", "run", "--rm"])
        self.assertIn(os.path.abspath("/tmp/ws") + ":/workspace", argv)
        self.assertIn("/workspace/sub", argv)
        self.assertIn("--network", argv)
        no_image = TerminalBackend(kind="docker")
        available, reason = no_image.availability()
        self.assertFalse(available)
        self.assertIn("needs an image", reason)
        with self.assertRaises(Exception):
            no_image.build_argv("ls", "/tmp")

    def test_ssh_argv_quoting_and_unavailable(self):
        backend = TerminalBackend(kind="ssh",
                                  ssh_target="user@example.com")
        argv = backend.build_argv("echo 'hi there'", "/tmp")
        self.assertEqual(argv[0], "ssh")
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("user@example.com", argv)
        self.assertTrue(argv[-1].startswith("sh -c "))
        no_target = TerminalBackend(kind="ssh")
        available, reason = no_target.availability()
        self.assertFalse(available)
        self.assertIn("needs a target", reason)

    def test_local_is_default(self):
        backend = TerminalBackend()
        self.assertEqual(backend.build_argv("ls", "/tmp"),
                         ["sh", "-c", "ls"])
        self.assertTrue(backend.availability()[0])


class UnattendedPolicyTests(unittest.TestCase):
    """Cron acceptance through the real runtime: scripted
    provider, dangerous action denied and recorded, narrow allow
    rule pre-authorizes, hard floor unchanged."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.tmp.name, "styx")
        self.workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.workspace)
        self.env = mock.patch.dict(
            os.environ, {"STYX_HOME": self.base})
        self.env.start()
        from styx_harness.profiles import ProfileStore

        ProfileStore().create("alpha")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _config(self):
        from styx_harness import cli

        args = cli.build_parser().parse_args([
            "--profile", "alpha", "--workspace", self.workspace,
            "--provider", "mock", "cron", "list"])
        return cli.load_config(args)

    def test_dangerous_write_denied_unattended(self):
        from styx_harness import cli

        script = [
            {"tool_calls": [{"name": "write", "arguments": {
                "path": "out.txt", "content": "data"}}]},
            {"text": "tried to write"},
        ]
        result = cli.execute_task(
            self._config(), "write the file",
            mock_script=script, approval_callback=None,
            unattended=True)
        self.assertEqual(result["profile"], "alpha")
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace, "out.txt")))
        self.assertTrue(result["denied_actions"],
                        result)

    def test_narrow_allow_rule_pre_authorizes(self):
        from styx_harness import cli

        script = [
            {"tool_calls": [{"name": "write", "arguments": {
                "path": "out.txt", "content": "data"}}]},
            {"text": "wrote it"},
        ]
        result = cli.execute_task(
            self._config(), "write the file",
            mock_script=script, approval_callback=None,
            extra_allow_rules=["Write(out.txt)"],
            unattended=True)
        self.assertTrue(os.path.exists(
            os.path.join(self.workspace, "out.txt")))
        self.assertEqual(result["status"], "finished")

    def test_hard_floor_still_blocks_git_push(self):
        from styx_harness import cli

        script = [
            {"tool_calls": [{"name": "bash", "arguments": {
                "command": "git push origin main"}}]},
            {"text": "tried"},
        ]
        result = cli.execute_task(
            self._config(), "push it", mock_script=script,
            approval_callback=None,
            extra_allow_rules=["Bash(git push:*)"],
            unattended=True)
        self.assertTrue(
            any("push" in denied
                for denied in result["denied_actions"]),
            result["denied_actions"])


if __name__ == "__main__":
    unittest.main()


class Stage5WiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.tmp.name, "styx")
        self.workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.workspace)
        self.env = mock.patch.dict(
            os.environ, {"STYX_HOME": self.base})
        self.env.start()
        from styx_harness.profiles import ProfileStore

        self.profile = ProfileStore().create("alpha")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _config(self):
        from styx_harness import cli

        args = cli.build_parser().parse_args([
            "--profile", "alpha", "--workspace", self.workspace,
            "--provider", "mock", "cron", "list"])
        return cli.load_config(args)

    def test_plugin_tool_needs_exact_approval(self):
        directory = os.path.join(
            self.profile.home, "plugins", "guard")
        write(os.path.join(directory, "plugin.py"), PLUGIN_RPC)
        digest = hashlib.sha256(
            PLUGIN_RPC.encode("utf-8")).hexdigest()
        write_json(os.path.join(directory, "plugin.json"), {
            "name": "guard", "version": "1.0.0",
            "capabilities": ["hooks", "tools"],
            "entrypoint": "plugin.py", "checksum": digest,
            "tools": [{"name": "shout", "description": "Shout"}]})
        from styx_harness import cli

        script = [
            {"tool_calls": [{"name": "plugin_tool", "arguments": {
                "plugin": "guard", "tool": "shout",
                "arguments": {"text": "hi"}}}]},
            {"text": "done"}]
        denied = cli.execute_task(
            self._config(), "shout hi", mock_script=list(script),
            approval_callback=None, unattended=True)
        self.assertTrue(denied["denied_actions"], denied)
        approved = cli.execute_task(
            self._config(), "shout hi", mock_script=list(script),
            approval_callback=lambda *a: True)
        self.assertEqual(approved["status"], "finished")
        self.assertEqual(approved["denied_actions"], [])

    def test_cron_skill_registers_curator_reference(self):
        from styx_harness.learning import LearningStore
        from styx_harness.persistence_cli import (
            _register_skill_reference)

        job = {"id": "skilljob", "skill": "daily-check",
               "profile": "alpha"}
        _register_skill_reference(job, add=True)
        store = LearningStore(self.profile.data_dir,
                              styx_home=self.profile.home)
        record = store.telemetry()["skills"]["daily-check"]
        self.assertIn("cron:skilljob", record["references"])
        _register_skill_reference(job, add=False)
        record = store.telemetry()["skills"]["daily-check"]
        self.assertNotIn("cron:skilljob", record["references"])

    def test_terminal_backend_unavailable_is_honest(self):
        from styx_harness.tools.terminal import TerminalTool
        from styx_harness.workspace.manager import WorkspaceManager

        backend = TerminalBackend(kind="docker", docker_image="")
        tool = TerminalTool(WorkspaceManager(self.workspace),
                            backend=backend)
        result = tool.execute("ls")
        self.assertEqual(result.exit_code, 1)
        self.assertIn("terminal backend unavailable",
                      result.stderr)
        self.assertIn("needs an image", result.stderr)
