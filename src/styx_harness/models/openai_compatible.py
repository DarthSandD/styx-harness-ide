"""OpenAI-compatible provider adapter, including router endpoints.

This adapter calls an HTTP chat completions endpoint directly with
native tool calling. It does not invoke any other agent CLI. That is
the point of the own-agent-loop direction: Styx owns the loop, the
endpoint only supplies model turns.

Configuration, all from the environment or CLI flags, never hard-coded:
  STYX_BASE_URL  e.g. http://127.0.0.1:20128/v1 for a local router
  STYX_MODEL     the model name on that endpoint
  STYX_API_KEY   the key for that endpoint; empty means no auth header
                 is sent and a server rejection is reported, not hidden.

complete() streams by default and falls back once to a non-streaming
request when the endpoint rejects streaming before producing output.
next_action() keeps the legacy one-JSON-action behaviour.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from styx_harness.config import normalize_effort
from styx_harness.models.base import (
    LEGACY_SYSTEM_PROMPT,
    AssistantTurn,
    ModelProvider,
    ToolCall,
    classify_provider_error,
    content_text,
    http_error_message,
    iter_lines,
    open_request,
    parse_arguments,
    provider_body_error,
    provider_http_error,
    provider_request_error,
    read_body,
    redact,
    usage_from_mapping,
)

SYSTEM_PROMPT = LEGACY_SYSTEM_PROMPT

# Statuses that plausibly mean "streaming or stream_options unsupported"
# rather than an auth, quota or server failure worth surfacing as-is.
_STREAM_REJECT_STATUSES = {400, 404, 405, 406, 415, 422, 501}


class _StreamRejected(Exception):
    """Streaming was rejected before any output was produced."""


class OpenAICompatibleProvider(ModelProvider):
    name = "openai_compatible"
    supports_model_summary = True

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_seconds: float = 60,
        stream: bool = True,
        opener=None,
        input_cost_per_million: float = 0,
        output_cost_per_million: float = 0,
        effort: str = "",
    ):
        if not base_url:
            raise ValueError("base_url is required for the OpenAI-compatible provider")
        if not model:
            raise ValueError("model is required for the OpenAI-compatible provider")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.stream = stream
        self.opener = opener
        self.input_cost_per_million = input_cost_per_million
        self.output_cost_per_million = output_cost_per_million
        # "" is auto: no reasoning_effort in the payload. Mutable
        # so /effort and Shift+Up/Down retune the live provider.
        self.effort = normalize_effort(effort) or ""

    @property
    def _url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return self.base_url + "/chat/completions"

    def _request(self, payload: dict, streaming: bool) -> urllib.request.Request:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if streaming else "application/json",
        }
        if self.api_key:
            headers["Authorization"] = "Bearer %s" % self.api_key
        return urllib.request.Request(
            self._url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

    def _payload(self, messages, tools, streaming: bool) -> dict:
        payload: dict = {
            "model": self.model,
            "messages": [_wire_message(m) for m in messages or []],
            "stream": streaming,
        }
        if tools:
            payload["tools"] = list(tools)
            payload["tool_choice"] = "auto"
            payload["parallel_tool_calls"] = True
        if streaming:
            payload["stream_options"] = {"include_usage": True}
        effort = normalize_effort(getattr(self, "effort", "")) or ""
        if effort:
            # reasoning_effort tops out at xhigh on this wire
            # shape; the canonical "max" clamps to it.
            payload["reasoning_effort"] = \
                "xhigh" if effort == "max" else effort
        return payload

    def complete(self, messages, tools=None, on_text_delta=None) -> AssistantTurn:
        if self.stream:
            try:
                return self._complete_streaming(messages, tools, on_text_delta)
            except _StreamRejected as rejected:
                turn = self._complete_non_streaming(messages, tools, on_text_delta)
                turn.raw["stream_fallback"] = True
                turn.raw["stream_fallback_reason"] = redact(str(rejected), self.api_key)
                return turn
        return self._complete_non_streaming(messages, tools, on_text_delta)

    def _open(self, payload: dict, streaming: bool):
        request = self._request(payload, streaming)
        try:
            return open_request(self.opener, request, self.timeout_seconds)
        except urllib.error.HTTPError as exc:
            if streaming and exc.code in _STREAM_REJECT_STATUSES:
                raise _StreamRejected(http_error_message(exc, self.api_key)) from exc
            raise provider_http_error(exc, self.api_key) from exc
        except Exception as exc:
            raise provider_request_error(exc, self.api_key) from exc

    def _complete_non_streaming(self, messages, tools, on_text_delta) -> AssistantTurn:
        payload = self._payload(messages, tools, streaming=False)
        response = self._open(payload, streaming=False)
        try:
            body = json.loads(read_body(response).decode("utf-8", "replace"))
        except ValueError as exc:
            raise RuntimeError("model did not return valid JSON") from exc
        except Exception as exc:
            # Connection dropped while reading the body: transient,
            # the runtime retries the same turn (Stage 59).
            if classify_provider_error(exc) == "transient":
                raise provider_request_error(exc, self.api_key) from exc
            raise
        finally:
            _close(response)
        turn = self._turn_from_body(body)
        if on_text_delta is not None and turn.text:
            on_text_delta(turn.text)
        return turn

    def _turn_from_body(self, body: dict) -> AssistantTurn:
        if not isinstance(body, dict):
            raise RuntimeError("model did not return a valid response object")
        if body.get("error"):
            raise provider_body_error(body["error"], self.api_key)
        choices = body.get("choices") or []
        choice = choices[0] if choices and isinstance(choices[0], dict) else {}
        message = choice.get("message") or choice.get("delta") or {}
        calls = []
        for index, item in enumerate(message.get("tool_calls") or []):
            if not isinstance(item, dict):
                continue
            function = item.get("function") if isinstance(item.get("function"), dict) else {}
            arguments, raw_arguments = parse_arguments(
                function.get("arguments", item.get("arguments", ""))
            )
            calls.append(
                ToolCall(
                    id=str(item.get("id") or "call_%d" % (index + 1)),
                    name=str(function.get("name") or item.get("name") or ""),
                    arguments=arguments,
                    raw_arguments=raw_arguments,
                )
            )
        if not calls and isinstance(message.get("function_call"), dict):
            legacy = message["function_call"]
            arguments, raw_arguments = parse_arguments(legacy.get("arguments", ""))
            calls.append(
                ToolCall(
                    id="call_1",
                    name=str(legacy.get("name") or ""),
                    arguments=arguments,
                    raw_arguments=raw_arguments,
                )
            )
        return AssistantTurn(
            text=content_text(message.get("content")),
            tool_calls=calls,
            usage=usage_from_mapping(
                body.get("usage"),
                self.input_cost_per_million,
                self.output_cost_per_million,
            ),
            finish_reason=str(choice.get("finish_reason") or ""),
            model=str(body.get("model") or self.model),
            raw=dict(body),
        )

    def _complete_streaming(self, messages, tools, on_text_delta) -> AssistantTurn:
        payload = self._payload(messages, tools, streaming=True)
        response = self._open(payload, streaming=True)
        text_parts: list[str] = []
        # index -> {"id": str, "name": str, "arguments": str}
        pending: dict[int, dict] = {}
        finish_reason = ""
        model = self.model
        usage_data = None
        chunk_count = 0
        emitted = False
        buffered_plain: list[str] = []
        try:
            for line in iter_lines(response):
                stripped = line.strip()
                if not stripped:
                    continue
                if buffered_plain:
                    buffered_plain.append(line)
                    continue
                if stripped.startswith(":"):
                    continue
                if not stripped.startswith("data:"):
                    # A plain JSON body despite stream=true. Buffer it
                    # and parse it as a non-streaming response below.
                    buffered_plain.append(line)
                    continue
                data = stripped[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    if not emitted:
                        raise _StreamRejected("streaming response was not valid SSE JSON")
                    raise RuntimeError("model stream contained invalid JSON")
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    detail = redact(json.dumps(chunk["error"])[:500], self.api_key)
                    if not emitted:
                        raise _StreamRejected("model stream error: " + detail)
                    raise provider_body_error(
                        chunk["error"], self.api_key,
                        prefix="model stream error")
                chunk_count += 1
                if chunk.get("model"):
                    model = str(chunk["model"])
                if isinstance(chunk.get("usage"), dict):
                    usage_data = chunk["usage"]
                for choice in chunk.get("choices") or []:
                    if not isinstance(choice, dict):
                        continue
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    delta = choice.get("delta") or choice.get("message") or {}
                    fragment = content_text(delta.get("content"))
                    if fragment:
                        emitted = True
                        text_parts.append(fragment)
                        if on_text_delta is not None:
                            on_text_delta(fragment)
                    for position, item in enumerate(delta.get("tool_calls") or []):
                        if not isinstance(item, dict):
                            continue
                        emitted = True
                        index = item.get("index")
                        if not isinstance(index, int):
                            index = position
                            # A new id at an occupied slot means the
                            # endpoint omitted index; use a fresh slot.
                            existing = pending.get(index)
                            if existing and item.get("id") and existing["id"] not in ("", item["id"]):
                                index = max(pending) + 1
                        slot = pending.setdefault(
                            index, {"id": "", "name": "", "arguments": ""}
                        )
                        if item.get("id"):
                            slot["id"] = str(item["id"])
                        function = item.get("function")
                        if isinstance(function, dict):
                            if function.get("name"):
                                slot["name"] += str(function["name"])
                            if function.get("arguments"):
                                slot["arguments"] += str(function["arguments"])
                        if item.get("name"):
                            slot["name"] += str(item["name"])
                        if item.get("arguments"):
                            slot["arguments"] += str(item["arguments"])
                    legacy = delta.get("function_call")
                    if isinstance(legacy, dict):
                        emitted = True
                        slot = pending.setdefault(
                            0, {"id": "", "name": "", "arguments": ""}
                        )
                        if legacy.get("name"):
                            slot["name"] += str(legacy["name"])
                        if legacy.get("arguments"):
                            slot["arguments"] += str(legacy["arguments"])
        except urllib.error.HTTPError as exc:
            if not emitted and exc.code in _STREAM_REJECT_STATUSES:
                raise _StreamRejected(http_error_message(exc, self.api_key)) from exc
            raise provider_http_error(exc, self.api_key) from exc
        except (_StreamRejected, RuntimeError):
            raise
        except Exception as exc:
            # Network drop mid-stream. Partial text already shown
            # to the user is not resumed; the retried turn streams
            # again from zero (documented Stage 59 limit).
            if classify_provider_error(exc) == "transient":
                raise provider_request_error(exc, self.api_key) from exc
            raise
        finally:
            _close(response)
        if buffered_plain:
            try:
                body = json.loads("\n".join(buffered_plain))
            except ValueError as exc:
                if not emitted:
                    raise _StreamRejected("streaming response was not SSE or JSON") from exc
                raise RuntimeError("model stream contained invalid data") from exc
            turn = self._turn_from_body(body)
            turn.raw["stream_returned_json"] = True
            if on_text_delta is not None and turn.text:
                on_text_delta(turn.text)
            return turn
        calls = []
        for index in sorted(pending):
            slot = pending[index]
            arguments, raw_arguments = parse_arguments(slot["arguments"])
            calls.append(
                ToolCall(
                    id=slot["id"] or "call_%d" % (index + 1),
                    name=slot["name"],
                    arguments=arguments,
                    raw_arguments=raw_arguments,
                )
            )
        return AssistantTurn(
            text="".join(text_parts),
            tool_calls=calls,
            usage=usage_from_mapping(
                usage_data,
                self.input_cost_per_million,
                self.output_cost_per_million,
            ),
            finish_reason=finish_reason,
            model=model,
            raw={"streamed": True, "chunks": chunk_count},
        )


def _close(response) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _wire_message(message):
    """Translate canonical image parts to OpenAI image_url parts.

    Messages without images pass through unchanged. An image whose
    data was stripped before persistence (resumed session) becomes
    an explicit text placeholder, never a broken data URL.
    """
    if not isinstance(message, dict):
        return message
    content = message.get("content")
    if not isinstance(content, list) or not any(
            isinstance(part, dict) and part.get("type") == "image"
            for part in content):
        return message
    from styx_harness.vision import image_placeholder

    wire = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image":
            if part.get("data"):
                wire.append({
                    "type": "image_url",
                    "image_url": {
                        "url": "data:%s;base64,%s" % (
                            part.get("media_type") or "image/png",
                            part["data"]),
                    },
                })
            else:
                wire.append({
                    "type": "text",
                    "text": image_placeholder(part)
                    + " (image data not retained in the saved session)",
                })
        else:
            wire.append(part)
    converted = dict(message)
    converted["content"] = wire
    return converted
