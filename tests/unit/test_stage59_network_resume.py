"""Stage 59: network-drop turn resume (retry policy).

Provider failures are classified transient / fatal / unknown
(models/base.py). Transient failures retry the same turn with
exponential backoff plus jitter under a bounded budget; fatal
failures stop at once; unknown failures keep the old
max_consecutive_failures loop. All waits go through an injected
fake sleeper and pinned jitter, so nothing here actually sleeps.
"""
import errno
import io
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.desktop.events import EVENT_TYPES, EventBus
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.anthropic import AnthropicProvider
from styx_harness.models.base import (
    AssistantTurn,
    ProviderError,
    classify_provider_error,
    parse_retry_after,
    provider_body_error,
    provider_http_error,
)
from styx_harness.models.openai_compatible import OpenAICompatibleProvider
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.settings import UNTRUSTED_BLOCKED_KEYS
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


def http_error(code, body="error", headers=None):
    return urllib.error.HTTPError(
        "https://example.invalid", code, "error", headers or {},
        io.BytesIO(body.encode("utf-8")))


class ClassificationTests(unittest.TestCase):
    def test_transient_http_statuses(self):
        for code in (408, 429, 500, 502, 503, 529):
            self.assertEqual(
                classify_provider_error(http_error(code)), "transient", code)
            self.assertEqual(
                classify_provider_error(
                    ProviderError("x", status=code)), "transient", code)
            self.assertEqual(
                classify_provider_error(RuntimeError(
                    "model request failed with HTTP %d: down" % code)),
                "transient", code)

    def test_fatal_http_statuses(self):
        for code in (400, 401, 403, 404, 422):
            self.assertEqual(
                classify_provider_error(http_error(code)), "fatal", code)
            self.assertEqual(
                classify_provider_error(
                    ProviderError("x", status=code)), "fatal", code)

    def test_network_exceptions_are_transient(self):
        cases = [
            urllib.error.URLError("connection refused"),
            TimeoutError("timed out"),
            ConnectionResetError("reset by peer"),
            ConnectionRefusedError("refused"),
            BrokenPipeError("pipe"),
            socket.gaierror(-2, "name resolution failed"),
            OSError(errno.ECONNRESET, "reset"),
            OSError(errno.EHOSTUNREACH, "no route"),
        ]
        for exc in cases:
            self.assertEqual(
                classify_provider_error(exc), "transient", repr(exc))

    def test_unknown_stays_unknown(self):
        self.assertEqual(
            classify_provider_error(RuntimeError("boom")), "unknown")
        self.assertEqual(
            classify_provider_error(ValueError("bad url")), "unknown")
        self.assertEqual(
            classify_provider_error(OSError(errno.EACCES, "denied")),
            "unknown")
        self.assertEqual(
            classify_provider_error(ProviderError("mystery")), "unknown")

    def test_cause_chain_is_walked(self):
        try:
            try:
                raise urllib.error.URLError("dropped")
            except urllib.error.URLError as inner:
                raise RuntimeError("model request failed") from inner
        except RuntimeError as wrapped:
            self.assertEqual(classify_provider_error(wrapped), "transient")

    def test_explicit_flag_wins_over_status(self):
        self.assertEqual(classify_provider_error(
            ProviderError("x", transient=True, status=400)), "transient")
        self.assertEqual(classify_provider_error(
            ProviderError("x", transient=False, status=503)), "fatal")

    def test_body_error_types(self):
        self.assertEqual(classify_provider_error(provider_body_error(
            {"type": "overloaded_error"})), "transient")
        self.assertEqual(classify_provider_error(provider_body_error(
            {"type": "rate_limit_error"})), "transient")
        self.assertEqual(classify_provider_error(provider_body_error(
            {"type": "authentication_error"})), "fatal")
        self.assertEqual(classify_provider_error(provider_body_error(
            {"code": 503})), "transient")
        self.assertEqual(classify_provider_error(provider_body_error(
            {"message": "who knows"})), "unknown")

    def test_http_error_preserves_status_retry_after_and_message(self):
        exc = provider_http_error(
            http_error(429, "slow down", {"Retry-After": "7"}))
        self.assertIsInstance(exc, RuntimeError)
        self.assertEqual(exc.status, 429)
        self.assertTrue(exc.transient)
        self.assertEqual(exc.retry_after, 7.0)
        self.assertIn("HTTP 429", str(exc))
        self.assertIn("slow down", str(exc))

    def test_parse_retry_after(self):
        self.assertEqual(parse_retry_after({"Retry-After": "3"}), 3.0)
        self.assertIsNone(parse_retry_after({"Retry-After": "soon"}))
        self.assertIsNone(parse_retry_after({}))
        self.assertIsNone(parse_retry_after(None))
        # HTTP-date in the past clamps to zero, never negative.
        self.assertEqual(parse_retry_after(
            {"Retry-After": "Wed, 01 Jan 2020 00:00:00 GMT"}), 0.0)


class ProviderClassificationTests(unittest.TestCase):
    def test_openai_provider_preserves_status(self):
        def opener_for(outcome):
            def opener(request, timeout=None):
                raise outcome
            return opener

        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1", "m", stream=False,
            opener=opener_for(http_error(503, "upstream down")))
        with self.assertRaises(ProviderError) as caught:
            provider.complete([], [])
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(
            classify_provider_error(caught.exception), "transient")
        self.assertIn("HTTP 503", str(caught.exception))

        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1", "m", stream=False,
            opener=opener_for(http_error(401, "bad key")))
        with self.assertRaises(ProviderError) as caught:
            provider.complete([], [])
        self.assertEqual(classify_provider_error(caught.exception), "fatal")

        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1", "m", stream=False,
            opener=opener_for(urllib.error.URLError("dropped")))
        with self.assertRaises(ProviderError) as caught:
            provider.complete([], [])
        self.assertEqual(
            classify_provider_error(caught.exception), "transient")
        self.assertIn("model request failed", str(caught.exception))

    def test_anthropic_provider_preserves_status(self):
        def opener(request, timeout=None):
            raise http_error(429, "rate limited", {"Retry-After": "5"})

        provider = AnthropicProvider(
            "m", stream=False, opener=opener)
        with self.assertRaises(ProviderError) as caught:
            provider.complete([], [])
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, 5.0)
        self.assertEqual(
            classify_provider_error(caught.exception), "transient")


class ScriptedProvider:
    """Raises queued exceptions, then returns a final turn."""

    name = "scripted"

    def __init__(self, failures, text="recovered"):
        self.failures = list(failures)
        self.text = text
        self.calls = 0

    def complete(self, messages, tools=None, on_text_delta=None):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return AssistantTurn(text=self.text, finish_reason="stop",
                             model="scripted")


def make_runtime(tmpdir, provider, **config_overrides):
    config = StyxConfig(
        workspace=os.path.join(tmpdir, "ws"),
        data_dir=os.path.join(tmpdir, "data"),
        stream=False,
        **config_overrides)
    workspace = WorkspaceManager(config.workspace)
    terminal = TerminalTool(
        workspace, timeout_seconds=5.0, max_output_chars=20000)
    policy = PolicyEngine(
        workspace.root, ApprovalManager(auto_approve_low=True))
    sessions = SessionManager(config.data_dir)
    session = sessions.new_session("test task")
    memory = JsonMemoryStore(os.path.join(config.data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(config.data_dir, "audit.jsonl"))
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        memory, audit, session)
    delays = []
    runtime.retry_sleeper = delays.append
    runtime.retry_jitter = lambda: 0.5  # multiplier exactly 1.0
    events = []
    runtime.event_callback = events.append
    return runtime, delays, events


def retry_events(events):
    return [e for e in events if e.get("type") == "provider_retry"]


class RuntimeRetryTests(unittest.TestCase):
    def test_transient_failures_then_success_completes_turn(self):
        provider = ScriptedProvider([
            urllib.error.URLError("dropped"),
            ProviderError("model request failed with HTTP 503: down",
                          transient=True, status=503),
            TimeoutError("timed out"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, events = make_runtime(tmp, provider)
            result = runtime.run()
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["summary"], "recovered")
        self.assertEqual(provider.calls, 4)
        self.assertEqual(delays, [1.0, 2.0, 4.0])
        retries = retry_events(events)
        self.assertEqual(len(retries), 3)
        self.assertEqual([e["attempt"] for e in retries], [2, 3, 4])
        self.assertEqual([e["max_attempts"] for e in retries], [6, 6, 6])
        self.assertEqual(
            [e["delay_seconds"] for e in retries], [1.0, 2.0, 4.0])
        self.assertTrue(all(
            e["error_class"] == "transient" for e in retries))
        self.assertEqual(retries[1]["status"], 503)
        # Retries are one turn: no iteration/failure accounting.
        self.assertEqual(result["iterations"], 1)
        self.assertEqual(runtime.state.consecutive_failures, 0)

    def test_retry_event_never_carries_secrets(self):
        provider = ScriptedProvider([ProviderError(
            "model request failed with HTTP 503: "
            "Bearer abcdefghijklmnopqrstuvwxyz",
            transient=True, status=503)])
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, events = make_runtime(tmp, provider)
            runtime.run()
        retries = retry_events(events)
        self.assertEqual(len(retries), 1)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", retries[0]["error"])

    def test_fatal_error_stops_immediately(self):
        provider = ScriptedProvider([
            ProviderError("model request failed with HTTP 401: bad key",
                          transient=False, status=401)] * 5)
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, events = make_runtime(tmp, provider)
            result = runtime.run()
        self.assertEqual(provider.calls, 1)
        self.assertEqual(delays, [])
        self.assertEqual(retry_events(events), [])
        self.assertEqual(result["status"], "stopped")
        self.assertIn("fatal, not retried", result["summary"])
        self.assertIn("401", result["summary"])

    def test_unknown_error_keeps_consecutive_failure_loop(self):
        provider = ScriptedProvider([RuntimeError("boom")] * 10)
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, events = make_runtime(
                tmp, provider, max_consecutive_failures=2)
            result = runtime.run()
        self.assertEqual(provider.calls, 2)
        self.assertEqual(delays, [])
        self.assertIn("max_consecutive_failures", result["summary"])

    def test_budget_exhaustion_surfaces_error_once(self):
        provider = ScriptedProvider([
            ProviderError("model request failed with HTTP 503: down",
                          transient=True, status=503)] * 20)
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, events = make_runtime(tmp, provider)
            result = runtime.run()
        # 6 attempts total, then stop: no second budget from the
        # outer failure loop.
        self.assertEqual(provider.calls, 6)
        self.assertEqual(delays, [1.0, 2.0, 4.0, 8.0, 16.0])
        self.assertEqual(len(retry_events(events)), 5)
        self.assertEqual(result["status"], "stopped")
        self.assertIn("unreachable after 6 attempts", result["summary"])
        self.assertIn("503", result["summary"])

    def test_backoff_is_capped_and_total_bounded(self):
        provider = ScriptedProvider([
            ProviderError("down", transient=True, status=503)] * 20)
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, events = make_runtime(
                tmp, provider,
                provider_retry_base_delay_seconds=10.0,
                provider_retry_max_delay_seconds=15.0,
                provider_retry_max_total_seconds=25.0)
            result = runtime.run()
        self.assertEqual(delays, [10.0, 15.0])
        self.assertEqual(delays, sorted(delays))  # monotonic
        self.assertLessEqual(max(delays), 15.0)
        self.assertLessEqual(sum(delays), 25.0)
        self.assertEqual(provider.calls, 3)
        self.assertIn("unreachable after 3 attempts", result["summary"])

    def test_retry_after_honoured_but_capped(self):
        provider = ScriptedProvider([ProviderError(
            "slow down", transient=True, status=429, retry_after=7.0)])
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, _events = make_runtime(tmp, provider)
            runtime.run()
        self.assertEqual(delays, [7.0])

        provider = ScriptedProvider([ProviderError(
            "slow down", transient=True, status=429, retry_after=999.0)])
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, _events = make_runtime(tmp, provider)
            runtime.run()
        self.assertEqual(delays, [30.0])  # max_delay cap wins

    def test_jitter_scales_delay_within_bounds(self):
        for jitter, expected in ((0.0, 0.5), (0.999, 1.499)):
            provider = ScriptedProvider([
                ProviderError("down", transient=True, status=503)])
            with tempfile.TemporaryDirectory() as tmp:
                runtime, delays, _events = make_runtime(tmp, provider)
                runtime.retry_jitter = lambda j=jitter: j
                runtime.run()
            self.assertAlmostEqual(delays[0], expected, places=3)

    def test_cancel_during_backoff_aborts_promptly(self):
        provider = ScriptedProvider([
            ProviderError("down", transient=True, status=503)])
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, _events = make_runtime(tmp, provider)

            def cancelling_sleeper(delay):
                delays.append(delay)
                runtime.cancel()

            runtime.retry_sleeper = cancelling_sleeper
            result = runtime.run()
        self.assertEqual(provider.calls, 1)
        self.assertEqual(result["summary"], "cancelled by user")
        self.assertEqual(runtime.state.consecutive_failures, 0)

    def test_single_attempt_config_disables_retry(self):
        provider = ScriptedProvider([
            ProviderError("down", transient=True, status=503)] * 5)
        with tempfile.TemporaryDirectory() as tmp:
            runtime, delays, _events = make_runtime(
                tmp, provider, provider_retry_attempts=1)
            result = runtime.run()
        self.assertEqual(provider.calls, 1)
        self.assertEqual(delays, [])
        self.assertIn("unreachable after 1 attempts", result["summary"])


class ConfigAndEventTests(unittest.TestCase):
    def test_env_knobs(self):
        env = {
            "STYX_PROVIDER_RETRY_ATTEMPTS": "4",
            "STYX_PROVIDER_RETRY_BASE_DELAY_SECONDS": "0.5",
            "STYX_PROVIDER_RETRY_MAX_DELAY_SECONDS": "9",
            "STYX_PROVIDER_RETRY_MAX_TOTAL_SECONDS": "60",
        }
        with mock.patch.dict(os.environ, env):
            config = StyxConfig.from_env()
        self.assertEqual(config.provider_retry_attempts, 4)
        self.assertEqual(config.provider_retry_base_delay_seconds, 0.5)
        self.assertEqual(config.provider_retry_max_delay_seconds, 9.0)
        self.assertEqual(config.provider_retry_max_total_seconds, 60.0)

    def test_policy_clamps_absurd_values(self):
        provider = ScriptedProvider([])
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _delays, _events = make_runtime(
                tmp, provider,
                provider_retry_attempts=999,
                provider_retry_base_delay_seconds=-5.0,
                provider_retry_max_delay_seconds=float("nan"),
                provider_retry_max_total_seconds=100000.0)
            policy = runtime._retry_policy()
        self.assertEqual(policy["attempts"], 12)
        self.assertEqual(policy["base_delay"], 0.0)
        self.assertEqual(policy["max_delay"], 30.0)
        self.assertEqual(policy["max_total"], 600.0)

    def test_untrusted_workspace_cannot_retune_retry(self):
        for key in ("provider_retry_attempts",
                    "provider_retry_base_delay_seconds",
                    "provider_retry_max_delay_seconds",
                    "provider_retry_max_total_seconds"):
            self.assertIn(key, UNTRUSTED_BLOCKED_KEYS)

    def test_desktop_bus_type_is_registered(self):
        # Stage 54 lesson: an unregistered type raises in emit().
        self.assertIn("provider.retry", EVENT_TYPES)
        bus = EventBus()
        event = bus.emit("provider.retry", session_id="s", payload={
            "attempt": 2, "max_attempts": 6, "delay_seconds": 1.0,
            "error_class": "transient"})
        self.assertEqual(event["type"], "provider.retry")


if __name__ == "__main__":
    unittest.main()
