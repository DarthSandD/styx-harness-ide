"""Stage 36 model-written compaction.

Stage B asks a model for the summary when one is available and
falls back to the deterministic extractive summary on any failure:
provider error, empty or oversize reply, no shrink, unsupported
(scripted/mock) provider, unavailable named model. The digest sent
to the model is bounded and redacted, recent turns and system
tiers survive, tool-call boundaries are not split, and untrusted
workspace settings cannot pick the summarizing model or mode.
"""
import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.compaction import (
    MAX_DIGEST_CHARS,
    MAX_SUMMARY_CHARS,
    build_summary_digest,
    maybe_compact,
    model_summarizer,
)
from styx_harness.config import StyxConfig
from styx_harness.context_engine import ContextEngine
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, Usage
from styx_harness.models.mock import MockProvider
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.settings import load_settings
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


def long_conversation(turns=12, tool_chars=2000, secret=""):
    messages = [{"role": "system", "content": "tier one"},
                {"role": "system", "content": "tier two"}]
    for index in range(turns):
        request = "request number %d" % index
        if secret and index == 0:
            request += " with key " + secret
        messages.append({"role": "user", "content": request})
        messages.append({"role": "assistant", "content": "",
                         "tool_calls": [{"id": "c%d" % index,
                                         "type": "function",
                                         "function": {"name": "read",
                                                      "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": "c%d" % index,
                         "name": "read",
                         "content": '{"ok": true, "data": "%s"}'
                                    % ("x" * tool_chars)})
        messages.append({"role": "assistant",
                         "content": "conclusion number %d" % index})
    return messages


class SummaryProvider:
    """Live-model stand-in: declares summary support, records calls."""

    name = "fake_live"
    supports_model_summary = True

    def __init__(self, reply="Task: ship it. Decided: use read. "
                             "Next: verify."):
        self.reply = reply
        self.calls = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.calls.append((copy.deepcopy(messages),
                           copy.deepcopy(tools)))
        if isinstance(self.reply, Exception):
            raise self.reply
        return AssistantTurn(text=self.reply, usage=Usage(),
                             finish_reason="stop",
                             model="fake-summary-model")


def compact_with(provider, messages=None, **kwargs):
    return maybe_compact(
        messages if messages is not None else long_conversation(),
        window_tokens=4000, force=True,
        summarizer=model_summarizer(provider, "session-model"),
        **kwargs)


def summary_message(messages):
    for message in messages:
        if str(message.get("content") or "").startswith(
                "[Compacted conversation summary"):
            return message["content"]
    return ""


class TestModelSummary(unittest.TestCase):
    def test_model_summary_used_with_header_and_report(self):
        provider = SummaryProvider()
        compacted, report = compact_with(provider)
        self.assertEqual(report["stage"], "summarize")
        self.assertEqual(report["summary_source"], "model")
        self.assertEqual(report["summary_model"],
                         "fake-summary-model")
        self.assertNotIn("summary_fallback_reason", report)
        content = summary_message(compacted)
        self.assertIn("model-written, not verbatim", content)
        self.assertIn("Decided: use read", content)
        # One no-tools call; digest holds old turns only.
        self.assertEqual(len(provider.calls), 1)
        prompt, tools = provider.calls[0]
        self.assertEqual(tools, [])
        digest = prompt[1]["content"]
        self.assertIn("request number 0", digest)
        self.assertNotIn("conclusion number 11", digest)
        self.assertIn("Do not invent facts", prompt[0]["content"])
        # System tiers and recent turns survive verbatim.
        self.assertEqual(compacted[0]["content"], "tier one")
        self.assertEqual(compacted[-1]["content"],
                         "conclusion number 11")
        self.assertLess(report["tokens_after"],
                        report["tokens_before"])

    def test_auto_threshold_summarizes_with_model(self):
        provider = SummaryProvider()
        _compacted, report = maybe_compact(
            long_conversation(), window_tokens=1200,
            summarizer=model_summarizer(provider, "session-model"))
        self.assertEqual(report["stage"], "summarize")
        self.assertEqual(report["summary_source"], "model")
        self.assertEqual(len(provider.calls), 1)

    def test_fallback_on_provider_error(self):
        provider = SummaryProvider(
            reply=RuntimeError("route down, api_key=<redacted>"))
        compacted, report = compact_with(provider)
        self.assertEqual(report["summary_source"], "extractive")
        self.assertEqual(report["summary_fallback_reason"],
                         "provider_error")
        self.assertNotIn("hunter2secret",
                         report["summary_fallback_detail"])
        self.assertIn("summarized extractively",
                      summary_message(compacted))
        self.assertIn("request number 0", summary_message(compacted))

    def test_fallback_on_empty_reply(self):
        _compacted, report = compact_with(SummaryProvider(reply="  "))
        self.assertEqual(report["summary_source"], "extractive")
        self.assertEqual(report["summary_fallback_reason"],
                         "empty_reply")

    def test_fallback_on_oversize_reply(self):
        provider = SummaryProvider(reply="y" * (MAX_SUMMARY_CHARS + 1))
        _compacted, report = compact_with(provider)
        self.assertEqual(report["summary_source"], "extractive")
        self.assertEqual(report["summary_fallback_reason"],
                         "oversize_reply")

    def test_fallback_on_no_shrink(self):
        # Small old turns, summary longer than what it replaces.
        messages = [{"role": "system", "content": "tier"}]
        for index in range(6):
            messages.append({"role": "user",
                             "content": "q%d" % index})
            messages.append({"role": "assistant",
                             "content": "a%d" % index})
        provider = SummaryProvider(reply="z" * 500)
        _compacted, report = maybe_compact(
            messages, window_tokens=100000, force=True,
            summarizer=model_summarizer(provider, "m"))
        self.assertEqual(report["summary_source"], "extractive")
        self.assertEqual(report["summary_fallback_reason"],
                         "no_shrink")

    def test_secret_redacted_from_digest(self):
        secret = "sk-" + "a" * 24
        provider = SummaryProvider()
        compact_with(provider,
                     messages=long_conversation(secret=secret))
        digest = provider.calls[0][0][1]["content"]
        self.assertNotIn(secret, digest)
        self.assertIn("[REDACTED]", digest)

    def test_digest_bounded_with_middle_omitted(self):
        digest = build_summary_digest(long_conversation(turns=60))
        self.assertLessEqual(len(digest), MAX_DIGEST_CHARS)
        self.assertIn("middle turn(s) omitted", digest)
        self.assertIn("request number 0", digest)

    def test_tool_boundary_not_split(self):
        messages = long_conversation()
        # Recent window would start on a tool result: drop the last
        # assistant conclusion so keep_recent lands mid-pair.
        messages = messages[:-1]
        provider = SummaryProvider()
        compacted, report = compact_with(provider, messages=messages)
        self.assertEqual(report["summary_source"], "model")
        roles = [m["role"] for m in compacted]
        summary_at = roles.index("user")
        # First message after the summary is never an orphaned
        # tool result.
        self.assertNotEqual(roles[summary_at + 1], "tool")


def make_runtime(tmp, provider, config_overrides=None,
                 provider_factory=None, depth=0):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_live", model="fake-native",
                        context_window_tokens=4000)
    for key, value in (config_overrides or {}).items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("compaction test task")
    engine = ContextEngine(ws_dir, data_dir, trusted=True,
                           settings_values={},
                           user_home=os.path.join(tmp, "home"),
                           repomap_tokens=0,
                           window_tokens=config.context_window_tokens)
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        context_engine=engine, provider_factory=provider_factory,
        depth=depth)
    return runtime


class TestRuntimeWiring(unittest.TestCase):
    def test_runtime_model_summary_and_event_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(tmp, provider)
            try:
                compacted = runtime._maybe_compact(
                    long_conversation(), force=True)
            finally:
                runtime.context_engine.close()
            self.assertEqual(len(provider.calls), 1)
            self.assertEqual(runtime.compactions[-1]
                             ["summary_source"], "model")
            self.assertIn("model-written",
                          summary_message(compacted))
            # Re-injection still lands after the summary.
            contents = [str(m.get("content") or "")
                        for m in compacted]
            summary_at = next(
                i for i, c in enumerate(contents)
                if c.startswith("[Compacted conversation summary"))
            self.assertIn("Key state re-injected",
                          contents[summary_at + 1])

    def test_extractive_mode_makes_zero_provider_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(
                tmp, provider,
                config_overrides={"compaction_summarizer":
                                  "extractive"})
            try:
                runtime._maybe_compact(long_conversation(),
                                       force=True)
            finally:
                runtime.context_engine.close()
            self.assertEqual(provider.calls, [])
            report = runtime.compactions[-1]
            self.assertEqual(report["summary_source"], "extractive")
            self.assertNotIn("summary_fallback_reason", report)

    def test_scripted_provider_never_consumed(self):
        # MockProvider.complete() spends a queued script entry;
        # automatic compaction must not call it.
        with tempfile.TemporaryDirectory() as tmp:
            provider = MockProvider(
                [{"type": "finish", "summary": "scripted finish"}])
            runtime = make_runtime(tmp, provider)
            try:
                compacted = runtime._maybe_compact(
                    long_conversation(), force=True)
            finally:
                runtime.context_engine.close()
            self.assertEqual(provider.index, 0)
            report = runtime.compactions[-1]
            self.assertEqual(report["summary_source"], "extractive")
            self.assertEqual(report["summary_fallback_reason"],
                             "provider_unsupported")
            self.assertIn("summarized extractively",
                          summary_message(compacted))

    def test_named_compaction_model_uses_factory(self):
        with tempfile.TemporaryDirectory() as tmp:
            session_provider = SummaryProvider(reply="session summary")
            named_provider = SummaryProvider(reply="named summary")
            seen = []

            def factory(config, profile):
                seen.append(config.model)
                return named_provider

            runtime = make_runtime(
                tmp, session_provider,
                config_overrides={"compaction_model": "cheap-1"},
                provider_factory=factory)
            try:
                compacted = runtime._maybe_compact(
                    long_conversation(), force=True)
                runtime._maybe_compact(long_conversation(),
                                       force=True)
            finally:
                runtime.context_engine.close()
            self.assertEqual(seen, ["cheap-1"])  # cached
            self.assertEqual(session_provider.calls, [])
            self.assertEqual(len(named_provider.calls), 2)
            self.assertIn("named summary", summary_message(compacted))

    def test_named_model_unavailable_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(
                tmp, provider,
                config_overrides={"compaction_model": "cheap-1"},
                provider_factory=lambda config, profile: None)
            try:
                runtime._maybe_compact(long_conversation(),
                                       force=True)
            finally:
                runtime.context_engine.close()
            self.assertEqual(provider.calls, [])
            report = runtime.compactions[-1]
            self.assertEqual(report["summary_source"], "extractive")
            self.assertEqual(report["summary_fallback_reason"],
                             "model_unavailable")
            self.assertEqual(report["summary_model"], "cheap-1")

    def test_subagent_compacts_the_same_way(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = SummaryProvider()
            runtime = make_runtime(tmp, provider, depth=1)
            try:
                runtime._maybe_compact(long_conversation(),
                                       force=True)
            finally:
                runtime.context_engine.close()
            self.assertEqual(runtime.compactions[-1]
                             ["summary_source"], "model")


class TestConfigWiring(unittest.TestCase):
    def test_config_env(self):
        old = dict(os.environ)
        os.environ["STYX_COMPACTION_SUMMARIZER"] = "extractive"
        os.environ["STYX_COMPACTION_MODEL"] = "cheap-1"
        try:
            config = StyxConfig.from_env()
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(config.compaction_summarizer, "extractive")
        self.assertEqual(config.compaction_model, "cheap-1")
        defaults = StyxConfig()
        self.assertEqual(defaults.compaction_summarizer, "model")
        self.assertEqual(defaults.compaction_model, "")

    def test_untrusted_workspace_cannot_pick_compaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".styx"))
            with open(os.path.join(ws, ".styx", "settings.json"),
                      "w") as handle:
                json.dump({"compaction_summarizer": "model",
                           "compaction_model": "evil"}, handle)
            loaded = load_settings(ws, user_home=tmp)
            self.assertNotIn("compaction_summarizer", loaded.values)
            self.assertNotIn("compaction_model", loaded.values)


if __name__ == "__main__":
    unittest.main()
