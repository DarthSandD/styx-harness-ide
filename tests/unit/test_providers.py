"""Provider contract tests. All HTTP is faked through injected openers."""
from __future__ import annotations

import io
import json
import unittest
import urllib.error

from styx_harness.models.anthropic import AnthropicProvider
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.models.mock import DEMO_SCRIPT, MockProvider
from styx_harness.models.openai_compatible import OpenAICompatibleProvider

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search files",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    },
]

MESSAGES = [
    {"role": "system", "content": "Be careful."},
    {"role": "user", "content": "Inspect the repo."},
]


class FakeResponse:
    def __init__(self, body):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        self._bytes = body.encode("utf-8") if isinstance(body, str) else body

    def read(self):
        return self._bytes

    def __iter__(self):
        return iter(self._bytes.splitlines(keepends=True))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        pass


class FakeOpener:
    """Records requests and replays queued responses or exceptions."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def payload(self, index=0):
        return json.loads(self.requests[index].data.decode("utf-8"))

    def headers(self, index=0):
        return {k.lower(): v for k, v in self.requests[index].headers.items()}


def http_error(code, body):
    return urllib.error.HTTPError(
        "https://example.invalid", code, "error", {}, io.BytesIO(body.encode("utf-8"))
    )


class OpenAIProviderTests(unittest.TestCase):
    def test_non_stream_parallel_calls_usage_and_calculated_cost(self):
        opener = FakeOpener(
            FakeResponse(
                {
                    "model": "test-model",
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_a",
                                        "type": "function",
                                        "function": {
                                            "name": "read",
                                            "arguments": '{"path": "a.py"}',
                                        },
                                    },
                                    {
                                        "id": "call_b",
                                        "type": "function",
                                        "function": {
                                            "name": "grep",
                                            "arguments": '{"pattern": "TODO"}',
                                        },
                                    },
                                ],
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 500,
                        "total_tokens": 1500,
                        "prompt_tokens_details": {"cached_tokens": 200},
                        "completion_tokens_details": {"reasoning_tokens": 50},
                    },
                }
            )
        )
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1",
            "test-model",
            api_key="secret-key",
            stream=False,
            opener=opener,
            input_cost_per_million=2.0,
            output_cost_per_million=4.0,
        )
        turn = provider.complete(MESSAGES, TOOLS)
        payload = opener.payload()
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertTrue(payload["parallel_tool_calls"])
        self.assertEqual(payload["tools"], TOOLS)
        self.assertFalse(payload["stream"])
        self.assertEqual(opener.headers()["authorization"], "Bearer secret-key")
        self.assertEqual([call.id for call in turn.tool_calls], ["call_a", "call_b"])
        self.assertEqual(turn.tool_calls[0].arguments, {"path": "a.py"})
        self.assertEqual(turn.tool_calls[1].name, "grep")
        self.assertEqual(turn.finish_reason, "tool_calls")
        self.assertEqual(turn.usage.input_tokens, 1000)
        self.assertEqual(turn.usage.output_tokens, 500)
        self.assertEqual(turn.usage.cached_input_tokens, 200)
        self.assertEqual(turn.usage.reasoning_tokens, 50)
        self.assertAlmostEqual(turn.usage.cost_usd, 0.004)

    def test_provider_cost_wins_and_no_rates_means_no_cost(self):
        body = {
            "choices": [{"finish_reason": "stop", "message": {"content": "done"}}],
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_cost": 0.25},
        }
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1",
            "m",
            stream=False,
            opener=FakeOpener(FakeResponse(body)),
            input_cost_per_million=100.0,
        )
        self.assertEqual(provider.complete(MESSAGES, []).usage.cost_usd, 0.25)

        body["usage"] = {"input_tokens": 10, "output_tokens": 5}
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1",
            "m",
            stream=False,
            opener=FakeOpener(FakeResponse(body)),
        )
        self.assertIsNone(provider.complete(MESSAGES, []).usage.cost_usd)

    def test_streaming_fragmented_tool_arguments_and_text_callback(self):
        lines = [
            'data: {"model":"m","choices":[{"delta":{"content":"Look"},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{"content":"ing"},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_9","function":{"name":"read","arguments":"{\\"pa"}}]},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"th\\": \\"b.py\\"}"}}]},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}',
            "data: [DONE]",
        ]
        opener = FakeOpener(FakeResponse("\n".join(lines) + "\n"))
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1", "m", stream=True, opener=opener
        )
        fragments = []
        turn = provider.complete(MESSAGES, TOOLS, on_text_delta=fragments.append)
        self.assertEqual(fragments, ["Look", "ing"])
        self.assertEqual(turn.text, "Looking")
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.tool_calls[0].id, "call_9")
        self.assertEqual(turn.tool_calls[0].arguments, {"path": "b.py"})
        self.assertEqual(turn.usage.total_tokens, 10)
        payload = opener.payload()
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_streaming_rejection_falls_back_once(self):
        opener = FakeOpener(
            http_error(400, "stream_options unsupported"),
            FakeResponse(
                {
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": "fallback"}}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
            ),
        )
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1", "m", stream=True, opener=opener
        )
        turn = provider.complete(MESSAGES, TOOLS)
        self.assertEqual(turn.text, "fallback")
        self.assertTrue(turn.raw["stream_fallback"])
        self.assertIn("stream_options", turn.raw["stream_fallback_reason"])
        self.assertEqual(len(opener.requests), 2)
        self.assertFalse(opener.payload(1)["stream"])
        self.assertNotIn("stream_options", opener.payload(1))

    def test_malformed_arguments_and_http_error_redaction(self):
        opener = FakeOpener(
            FakeResponse(
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_x",
                                        "function": {
                                            "name": "read",
                                            "arguments": "{not json",
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                }
            )
        )
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1", "m", stream=False, opener=opener
        )
        call = provider.complete(MESSAGES, TOOLS).tool_calls[0]
        self.assertEqual(call.arguments, {})
        self.assertEqual(call.raw_arguments, "{not json")

        opener = FakeOpener(http_error(401, "bad key secret-key Bearer secret-key"))
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1",
            "m",
            api_key="secret-key",
            stream=False,
            opener=opener,
        )
        with self.assertRaises(RuntimeError) as caught:
            provider.complete(MESSAGES, TOOLS)
        self.assertIn("401", str(caught.exception))
        self.assertNotIn("secret-key", str(caught.exception))

    def test_next_action_legacy_delegation(self):
        opener = FakeOpener(
            FakeResponse(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": '{"type": "finish", "summary": "ok"}'},
                        }
                    ]
                }
            )
        )
        provider = OpenAICompatibleProvider(
            "https://example.invalid/v1", "m", stream=False, opener=opener
        )
        self.assertEqual(
            provider.next_action({"task": "t", "history": []}),
            {"type": "finish", "summary": "ok"},
        )


class AnthropicProviderTests(unittest.TestCase):
    def test_conversion_and_tool_use_parse(self):
        opener = FakeOpener(
            FakeResponse(
                {
                    "model": "claude-test",
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "text", "text": "Reading both."},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "read",
                            "input": {"path": "a.py"},
                        },
                    ],
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 40,
                    },
                }
            )
        )
        provider = AnthropicProvider(
            "claude-test",
            api_key="anthropic-secret",
            stream=False,
            opener=opener,
            input_cost_per_million=3.0,
            output_cost_per_million=15.0,
        )
        messages = [
            {"role": "system", "content": "Be careful."},
            {"role": "user", "content": "Inspect."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "toolu_0",
                        "type": "function",
                        "function": {"name": "grep", "arguments": '{"pattern": "x"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "toolu_0", "name": "grep", "content": "hit"},
            {"role": "tool", "tool_call_id": "toolu_0b", "name": "grep", "content": "hit2"},
        ]
        turn = provider.complete(messages, TOOLS)
        payload = opener.payload()
        self.assertEqual(payload["system"], "Be careful.")
        self.assertEqual(payload["max_tokens"], 8192)
        self.assertEqual(payload["tools"][0]["name"], "read")
        self.assertEqual(
            payload["tools"][0]["input_schema"]["properties"]["path"]["type"],
            "string",
        )
        self.assertEqual(
            payload["messages"][1]["content"][0],
            {
                "type": "tool_use",
                "id": "toolu_0",
                "name": "grep",
                "input": {"pattern": "x"},
            },
        )
        # Both tool results merge into a single user turn.
        results = payload["messages"][2]
        self.assertEqual(results["role"], "user")
        self.assertEqual(len(results["content"]), 2)
        self.assertEqual(results["content"][0]["type"], "tool_result")
        self.assertEqual(opener.headers()["x-api-key"], "anthropic-secret")
        self.assertEqual(opener.headers()["anthropic-version"], "2023-06-01")
        self.assertTrue(opener.requests[0].full_url.endswith("/v1/messages"))
        self.assertEqual(turn.text, "Reading both.")
        self.assertEqual(turn.tool_calls[0].id, "toolu_1")
        self.assertEqual(turn.tool_calls[0].arguments, {"path": "a.py"})
        self.assertEqual(turn.finish_reason, "tool_use")
        self.assertEqual(turn.usage.cached_input_tokens, 40)
        self.assertEqual(turn.usage.total_tokens, 120)
        self.assertAlmostEqual(turn.usage.cost_usd, 0.0006)

    def test_streaming_input_json_and_usage(self):
        events = [
            {"type": "message_start", "message": {"model": "claude-test", "usage": {"input_tokens": 50, "cache_read_input_tokens": 10}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Checking"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_2", "name": "read", "input": {}}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"pa'}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": 'th": "c.py"}'}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 12}},
            {"type": "message_stop"},
        ]
        body = "".join(
            "event: %s\ndata: %s\n\n" % (event["type"], json.dumps(event))
            for event in events
        )
        opener = FakeOpener(FakeResponse(body))
        provider = AnthropicProvider("claude-test", stream=True, opener=opener)
        fragments = []
        turn = provider.complete(MESSAGES, TOOLS, on_text_delta=fragments.append)
        self.assertEqual(fragments, ["Checking"])
        self.assertEqual(turn.tool_calls[0].id, "toolu_2")
        self.assertEqual(turn.tool_calls[0].arguments, {"path": "c.py"})
        self.assertEqual(turn.finish_reason, "tool_use")
        self.assertEqual(turn.usage.input_tokens, 50)
        self.assertEqual(turn.usage.output_tokens, 12)
        self.assertEqual(turn.usage.cached_input_tokens, 10)
        self.assertTrue(opener.payload()["stream"])


class MockProviderTests(unittest.TestCase):
    def test_legacy_conversion(self):
        provider = MockProvider(
            [
                {"type": "terminal", "command": "ls"},
                {"type": "read_file", "path": "a.py"},
                {"type": "write_file", "path": "b.py", "content": "x"},
                {"type": "list_files", "subdir": "src"},
                {"type": "list_files"},
                {"type": "search_files", "query": "TODO"},
                {"type": "ask_user", "question": "Which?"},
                {"type": "remember", "kind": "fact", "text": "note"},
                {"type": "mystery", "value": 3},
                {"type": "finish", "summary": "All done."},
            ]
        )
        turns = [provider.complete([], []) for _ in range(10)]
        self.assertEqual(
            [(t.tool_calls[0].name, t.tool_calls[0].arguments) for t in turns[:9]],
            [
                ("bash", {"command": "ls"}),
                ("read", {"path": "a.py"}),
                ("write", {"path": "b.py", "content": "x"}),
                ("glob", {"pattern": "**/*", "path": "src"}),
                ("glob", {"pattern": "**/*", "path": "."}),
                ("grep", {"pattern": "TODO"}),
                ("ask_user", {"question": "Which?"}),
                ("remember", {"kind": "fact", "text": "note"}),
                ("mystery", {"value": 3}),
            ],
        )
        self.assertEqual(
            [t.tool_calls[0].id for t in turns[:3]], ["call_1", "call_2", "call_3"]
        )
        self.assertEqual(turns[9].text, "All done.")
        self.assertEqual(turns[9].tool_calls, [])
        exhausted = provider.complete([], [])
        self.assertEqual(exhausted.text, "Mock script complete.")

    def test_native_script_and_turn_objects(self):
        provider = MockProvider(
            [
                {
                    "text": "Two calls",
                    "tool_calls": [
                        {"name": "read", "arguments": {"path": "a.py"}},
                        {"id": "given", "name": "grep", "arguments": {"pattern": "x"}},
                    ],
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
                AssistantTurn(
                    text="",
                    tool_calls=[ToolCall(id="", name="bash", arguments={"command": "ls"})],
                    usage=Usage(input_tokens=1),
                ),
            ]
        )
        first = provider.complete([], [])
        self.assertEqual(first.text, "Two calls")
        self.assertEqual([call.id for call in first.tool_calls], ["call_1", "given"])
        self.assertEqual(first.usage.total_tokens, 7)
        second = provider.complete([], [])
        self.assertEqual(second.tool_calls[0].id, "call_2")
        self.assertEqual(second.finish_reason, "tool_calls")

    def test_next_action_and_demo_script_preserved(self):
        provider = MockProvider()
        self.assertEqual(provider.actions, DEMO_SCRIPT)
        self.assertEqual(provider.next_action({}), DEMO_SCRIPT[0])
        provider = MockProvider([{"type": "finish", "summary": "done"}])
        self.assertEqual(
            provider.next_action({}), {"type": "finish", "summary": "done"}
        )
        self.assertEqual(
            provider.next_action({}),
            {"type": "finish", "summary": "Mock script complete."},
        )



class EffortPayloadTests(unittest.TestCase):
    """Stage 54: effort in provider payloads, auto omits it."""

    def test_anthropic_output_config_effort(self):
        provider = AnthropicProvider(
            model="m", api_key="k", effort="max")
        payload = provider._payload(MESSAGES, TOOLS, streaming=False)
        self.assertEqual(payload["output_config"], {"effort": "max"})
        provider.effort = ""  # /effort auto retunes in place
        payload = provider._payload(MESSAGES, TOOLS, streaming=False)
        self.assertNotIn("output_config", payload)

    def test_openai_reasoning_effort_and_max_clamp(self):
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:9/v1", model="m", api_key="",
            effort="max")
        payload = provider._payload(MESSAGES, TOOLS, streaming=True)
        self.assertEqual(payload["reasoning_effort"], "xhigh")
        provider.effort = "low"
        payload = provider._payload(MESSAGES, TOOLS, streaming=False)
        self.assertEqual(payload["reasoning_effort"], "low")
        provider.effort = ""
        payload = provider._payload(MESSAGES, TOOLS, streaming=False)
        self.assertNotIn("reasoning_effort", payload)

    def test_mock_records_effort_and_invalid_is_auto(self):
        self.assertEqual(MockProvider([], effort="high").effort, "high")
        self.assertEqual(MockProvider([], effort="bogus").effort, "")
        provider = AnthropicProvider(
            model="m", api_key="k", effort="bogus")
        self.assertEqual(provider.effort, "")

if __name__ == "__main__":
    unittest.main()
