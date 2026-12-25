"""Stage 62 prompt-cache-miss view tests.

Cache-creation tokens are parsed from provider usage, carried
through runtime accumulation (session totals plus a last-turn
snapshot), and surfaced as a hit/write/miss split in the
/context report, the desktop context payload, and the compact
status line. Provider semantics differ: Anthropic input excludes
cache read/write, OpenAI input includes the cached subset; the
helper heuristic for telling them apart is covered directly.
"""
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.agent.state import AgentState
from styx_harness.cli import format_status_line
from styx_harness.context_engine import ContextEngine, prompt_cache_view
from styx_harness.desktop.server import Handler
from styx_harness.models.base import Usage, usage_from_mapping


def fake_runtime(state=None):
    return types.SimpleNamespace(
        state=state if state is not None else AgentState(task="t"),
        config=types.SimpleNamespace(
            input_cost_per_million_usd=0,
            output_cost_per_million_usd=0),
        context_engine=None,
    )


def make_engine(tmp):
    return ContextEngine(
        os.path.join(tmp, "ws"), os.path.join(tmp, "data"),
        trusted=False, enable_skills=False, enable_mcp=False,
        repomap_tokens=0)


class ParsingTests(unittest.TestCase):
    def test_anthropic_shape(self):
        usage = usage_from_mapping({
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 800,
            "cache_creation_input_tokens": 200,
        })
        self.assertEqual(usage.input_tokens, 100)
        self.assertEqual(usage.cached_input_tokens, 800)
        self.assertEqual(usage.cache_creation_input_tokens, 200)
        self.assertEqual(usage.to_dict()["cache_creation_input_tokens"],
                         200)

    def test_anthropic_nested_cache_creation_block(self):
        usage = usage_from_mapping({
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 300,
                "ephemeral_1h_input_tokens": 50,
            },
        })
        self.assertEqual(usage.cache_creation_input_tokens, 350)

    def test_openai_shape_has_no_creation(self):
        usage = usage_from_mapping({
            "prompt_tokens": 1000,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 600},
        })
        self.assertEqual(usage.cached_input_tokens, 600)
        self.assertEqual(usage.cache_creation_input_tokens, 0)

    def test_openai_compatible_creation_in_details(self):
        usage = usage_from_mapping({
            "prompt_tokens": 1000,
            "completion_tokens": 20,
            "prompt_tokens_details": {
                "cached_tokens": 600,
                "cache_creation_tokens": 100,
            },
        })
        self.assertEqual(usage.cache_creation_input_tokens, 100)

    def test_usage_defaults_zero(self):
        self.assertEqual(Usage().cache_creation_input_tokens, 0)
        self.assertEqual(
            usage_from_mapping(None).cache_creation_input_tokens, 0)
        self.assertEqual(
            usage_from_mapping({}).cache_creation_input_tokens, 0)


class PromptCacheViewTests(unittest.TestCase):
    def test_anthropic_semantics(self):
        view = prompt_cache_view({
            "input_tokens": 100,
            "cached_input_tokens": 800,
            "cache_creation_input_tokens": 200,
        })
        self.assertEqual(view["prompt_total_tokens"], 1100)
        self.assertEqual(view["uncached_input_tokens"], 100)
        self.assertEqual(view["cached_input_tokens"], 800)
        self.assertEqual(view["cache_creation_input_tokens"], 200)
        self.assertAlmostEqual(view["hit_rate"], 800 / 1100)

    def test_openai_semantics(self):
        view = prompt_cache_view({
            "input_tokens": 1000,
            "cached_input_tokens": 600,
        })
        self.assertEqual(view["prompt_total_tokens"], 1000)
        self.assertEqual(view["uncached_input_tokens"], 400)
        self.assertAlmostEqual(view["hit_rate"], 0.6)

    def test_cached_above_input_means_anthropic_reading(self):
        # No creation count, but cached > input cannot be an
        # OpenAI subset, so input is the miss on top of the read.
        view = prompt_cache_view({
            "input_tokens": 100,
            "cache_read_input_tokens": 900,
        })
        self.assertEqual(view["prompt_total_tokens"], 1000)
        self.assertEqual(view["uncached_input_tokens"], 100)
        self.assertAlmostEqual(view["hit_rate"], 0.9)

    def test_zero_and_missing(self):
        for usage in (None, {}, {"input_tokens": 0},
                      {"input_tokens": 0, "cached_input_tokens": 0,
                       "cache_creation_input_tokens": 0}):
            view = prompt_cache_view(usage)
            self.assertEqual(view["prompt_total_tokens"], 0)
            self.assertEqual(view["uncached_input_tokens"], 0)
            self.assertIsNone(view["hit_rate"])

    def test_creation_only_first_turn(self):
        view = prompt_cache_view({
            "input_tokens": 50,
            "cache_creation_input_tokens": 950,
        })
        self.assertEqual(view["prompt_total_tokens"], 1000)
        self.assertEqual(view["uncached_input_tokens"], 50)
        self.assertEqual(view["hit_rate"], 0.0)

    def test_negatives_and_garbage_clamp(self):
        view = prompt_cache_view({
            "input_tokens": -5,
            "cached_input_tokens": "lots",
            "cache_creation_input_tokens": -10,
        })
        self.assertEqual(view["prompt_total_tokens"], 0)
        self.assertIsNone(view["hit_rate"])


class RuntimePlumbingTests(unittest.TestCase):
    def test_normalize_carries_creation_and_read_alias(self):
        runtime = fake_runtime()
        normalised = AgentRuntime._normalize_usage(runtime, {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 800,
            "cache_creation_input_tokens": 200,
        })
        self.assertEqual(normalised["cached_input_tokens"], 800)
        self.assertEqual(normalised["cache_creation_input_tokens"], 200)

    def test_normalize_from_usage_object(self):
        runtime = fake_runtime()
        normalised = AgentRuntime._normalize_usage(
            runtime, Usage(input_tokens=10, cached_input_tokens=5,
                           cache_creation_input_tokens=7))
        self.assertEqual(normalised["cache_creation_input_tokens"], 7)

    def test_accumulate_and_last_turn_snapshot(self):
        state = AgentState(task="t")
        self.assertEqual(state.usage["cache_creation_input_tokens"], 0)
        self.assertEqual(state.last_usage, {})
        runtime = fake_runtime(state)
        AgentRuntime._accumulate_usage(runtime, {
            "input_tokens": 100, "output_tokens": 10,
            "cached_input_tokens": 800,
            "cache_creation_input_tokens": 200,
            "reasoning_tokens": 0, "total_tokens": 110,
            "cost_usd": None,
        })
        AgentRuntime._accumulate_usage(runtime, {
            "input_tokens": 50, "output_tokens": 5,
            "cached_input_tokens": 1000,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 55,
            "cost_usd": None,
        })
        self.assertEqual(state.usage["input_tokens"], 150)
        self.assertEqual(state.usage["cached_input_tokens"], 1800)
        self.assertEqual(state.usage["cache_creation_input_tokens"], 200)
        self.assertEqual(state.last_usage["input_tokens"], 50)
        self.assertEqual(state.last_usage["cached_input_tokens"], 1000)

    def test_zero_turn_does_not_wipe_last_snapshot(self):
        state = AgentState(task="t")
        runtime = fake_runtime(state)
        AgentRuntime._accumulate_usage(runtime, {
            "input_tokens": 100, "output_tokens": 10,
            "cached_input_tokens": 800,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 110,
            "cost_usd": None,
        })
        AgentRuntime._accumulate_usage(runtime, {
            "input_tokens": 0, "output_tokens": 0,
            "cached_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 0,
            "cost_usd": None,
        })
        self.assertEqual(state.last_usage["input_tokens"], 100)


class RenderReportTests(unittest.TestCase):
    def test_section_absent_without_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_engine(tmp)
            try:
                text = engine.render_report(
                    [{"role": "user", "content": "hi"}], [])
            finally:
                engine.close()
        self.assertNotIn("Prompt cache", text)

    def test_section_with_session_and_last_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_engine(tmp)
            try:
                text = engine.render_report(
                    [{"role": "user", "content": "hi"}], [],
                    usage={"input_tokens": 150,
                           "cached_input_tokens": 1800,
                           "cache_creation_input_tokens": 200},
                    last_usage={"input_tokens": 50,
                                "cached_input_tokens": 1000,
                                "cache_creation_input_tokens": 0})
            finally:
                engine.close()
        self.assertIn("Prompt cache (provider-reported):", text)
        self.assertIn(
            "session: prompt 2150, hit 1800, write 200, miss 150",
            text)
        self.assertIn(
            "last turn: prompt 1050, hit 1000, write 0, miss 50",
            text)

    def test_section_explicit_when_nothing_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_engine(tmp)
            try:
                text = engine.render_report(
                    [{"role": "user", "content": "hi"}], [],
                    usage={"input_tokens": 0,
                           "cached_input_tokens": 0,
                           "cache_creation_input_tokens": 0})
            finally:
                engine.close()
        self.assertIn("no provider cache usage reported yet", text)


class StatusLineTests(unittest.TestCase):
    def _config(self):
        return types.SimpleNamespace(
            effective_model=lambda: "test-model",
            permission_mode="ask", effort="", profile="default")

    def test_cache_segment_present(self):
        state = AgentState(task="t")
        state.usage.update({
            "input_tokens": 1000, "cached_input_tokens": 600,
            "total_tokens": 1020,
        })
        line = format_status_line(self._config(), fake_runtime(state))
        self.assertIn("cache 60%", line)

    def test_cache_segment_absent_without_cache_numbers(self):
        state = AgentState(task="t")
        state.usage.update({"input_tokens": 1000, "total_tokens": 1020})
        line = format_status_line(self._config(), fake_runtime(state))
        self.assertNotIn("cache", line)

    def test_cache_segment_absent_when_no_usage(self):
        line = format_status_line(
            self._config(), fake_runtime(AgentState(task="t")))
        self.assertNotIn("cache", line)


class DesktopContextTests(unittest.TestCase):
    def test_context_payload_carries_structured_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_engine(tmp)
            state = AgentState(task="t")
            state.usage.update({
                "input_tokens": 100, "cached_input_tokens": 800,
                "cache_creation_input_tokens": 200,
            })
            state.last_usage = {
                "input_tokens": 50, "cached_input_tokens": 1000,
                "cache_creation_input_tokens": 0,
            }
            runtime = types.SimpleNamespace(
                context_engine=engine, state=state,
                _tool_schemas=lambda: [])
            desktop_state = types.SimpleNamespace(
                task_runtime=runtime)
            try:
                report = Handler._context(
                    types.SimpleNamespace(), desktop_state)
            finally:
                engine.close()
        session = report["prompt_cache"]["session"]
        self.assertEqual(session["prompt_total_tokens"], 1100)
        self.assertEqual(session["uncached_input_tokens"], 100)
        last = report["prompt_cache"]["last_turn"]
        self.assertEqual(last["prompt_total_tokens"], 1050)
        self.assertIn("Prompt cache (provider-reported):",
                      report["text"])


if __name__ == "__main__":
    unittest.main()
