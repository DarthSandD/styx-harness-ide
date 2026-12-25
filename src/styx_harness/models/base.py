"""Model provider interface and shared turn types.

Stage 0 contract, shared by the runtime and every provider:

- Canonical messages are OpenAI-like dicts. Roles are system, user,
  assistant (with optional tool_calls) and tool (with tool_call_id,
  name and content).
- Tool definitions passed to complete() are OpenAI function-tool dicts:
  {"type": "function", "function": {"name": ..., "description": ...,
  "parameters": {...JSON schema...}}}.
- complete(messages, tools, on_text_delta=None) returns an AssistantTurn
  holding text, zero or more parallel ToolCalls, Usage accounting, the
  finish reason and the model name. on_text_delta, when given, is
  called with each streamed text fragment as it arrives.

next_action(context) is the legacy one-JSON-action interface kept for
compatibility. New code should use complete().
"""
from __future__ import annotations

import errno
import http.client
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

TextDeltaCallback = Callable[[str], None]


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cost_usd: Optional[float] = None
    raw: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "raw": dict(self.raw),
        }


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict = field(default_factory=dict)
    raw_arguments: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "arguments": dict(self.arguments),
            "raw_arguments": self.raw_arguments,
        }

    def to_openai_dict(self) -> dict:
        """Canonical assistant-message tool_call entry."""
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": json.dumps(self.arguments),
            },
        }


@dataclass
class AssistantTurn:
    text: str = ""
    tool_calls: list = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str = ""
    model: str = ""
    raw: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "usage": self.usage.to_dict(),
            "finish_reason": self.finish_reason,
            "model": self.model,
            "raw": dict(self.raw),
        }

    def to_message(self) -> dict:
        """Canonical assistant message for the next complete() call."""
        message: dict[str, Any] = {"role": "assistant", "content": self.text or None}
        if self.tool_calls:
            message["tool_calls"] = [call.to_openai_dict() for call in self.tool_calls]
        return message


def parse_arguments(value: Any) -> tuple[dict, str]:
    """Return (arguments dict, raw string). Malformed JSON never raises."""
    if value is None:
        return {}, ""
    if isinstance(value, dict):
        return dict(value), json.dumps(value)
    if isinstance(value, str):
        if not value.strip():
            return {}, value
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}, value
        if isinstance(parsed, dict):
            return parsed, value
        return {}, value
    return {}, json.dumps(value)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _first_int(data: dict, keys: Iterable[str]) -> int:
    for key in keys:
        if data.get(key) is not None:
            return _as_int(data[key])
    return 0


def _nested_int(data: dict, parents: Iterable[str], keys: Iterable[str]) -> int:
    for parent in parents:
        child = data.get(parent)
        if isinstance(child, dict):
            value = _first_int(child, keys)
            if value:
                return value
    return 0


def usage_from_mapping(
    data: Any,
    input_cost_per_million: float = 0,
    output_cost_per_million: float = 0,
) -> Usage:
    """Normalise provider usage variants into Usage.

    Accepts OpenAI prompt/completion naming, Anthropic input/output
    naming, cached and reasoning detail blocks, and provider cost
    fields. When the provider reports no cost and pricing rates are
    configured, cost is calculated from the rates. Otherwise cost_usd
    stays None rather than a fabricated zero.
    """
    if not isinstance(data, dict) or not data:
        usage = Usage(raw=dict(data) if isinstance(data, dict) else {})
        return _apply_pricing(usage, input_cost_per_million, output_cost_per_million)
    input_tokens = _first_int(data, ("input_tokens", "prompt_tokens"))
    output_tokens = _first_int(data, ("output_tokens", "completion_tokens"))
    cached = _first_int(
        data,
        ("cached_input_tokens", "cached_tokens", "cache_read_input_tokens"),
    ) or _nested_int(
        data,
        ("prompt_tokens_details", "input_tokens_details"),
        ("cached_tokens", "cached_input_tokens", "cache_read_input_tokens"),
    )
    # Cache writes: Anthropic reports cache_creation_input_tokens
    # (newer responses also break it down under a cache_creation
    # block by TTL); some OpenAI-compatible providers report
    # cache_creation_tokens in the prompt-token details.
    creation = _first_int(
        data,
        ("cache_creation_input_tokens", "cache_creation_tokens"),
    ) or _nested_int(
        data,
        ("prompt_tokens_details", "input_tokens_details"),
        ("cache_creation_input_tokens", "cache_creation_tokens"),
    )
    if not creation and isinstance(data.get("cache_creation"), dict):
        block = data["cache_creation"]
        creation = (
            _as_int(block.get("ephemeral_5m_input_tokens"))
            + _as_int(block.get("ephemeral_1h_input_tokens"))
        )
    reasoning = _first_int(data, ("reasoning_tokens",)) or _nested_int(
        data,
        ("completion_tokens_details", "output_tokens_details"),
        ("reasoning_tokens",),
    )
    total = _first_int(data, ("total_tokens",)) or (input_tokens + output_tokens)
    cost = None
    for key in ("cost_usd", "cost", "total_cost"):
        if data.get(key) is not None:
            try:
                cost = float(data[key])
            except (TypeError, ValueError):
                cost = None
            break
    usage = Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached,
        cache_creation_input_tokens=creation,
        reasoning_tokens=reasoning,
        total_tokens=total,
        cost_usd=cost,
        raw=dict(data),
    )
    return _apply_pricing(usage, input_cost_per_million, output_cost_per_million)


def _apply_pricing(usage: Usage, input_rate: float, output_rate: float) -> Usage:
    if usage.cost_usd is None and (input_rate or output_rate):
        usage.cost_usd = (
            usage.input_tokens * float(input_rate)
            + usage.output_tokens * float(output_rate)
        ) / 1_000_000
    return usage


_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)((?:api[_-]?key|x-api-key|authorization)[\"'\s:=]+)[^\"'\s,}]+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
)


def redact(text: str, secret: str = "") -> str:
    """Strip credentials from text destined for errors or logs."""
    cleaned = str(text)
    if secret:
        cleaned = cleaned.replace(secret, "[redacted]")
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(
            lambda match: (match.group(1) + "[redacted]") if match.lastindex else "[redacted]",
            cleaned,
        )
    return cleaned


class ProviderError(RuntimeError):
    """A provider failure with its retry classification preserved.

    Subclasses RuntimeError so existing callers and error messages
    keep working unchanged; the extra fields are what the runtime
    retry policy (Stage 59) reads:

    - transient: True when retrying the same turn can plausibly
      succeed (network drop, timeout, HTTP 408/429/5xx), False
      when it cannot (HTTP 4xx auth/bad-request and friends), None
      when the provider does not know.
    - status: the HTTP status when one is known, else None.
    - retry_after: server-supplied Retry-After seconds, else None.
    - attempts / retry_exhausted: filled in by the runtime when
      the transient retry budget runs out.
    """

    def __init__(self, message: str, transient: Optional[bool] = None,
                 status: Optional[int] = None,
                 retry_after: Optional[float] = None):
        super().__init__(message)
        self.transient = transient
        self.status = status
        self.retry_after = retry_after
        self.attempts = 0
        self.retry_exhausted = False


# HTTP statuses where the same request may succeed later. 408 and
# 429 are the retryable 4xx; every 5xx (including Anthropic's 529
# overloaded) is server-side. Other 4xx are fatal: retrying an
# auth or bad-request failure only repeats it.
_TRANSIENT_HTTP_STATUSES = {408, 429}

# OSError errnos that mean the network path failed, not the request.
_NETWORK_ERRNOS = {
    errno.ECONNRESET, errno.ECONNREFUSED, errno.ECONNABORTED,
    errno.ETIMEDOUT, errno.EPIPE, errno.EHOSTUNREACH,
    errno.ENETUNREACH, errno.ENETDOWN, errno.EAGAIN,
}

# Error "type" strings providers put in a 200/stream error body.
_TRANSIENT_ERROR_TYPES = {
    "rate_limit_error", "overloaded_error", "api_error",
    "server_error", "service_unavailable", "timeout_error",
}
_FATAL_ERROR_TYPES = {
    "authentication_error", "permission_error", "invalid_request_error",
    "not_found_error", "request_too_large", "billing_error",
}

_HTTP_STATUS_IN_MESSAGE = re.compile(r"\bHTTP (\d{3})\b")


def _status_is_transient(status: int) -> bool:
    return status in _TRANSIENT_HTTP_STATUSES or 500 <= status <= 599


def classify_provider_error(exc: BaseException) -> str:
    """Classify a provider failure: "transient", "fatal", "unknown".

    Transient failures get the runtime's backoff retry budget.
    Fatal failures stop the run at once. Unknown failures keep the
    pre-Stage-59 behaviour (the max_consecutive_failures loop), so
    an unrecognised error can neither retry forever nor kill a run
    that used to recover. The cause chain is walked because
    providers historically flattened network errors into
    RuntimeError with the original as __cause__.
    """
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        verdict = _classify_one(current)
        if verdict != "unknown":
            return verdict
        current = current.__cause__ or current.__context__
    return "unknown"


def _classify_one(exc: BaseException) -> str:
    if isinstance(exc, ProviderError):
        if exc.transient is not None:
            return "transient" if exc.transient else "fatal"
        if exc.status is not None:
            return "transient" if _status_is_transient(exc.status) else "fatal"
        return "unknown"
    if isinstance(exc, urllib.error.HTTPError):
        return "transient" if _status_is_transient(exc.code) else "fatal"
    if isinstance(exc, urllib.error.URLError):
        # DNS failure, refused/reset connection, unreachable host:
        # the request never reached a verdict from the server.
        return "transient"
    if isinstance(exc, (TimeoutError, ConnectionError,
                        http.client.IncompleteRead, ssl.SSLError,
                        socket.gaierror)):
        return "transient"
    if isinstance(exc, OSError) and exc.errno in _NETWORK_ERRNOS:
        return "transient"
    status = getattr(exc, "status", None) or getattr(exc, "code", None)
    if isinstance(status, int) and 400 <= status <= 599:
        return "transient" if _status_is_transient(status) else "fatal"
    match = _HTTP_STATUS_IN_MESSAGE.search(str(exc))
    if match:
        # Legacy flattened message, e.g. "model request failed
        # with HTTP 503: ...". The status is explicit, trust it.
        return ("transient" if _status_is_transient(int(match.group(1)))
                else "fatal")
    return "unknown"


def parse_retry_after(headers: Any) -> Optional[float]:
    """Retry-After header as seconds (delta or HTTP-date), else None."""
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After") or headers.get("retry-after")
    except Exception:
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def provider_http_error(exc: urllib.error.HTTPError,
                        secret: str = "") -> ProviderError:
    """ProviderError for an HTTPError, message unchanged from before."""
    return ProviderError(
        http_error_message(exc, secret),
        transient=_status_is_transient(exc.code),
        status=int(exc.code),
        retry_after=parse_retry_after(getattr(exc, "headers", None)
                                      or getattr(exc, "hdrs", None)),
    )


def provider_request_error(exc: BaseException, secret: str = "",
                           prefix: str = "model request failed") -> ProviderError:
    """Wrap a non-HTTP request failure, preserving its classification.

    Message shape matches the historical RuntimeError text. A
    network failure is transient; anything else stays unknown
    (transient=None) so the old failure loop still governs it.
    """
    verdict = classify_provider_error(exc)
    return ProviderError(
        "%s: %s" % (prefix, redact(str(exc), secret)),
        transient=True if verdict == "transient" else None,
    )


def provider_body_error(detail: Any, secret: str = "",
                        prefix: str = "model request failed") -> ProviderError:
    """ProviderError for an error object inside a 200/stream body.

    Some endpoints report rate-limit/overload this way instead of
    an HTTP status; the status/code/type fields, when present and
    recognisable, decide the classification. Otherwise unknown.
    """
    status = None
    transient = None
    if isinstance(detail, dict):
        for key in ("status", "status_code", "code"):
            value = detail.get(key)
            if isinstance(value, int) and 400 <= value <= 599:
                status = value
                transient = _status_is_transient(value)
                break
        if transient is None:
            kind = str(detail.get("type") or "").strip().lower()
            if kind in _TRANSIENT_ERROR_TYPES:
                transient = True
            elif kind in _FATAL_ERROR_TYPES:
                transient = False
    return ProviderError(
        "%s: %s" % (prefix, redact(json.dumps(detail)[:500], secret)),
        transient=transient,
        status=status,
    )


def http_error_message(exc: urllib.error.HTTPError, secret: str = "") -> str:
    body = ""
    try:
        raw = exc.read()
        if isinstance(raw, bytes):
            body = raw.decode("utf-8", "replace")
        elif raw:
            body = str(raw)
    except Exception:
        body = ""
    body = redact(body.strip(), secret)[:500]
    message = "model request failed with HTTP %s" % exc.code
    if body:
        message += ": " + body
    return message


def open_request(opener: Any, request: urllib.request.Request, timeout_seconds: float):
    """Call an injected opener, defaulting to urllib.request.urlopen.

    An opener may be a callable taking (request, timeout=...) like
    urlopen, a callable taking just (request), or an object with an
    open() method of either shape.
    """
    target = opener if opener is not None else urllib.request.urlopen
    if not callable(target) and hasattr(target, "open"):
        target = target.open
    try:
        return target(request, timeout=timeout_seconds)
    except TypeError:
        return target(request)


def read_body(response: Any) -> bytes:
    raw = response.read()
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        return raw.encode("utf-8")
    return b""


def iter_lines(response: Any) -> Iterable[str]:
    """Yield decoded lines from a streaming response object."""
    try:
        iterator = iter(response)
    except TypeError:
        iterator = None
    if iterator is not None:
        for line in iterator:
            if isinstance(line, bytes):
                yield line.decode("utf-8", "replace").rstrip("\r\n")
            else:
                yield str(line).rstrip("\r\n")
        return
    for line in read_body(response).decode("utf-8", "replace").splitlines():
        yield line


def content_text(content: Any) -> str:
    """Extract plain text from a string or a list of content parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type") == "image":
                    from styx_harness.vision import image_placeholder

                    parts.append(image_placeholder(part))
                elif part.get("type") in ("text", "output_text", None) and part.get("text"):
                    parts.append(str(part["text"]))
                elif part.get("content"):
                    parts.append(content_text(part["content"]))
        return "".join(parts)
    return str(content)


LEGACY_SYSTEM_PROMPT = (
    "You are Styx, a careful coding agent. "
    "Return exactly one JSON object, no other text. "
    "Tools: list_files {subdir}, read_file {path}, write_file {path, content}, "
    "search_files {query}, terminal {command}, finish {summary}, "
    "ask_user {question}, remember {kind, text}. "
    "Example finish action: {\"type\": \"finish\", \"summary\": \"Done.\"}."
)

# Native tool name back to legacy action type, for next_action().
LEGACY_ACTION_TYPES = {
    "bash": "terminal",
    "read": "read_file",
    "write": "write_file",
    "glob": "list_files",
    "grep": "search_files",
}


class ModelProvider:
    name: str = ""
    # Stage 36: only a live model provider may be called for a
    # compaction summary. Scripted/mock providers consume a queued
    # turn per complete() call, so automatic compaction must never
    # call them; they keep the extractive summary.
    supports_model_summary: bool = False

    def complete(
        self,
        messages: list,
        tools: Optional[list] = None,
        on_text_delta: Optional[TextDeltaCallback] = None,
    ) -> AssistantTurn:
        raise NotImplementedError

    def next_action(self, context: dict) -> dict:
        """Legacy interface: one JSON action dict per turn.

        Delegates to complete() with no native tools and parses the
        reply text as the action JSON. A native tool call, if the
        model returns one anyway, is mapped back to a legacy action.
        """
        task = context.get("task", "")
        history = context.get("history", [])[-10:]
        messages = [
            {"role": "system", "content": LEGACY_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "Task: %s\nHistory (most recent first is last): %s"
                % (task, json.dumps(history)),
            },
        ]
        turn = self.complete(messages, [])
        if turn.tool_calls:
            call = turn.tool_calls[0]
            action = {"type": LEGACY_ACTION_TYPES.get(call.name, call.name)}
            action.update(call.arguments)
            return action
        try:
            action = json.loads(turn.text)
        except ValueError as exc:
            raise RuntimeError("model did not return a valid JSON action") from exc
        if not isinstance(action, dict) or "type" not in action:
            raise RuntimeError("model action missing type")
        return action
