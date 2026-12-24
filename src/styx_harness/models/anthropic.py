"""Anthropic Messages API provider adapter.

Translates the canonical OpenAI-like messages and function-tool
definitions used by the runtime into Anthropic Messages format and
back into an AssistantTurn. System text is sent separately, assistant
tool calls become tool_use blocks, and tool results become user
tool_result blocks, with consecutive tool results merged into one
user turn as the API expects for parallel calls.

Streaming and non-streaming responses are both parsed, including
fragmented tool input JSON. Usage and cost accounting follow the
shared rules in models/base.py.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from styx_harness.config import normalize_effort
from styx_harness.models.base import (
    AssistantTurn,
    ModelProvider,
    ToolCall,
    classify_provider_error,
    content_text,
    iter_lines,
    open_request,
    parse_arguments,
    provider_body_error,
    provider_http_error,
    provider_request_error,
    read_body,
    usage_from_mapping,
)

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_BASE_URL = "https://api.anthropic.com"


class AnthropicProvider(ModelProvider):
    name = "anthropic"
    supports_model_summary = True

    def __init__(
        self,
        model: str,
        api_key: str = "",
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 60,
        stream: bool = True,
        max_tokens: int = 8192,
        opener=None,
        input_cost_per_million: float = 0,
        output_cost_per_million: float = 0,
        effort: str = "",
    ):
        if not model:
            raise ValueError("model is required for the Anthropic provider")
        self.model = model
        self.api_key = api_key
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.stream = stream
        self.max_tokens = max_tokens
        self.opener = opener
        self.input_cost_per_million = input_cost_per_million
        self.output_cost_per_million = output_cost_per_million
        # "" is auto: no output_config in the payload. Mutable so
        # /effort and Shift+Up/Down retune the live provider.
        self.effort = normalize_effort(effort) or ""

    @property
    def _url(self) -> str:
        if self.base_url.endswith("/v1/messages"):
            return self.base_url
        if self.base_url.endswith("/v1"):
            return self.base_url + "/messages"
        return self.base_url + "/v1/messages"

    def complete(self, messages, tools=None, on_text_delta=None) -> AssistantTurn:
        payload = self._payload(messages, tools, streaming=bool(self.stream))
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if self.stream else "application/json",
            "anthropic-version": ANTHROPIC_VERSION,
        }
        if self.api_key:
            headers["x-api-key"] = self.api_key
        request = urllib.request.Request(
            self._url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            response = open_request(self.opener, request, self.timeout_seconds)
        except urllib.error.HTTPError as exc:
            raise provider_http_error(exc, self.api_key) from exc
        except Exception as exc:
            raise provider_request_error(exc, self.api_key) from exc
        try:
            if self.stream:
                return self._parse_stream(response, on_text_delta)
            body = json.loads(read_body(response).decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise provider_http_error(exc, self.api_key) from exc
        except ValueError as exc:
            raise RuntimeError("model did not return valid JSON") from exc
        except RuntimeError:
            raise
        except Exception as exc:
            # Network drop while streaming/reading the body:
            # transient, the runtime retries the same turn.
            if classify_provider_error(exc) == "transient":
                raise provider_request_error(exc, self.api_key) from exc
            raise
        finally:
            _close(response)
        turn = self._turn_from_body(body)
        if on_text_delta is not None and turn.text:
            on_text_delta(turn.text)
        return turn

    # -- request conversion -------------------------------------------

    def _payload(self, messages, tools, streaming: bool) -> dict:
        system_parts: list[str] = []
        converted: list[dict] = []

        def append_turn(role: str, blocks: list) -> None:
            if not blocks:
                return
            if converted and converted[-1]["role"] == role:
                converted[-1]["content"].extend(blocks)
            else:
                converted.append({"role": role, "content": list(blocks)})

        for message in messages or []:
            if not isinstance(message, dict):
                continue
            role = message.get("role", "user")
            if role == "system":
                text = content_text(message.get("content"))
                if text:
                    system_parts.append(text)
            elif role == "tool":
                append_turn(
                    "user",
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": str(message.get("tool_call_id") or ""),
                            "content": content_text(message.get("content")),
                        }
                    ],
                )
            elif role == "assistant":
                blocks = []
                text = content_text(message.get("content"))
                if text:
                    blocks.append({"type": "text", "text": text})
                for item in message.get("tool_calls") or []:
                    if not isinstance(item, dict):
                        continue
                    function = (
                        item.get("function")
                        if isinstance(item.get("function"), dict)
                        else {}
                    )
                    arguments, _raw = parse_arguments(
                        function.get("arguments", item.get("arguments", {}))
                    )
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(item.get("id") or ""),
                            "name": str(function.get("name") or item.get("name") or ""),
                            "input": arguments,
                        }
                    )
                append_turn("assistant", blocks)
            else:
                blocks = _user_blocks(message.get("content"))
                append_turn("user", blocks)

        payload: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": converted,
            "stream": streaming,
        }
        effort = normalize_effort(getattr(self, "effort", "")) or ""
        if effort:
            payload["output_config"] = {"effort": effort}
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        converted_tools = [self._convert_tool(tool) for tool in tools or []]
        converted_tools = [tool for tool in converted_tools if tool]
        if converted_tools:
            payload["tools"] = converted_tools
            payload["tool_choice"] = {
                "type": "auto",
                "disable_parallel_tool_use": False,
            }
        return payload

    @staticmethod
    def _convert_tool(tool) -> dict:
        if not isinstance(tool, dict):
            return {}
        function = tool.get("function") if isinstance(tool.get("function"), dict) else None
        if function is not None:
            schema = function.get("parameters")
            return {
                "name": str(function.get("name") or ""),
                "description": str(function.get("description") or ""),
                "input_schema": schema
                if isinstance(schema, dict)
                else {"type": "object", "properties": {}},
            }
        if tool.get("name"):
            schema = tool.get("input_schema") or tool.get("parameters")
            return {
                "name": str(tool["name"]),
                "description": str(tool.get("description") or ""),
                "input_schema": schema
                if isinstance(schema, dict)
                else {"type": "object", "properties": {}},
            }
        return {}

    # -- response parsing ---------------------------------------------

    def _usage(self, data) -> object:
        return usage_from_mapping(
            data, self.input_cost_per_million, self.output_cost_per_million
        )

    def _turn_from_body(self, body: dict) -> AssistantTurn:
        if not isinstance(body, dict):
            raise RuntimeError("model did not return a valid response object")
        if body.get("type") == "error" or body.get("error"):
            detail = body.get("error") or body
            raise provider_body_error(detail, self.api_key)
        text_parts = []
        calls = []
        for block in body.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text_parts.append(str(block.get("text") or ""))
            elif block.get("type") == "tool_use":
                arguments, raw_arguments = parse_arguments(block.get("input", {}))
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or "call_%d" % (len(calls) + 1)),
                        name=str(block.get("name") or ""),
                        arguments=arguments,
                        raw_arguments=raw_arguments,
                    )
                )
        return AssistantTurn(
            text="".join(text_parts),
            tool_calls=calls,
            usage=self._usage(body.get("usage")),
            finish_reason=str(body.get("stop_reason") or ""),
            model=str(body.get("model") or self.model),
            raw=dict(body),
        )

    def _parse_stream(self, response, on_text_delta) -> AssistantTurn:
        text_parts: list[str] = []
        # index -> {"id", "name", "input_json", "input"}
        blocks: dict[int, dict] = {}
        finish_reason = ""
        model = self.model
        usage_data: dict = {}
        event_count = 0
        for line in iter_lines(response):
            stripped = line.strip()
            if not stripped or stripped.startswith("event:") or stripped.startswith(":"):
                continue
            if not stripped.startswith("data:"):
                continue
            data = stripped[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                event = json.loads(data)
            except ValueError as exc:
                raise RuntimeError("model stream contained invalid JSON") from exc
            if not isinstance(event, dict):
                continue
            event_count += 1
            kind = event.get("type", "")
            if kind == "error":
                raise provider_body_error(
                    event.get("error") or event, self.api_key,
                    prefix="model stream error")
            if kind == "message_start":
                message = event.get("message") or {}
                if message.get("model"):
                    model = str(message["model"])
                if isinstance(message.get("usage"), dict):
                    usage_data.update(message["usage"])
            elif kind == "content_block_start":
                index = event.get("index", len(blocks))
                block = event.get("content_block") or {}
                entry = blocks.setdefault(
                    index, {"id": "", "name": "", "input_json": "", "input": None}
                )
                if block.get("type") == "tool_use":
                    entry["id"] = str(block.get("id") or "")
                    entry["name"] = str(block.get("name") or "")
                    if isinstance(block.get("input"), dict) and block["input"]:
                        entry["input"] = block["input"]
                elif block.get("type") == "text" and block.get("text"):
                    fragment = str(block["text"])
                    text_parts.append(fragment)
                    if on_text_delta is not None:
                        on_text_delta(fragment)
            elif kind == "content_block_delta":
                index = event.get("index", 0)
                delta = event.get("delta") or {}
                delta_type = delta.get("type", "")
                if delta_type == "text_delta" and delta.get("text"):
                    fragment = str(delta["text"])
                    text_parts.append(fragment)
                    if on_text_delta is not None:
                        on_text_delta(fragment)
                elif delta_type == "input_json_delta":
                    entry = blocks.setdefault(
                        index,
                        {"id": "", "name": "", "input_json": "", "input": None},
                    )
                    entry["input_json"] += str(delta.get("partial_json") or "")
                # thinking_delta and signature_delta carry no tool or
                # answer text, so they are deliberately not surfaced.
            elif kind == "message_delta":
                delta = event.get("delta") or {}
                if delta.get("stop_reason"):
                    finish_reason = str(delta["stop_reason"])
                if isinstance(event.get("usage"), dict):
                    # Output counts in message_delta are cumulative,
                    # so they replace rather than add.
                    usage_data.update(event["usage"])
        calls = []
        for index in sorted(blocks):
            entry = blocks[index]
            if not entry["name"] and not entry["id"]:
                continue
            if entry["input_json"]:
                arguments, raw_arguments = parse_arguments(entry["input_json"])
            elif entry["input"] is not None:
                arguments, raw_arguments = parse_arguments(entry["input"])
            else:
                arguments, raw_arguments = {}, ""
            calls.append(
                ToolCall(
                    id=entry["id"] or "call_%d" % (len(calls) + 1),
                    name=entry["name"],
                    arguments=arguments,
                    raw_arguments=raw_arguments,
                )
            )
        return AssistantTurn(
            text="".join(text_parts),
            tool_calls=calls,
            usage=self._usage(usage_data),
            finish_reason=finish_reason,
            model=model,
            raw={"streamed": True, "events": event_count, "usage": dict(usage_data)},
        )


def _user_blocks(content) -> list:
    if isinstance(content, list):
        blocks = []
        for part in content:
            if isinstance(part, str) and part:
                blocks.append({"type": "text", "text": part})
            elif isinstance(part, dict):
                if part.get("type") in ("text", "input_text", None) and part.get("text"):
                    blocks.append({"type": "text", "text": str(part["text"])})
                elif part.get("type") == "image":
                    if part.get("data"):
                        blocks.append({
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": str(
                                    part.get("media_type") or "image/png"),
                                "data": str(part["data"]),
                            },
                        })
                    else:
                        # Resumed session: data was stripped before
                        # persistence; say so instead of dropping it.
                        from styx_harness.vision import image_placeholder

                        blocks.append({
                            "type": "text",
                            "text": image_placeholder(part)
                            + " (image data not retained in the "
                            "saved session)",
                        })
                elif part.get("type") in ("text", "tool_result"):
                    blocks.append(dict(part))
        return blocks
    text = content_text(content)
    return [{"type": "text", "text": text}] if text else []


def _close(response) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
