"""OpenTelemetry export over OTLP/HTTP JSON, standard library only.

Exports the append-only event store (events.sqlite3) to an OTLP
collector as traces, metrics, and logs. One trace per session (a
root span plus one span per event), one log record per event linked
to its span, and metrics aggregated over the exported event window
(event, tool-call, and approval counts, token usage, cost, session
duration). Trace and span ids are deterministic hashes of the
session and event identity, so re-exporting the same events yields
the same ids; use --after-seq to page forward instead of
re-exporting a window (metrics are window aggregates and would
double-count on a repeat export).

Configuration follows the OpenTelemetry environment variable
specification where it applies:

  OTEL_SDK_DISABLED=true|false          disable all export
  OTEL_SERVICE_NAME                     service.name resource attr
  OTEL_RESOURCE_ATTRIBUTES=k=v,k2=v2    extra resource attributes
  OTEL_EXPORTER_OTLP_ENDPOINT           base endpoint, e.g.
                                        http://localhost:4318
                                        (/v1/traces etc. appended)
  OTEL_EXPORTER_OTLP_TRACES_ENDPOINT    per-signal endpoint, used
  OTEL_EXPORTER_OTLP_METRICS_ENDPOINT   exactly as given
  OTEL_EXPORTER_OTLP_LOGS_ENDPOINT
  OTEL_EXPORTER_OTLP_HEADERS=k=v,...    headers for every signal
  OTEL_EXPORTER_OTLP_TRACES_HEADERS     per-signal headers (merged
  OTEL_EXPORTER_OTLP_METRICS_HEADERS    over the generic ones)
  OTEL_EXPORTER_OTLP_LOGS_HEADERS
  OTEL_EXPORTER_OTLP_PROTOCOL           only http/json is
  OTEL_EXPORTER_OTLP_TRACES_PROTOCOL    implemented (no deps, so
  OTEL_EXPORTER_OTLP_METRICS_PROTOCOL   no protobuf/gRPC); unset
  OTEL_EXPORTER_OTLP_LOGS_PROTOCOL      means http/json here
  OTEL_EXPORTER_OTLP_TIMEOUT            milliseconds, per spec
  OTEL_EXPORTER_OTLP_TRACES_TIMEOUT     per-signal timeout (ms)
  OTEL_EXPORTER_OTLP_METRICS_TIMEOUT
  OTEL_EXPORTER_OTLP_LOGS_TIMEOUT
  OTEL_TRACES_EXPORTER=otlp|none        per-signal on/off
  OTEL_METRICS_EXPORTER=otlp|none
  OTEL_LOGS_EXPORTER=otlp|none

Styx-specific switches:

  STYX_OTEL_INCLUDE_CONTENT=1   include prompt/tool/message content
                                in attributes (default off: content
                                fields export as length + sha256)
  STYX_OTEL_BATCH_SIZE          spans/log records per request
  STYX_OTEL_MAX_RETRIES         retries on 429/502/503/504 and
                                network errors (default 2)

Export is opt-in: with no endpoint configured nothing is enabled
and nothing is sent (the OTEL default of localhost:4318 is
deliberately not assumed, so a local collector never receives
session data the operator did not ask to send). Payloads are
secret-redacted again on export (the event store already redacts
on write): sensitive keys are replaced wholesale and string values
pass through the audit redactor. Header values and endpoint
credentials are never printed by `styx otel status`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

from styx_harness import __version__
from styx_harness.logging.audit import redact_text

SIGNALS = ("traces", "metrics", "logs")
_SIGNAL_PATHS = {"traces": "/v1/traces", "metrics": "/v1/metrics",
                 "logs": "/v1/logs"}
_SCOPE_NAME = "styx_harness.otel"
_MAX_ATTR_VALUE_CHARS = 1024
_MAX_ATTRIBUTES = 64
_RETRYABLE_STATUS = (429, 502, 503, 504)

# Payload leaf keys that carry prompt/message/tool content. Unless
# content capture is explicitly on, these export as length + hash
# only, never as text.
_CONTENT_KEYS = {
    "task", "system_prompt", "system_extra", "system", "prompt",
    "text", "content", "final_text", "messages", "message",
    "arguments", "args", "command", "cmd", "output", "stdout",
    "stderr", "result", "body", "input", "diff", "patch",
    "file_content", "transcript",
}
_SENSITIVE_SEGMENTS = {
    "password", "passwd", "secret", "token", "auth",
    "authorization", "cookie", "credential", "credentials",
    "bearer", "apikey",
}
_SENSITIVE_JOINED = ("apikey", "privatekey", "accesstoken",
                     "refreshtoken", "clientsecret", "sessionkey")


class OtelConfigError(ValueError):
    """Invalid or incomplete OTEL configuration."""


class OtelExportError(RuntimeError):
    """The collector could not be reached or rejected a request."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _is_sensitive_key(key: str) -> bool:
    segments = [s for s in re.split(r"[^a-z0-9]+", key.lower()) if s]
    if any(segment in _SENSITIVE_SEGMENTS for segment in segments):
        return True
    joined = "".join(segments)
    return any(marker in joined for marker in _SENSITIVE_JOINED)


def parse_key_value_pairs(value: str, env_name: str) -> dict:
    """Parse an OTEL k=v,k2=v2 list (values percent-encoded)."""
    pairs = {}
    if not value:
        return pairs
    for item in str(value).split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise OtelConfigError(
                "%s: expected key=value pairs, got %r" % (env_name, item))
        key, raw = item.split("=", 1)
        key = urllib.parse.unquote(key.strip())
        raw = urllib.parse.unquote(raw.strip())
        if len(raw) >= 2 and raw[0] == raw[-1] == '"':
            raw = raw[1:-1]
        if not key:
            raise OtelConfigError("%s: empty key in %r" % (env_name, item))
        pairs[key] = raw
    return pairs


def redact_url(url: str) -> str:
    """Endpoint URL safe to print: no userinfo, no query values."""
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    netloc = host
    if parts.port:
        netloc = "%s:%d" % (host, parts.port)
    query = "[REDACTED]" if parts.query else ""
    return urllib.parse.urlunsplit(
        (parts.scheme, netloc, parts.path, query, ""))


def _validate_endpoint(url: str, env_name: str) -> str:
    url = str(url or "").strip()
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname \
            or parts.fragment:
        raise OtelConfigError(
            "%s must be an http(s) URL with a host and no fragment, "
            "got %r" % (env_name, redact_url(url) or url))
    return url


_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _validate_headers(headers: dict, env_name: str) -> None:
    for key, value in (headers or {}).items():
        if not _HEADER_NAME.match(str(key)) \
                or "\r" in str(value) or "\n" in str(value):
            raise OtelConfigError(
                "%s contains an invalid header name or value"
                % env_name)


@dataclass
class OtelConfig:
    endpoint: str = ""
    signal_endpoints: dict = field(default_factory=dict)
    headers: dict = field(default_factory=dict)
    signal_headers: dict = field(default_factory=dict)
    protocol: str = "http/json"
    signal_protocols: dict = field(default_factory=dict)
    timeout_s: float = 10.0
    signal_timeouts: dict = field(default_factory=dict)
    service_name: str = "styx"
    resource_attributes: dict = field(default_factory=dict)
    sdk_disabled: bool = False
    exporters: dict = field(
        default_factory=lambda: {signal: "otlp" for signal in SIGNALS})
    include_content: bool = False
    batch_size: int = 512
    max_retries: int = 2

    @classmethod
    def from_env(cls, env=None) -> "OtelConfig":
        env = os.environ if env is None else env

        def get(name):
            return str(env.get(name, "") or "").strip()

        resource = parse_key_value_pairs(
            get("OTEL_RESOURCE_ATTRIBUTES"), "OTEL_RESOURCE_ATTRIBUTES")
        service_name = (get("OTEL_SERVICE_NAME")
                        or resource.get("service.name") or "styx")

        def timeout_ms(name):
            raw = get(name)
            if not raw:
                return None
            try:
                return float(raw) / 1000.0
            except ValueError:
                raise OtelConfigError(
                    "%s must be milliseconds (a number), got %r"
                    % (name, raw))

        signal_endpoints = {}
        signal_headers = {}
        signal_protocols = {}
        signal_timeouts = {}
        exporters = {}
        for signal in SIGNALS:
            upper = signal.upper()
            endpoint = _validate_endpoint(
                get("OTEL_EXPORTER_OTLP_%s_ENDPOINT" % upper),
                "OTEL_EXPORTER_OTLP_%s_ENDPOINT" % upper)
            if endpoint:
                signal_endpoints[signal] = endpoint
            headers = parse_key_value_pairs(
                get("OTEL_EXPORTER_OTLP_%s_HEADERS" % upper),
                "OTEL_EXPORTER_OTLP_%s_HEADERS" % upper)
            if headers:
                signal_headers[signal] = headers
            protocol = get("OTEL_EXPORTER_OTLP_%s_PROTOCOL" % upper)
            if protocol:
                signal_protocols[signal] = protocol.lower()
            timeout = timeout_ms("OTEL_EXPORTER_OTLP_%s_TIMEOUT" % upper)
            if timeout is not None:
                signal_timeouts[signal] = timeout
            exporter = get("OTEL_%s_EXPORTER" % upper).lower() or "otlp"
            exporters[signal] = exporter

        def int_env(name, default):
            raw = get(name)
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                raise OtelConfigError(
                    "%s must be an integer, got %r" % (name, raw))

        generic_timeout = timeout_ms("OTEL_EXPORTER_OTLP_TIMEOUT")
        config = cls(
            endpoint=_validate_endpoint(
                get("OTEL_EXPORTER_OTLP_ENDPOINT"),
                "OTEL_EXPORTER_OTLP_ENDPOINT"),
            signal_endpoints=signal_endpoints,
            headers=parse_key_value_pairs(
                get("OTEL_EXPORTER_OTLP_HEADERS"),
                "OTEL_EXPORTER_OTLP_HEADERS"),
            signal_headers=signal_headers,
            protocol=(get("OTEL_EXPORTER_OTLP_PROTOCOL").lower()
                      or "http/json"),
            signal_protocols=signal_protocols,
            timeout_s=10.0 if generic_timeout is None
            else generic_timeout,
            signal_timeouts=signal_timeouts,
            service_name=service_name,
            resource_attributes=resource,
            sdk_disabled=_truthy(get("OTEL_SDK_DISABLED")),
            exporters=exporters,
            include_content=_truthy(get("STYX_OTEL_INCLUDE_CONTENT")),
            batch_size=int_env("STYX_OTEL_BATCH_SIZE", 512),
            max_retries=int_env("STYX_OTEL_MAX_RETRIES", 2),
        )
        config.validate()
        return config

    def validate(self) -> None:
        _validate_endpoint(self.endpoint, "OTEL_EXPORTER_OTLP_ENDPOINT")
        _validate_headers(self.headers, "OTEL_EXPORTER_OTLP_HEADERS")
        for signal, url in self.signal_endpoints.items():
            _validate_endpoint(
                url, "OTEL_EXPORTER_OTLP_%s_ENDPOINT" % signal.upper())
        for signal, headers in self.signal_headers.items():
            _validate_headers(
                headers,
                "OTEL_EXPORTER_OTLP_%s_HEADERS" % signal.upper())
        for signal in SIGNALS:
            protocol = self.protocol_for(signal)
            if protocol != "http/json":
                raise OtelConfigError(
                    "OTEL protocol %r for %s is not supported: this "
                    "exporter is dependency-free and implements "
                    "http/json only (set "
                    "OTEL_EXPORTER_OTLP_PROTOCOL=http/json)"
                    % (protocol, signal))
            exporter = str(self.exporters.get(signal, "otlp")).lower()
            if exporter not in ("otlp", "none"):
                raise OtelConfigError(
                    "OTEL_%s_EXPORTER=%r is not supported: use otlp "
                    "or none" % (signal.upper(), exporter))
            if self.timeout_for(signal) <= 0:
                raise OtelConfigError("OTEL timeout must be positive")
        if self.batch_size < 1:
            raise OtelConfigError("STYX_OTEL_BATCH_SIZE must be >= 1")
        if self.max_retries < 0:
            raise OtelConfigError("STYX_OTEL_MAX_RETRIES must be >= 0")

    @property
    def configured(self) -> bool:
        return bool(self.endpoint or self.signal_endpoints)

    @property
    def enabled(self) -> bool:
        return self.configured and not self.sdk_disabled

    def protocol_for(self, signal: str) -> str:
        return str(self.signal_protocols.get(signal)
                   or self.protocol or "http/json").lower()

    def timeout_for(self, signal: str) -> float:
        return float(self.signal_timeouts.get(signal, self.timeout_s))

    def signal_enabled(self, signal: str) -> bool:
        # A signal with no resolvable endpoint (only another
        # signal's per-signal endpoint is configured) is off, so a
        # default export sends the configured signals and skips
        # the rest instead of failing.
        return (self.enabled
                and str(self.exporters.get(signal, "otlp")).lower()
                != "none"
                and bool(self.endpoint_for(signal)))

    def endpoint_for(self, signal: str) -> str:
        """Resolved collector URL for one signal, or '' if unset.

        A per-signal endpoint is used exactly as given; the generic
        endpoint gets the signal path appended (unless it already
        ends with it).
        """
        specific = self.signal_endpoints.get(signal, "")
        if specific:
            return specific
        if not self.endpoint:
            return ""
        base = self.endpoint.rstrip("/")
        path = _SIGNAL_PATHS[signal]
        if base.endswith(path):
            return base
        return base + path

    def headers_for(self, signal: str) -> dict:
        merged = {}
        for source in (self.headers, self.signal_headers.get(signal, {})):
            for key, value in source.items():
                for existing in list(merged):
                    if existing.lower() == key.lower():
                        del merged[existing]
                merged[key] = value
        return merged

    def warnings(self) -> list:
        notes = []
        if self.sdk_disabled:
            notes.append("OTEL_SDK_DISABLED is set: export is off")
        elif not self.configured:
            notes.append(
                "no endpoint configured: set "
                "OTEL_EXPORTER_OTLP_ENDPOINT to enable export")
        for signal in SIGNALS:
            url = self.endpoint_for(signal)
            if url.startswith("http://"):
                host = urllib.parse.urlsplit(url).hostname or ""
                if host not in ("localhost", "127.0.0.1", "::1"):
                    notes.append(
                        "%s endpoint is plaintext http to a "
                        "non-loopback host" % signal)
        if self.include_content:
            notes.append(
                "STYX_OTEL_INCLUDE_CONTENT is on: prompt, message, "
                "and tool content will be exported (secrets still "
                "redacted)")
        return notes

    def status(self) -> dict:
        """Operator-facing config summary; never contains secrets."""
        signals = {}
        for signal in SIGNALS:
            signals[signal] = {
                "enabled": self.signal_enabled(signal),
                "exporter": str(
                    self.exporters.get(signal, "otlp")).lower(),
                "endpoint": redact_url(self.endpoint_for(signal)),
                "protocol": self.protocol_for(signal),
                "timeout_s": self.timeout_for(signal),
                "headers": sorted(self.headers_for(signal)),
            }
        resource = {}
        for key, value in self.resource_attributes.items():
            resource[key] = ("[REDACTED]" if _is_sensitive_key(key)
                             else redact_text(str(value)))
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "sdk_disabled": self.sdk_disabled,
            "service_name": self.service_name,
            "resource_attributes": resource,
            "include_content": self.include_content,
            "batch_size": self.batch_size,
            "max_retries": self.max_retries,
            "signals": signals,
            "warnings": self.warnings(),
        }


# -- attribute encoding ------------------------------------------------

def _attr_value(value):
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_attr_value(v) for v in value]}}
    return {"stringValue": str(value)}


def _attributes(mapping: dict) -> list:
    return [{"key": key, "value": _attr_value(mapping[key])}
            for key in sorted(mapping)]


def _clean_string(value: str) -> str:
    text = redact_text(str(value))
    if len(text) > _MAX_ATTR_VALUE_CHARS:
        text = text[:_MAX_ATTR_VALUE_CHARS] + "...[truncated]"
    return text


def _content_fingerprint(value) -> tuple:
    if isinstance(value, str):
        raw = value
    else:
        raw = json.dumps(value, sort_keys=True, default=str)
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()
    return len(raw), digest[:16]


def safe_payload_attributes(payload: dict, include_content: bool) -> dict:
    """Flatten a payload into export-safe attributes.

    Sensitive keys are redacted wholesale, string values pass the
    audit redactor, content fields become length + hash unless
    content capture is on, and the attribute count is capped.
    """
    out = {}

    def put(key, value):
        if len(out) < _MAX_ATTRIBUTES:
            out[key] = value

    def redact_structure(value):
        # For complex values exported as JSON when content capture
        # is on: sensitive keys inside must not slip through just
        # because the audit patterns expect key=value text.
        if isinstance(value, dict):
            return {str(key): ("[REDACTED]"
                               if _is_sensitive_key(str(key))
                               else redact_structure(item))
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [redact_structure(item) for item in value]
        if isinstance(value, str):
            return redact_text(value)
        return value

    def walk(prefix, value, depth):
        if len(out) >= _MAX_ATTRIBUTES or depth > 4:
            return
        leaf = prefix.rsplit(".", 1)[-1].lower()
        # Sensitive and content checks come before dict recursion,
        # so arguments={...} or credentials={...} cannot leak
        # through their nested keys.
        if prefix != "styx.payload" and _is_sensitive_key(leaf):
            put(prefix, "[REDACTED]")
            return
        if prefix != "styx.payload" and leaf in _CONTENT_KEYS \
                and not include_content:
            if value is None or value == "" or value == [] \
                    or value == {}:
                return
            length, digest = _content_fingerprint(value)
            put(prefix + ".length", length)
            put(prefix + ".sha256", digest)
            return
        if isinstance(value, dict):
            for key in sorted(value, key=str):
                child = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(key))[:64]
                walk("%s.%s" % (prefix, child), value[key], depth + 1)
            return
        if value is None:
            return
        if isinstance(value, bool):
            put(prefix, value)
        elif isinstance(value, int):
            put(prefix, value)
        elif isinstance(value, float):
            if math.isfinite(value):
                put(prefix, value)
        elif isinstance(value, str):
            if value:
                put(prefix, _clean_string(value))
        elif isinstance(value, (list, tuple)):
            put(prefix + ".count", len(value))
            names = [str(item.get("name")) for item in value
                     if isinstance(item, dict) and item.get("name")]
            if names:
                put(prefix + ".names",
                    [_clean_string(name) for name in names[:16]])
            elif value and len(value) <= 16 and all(
                    isinstance(item, (str, int, float, bool))
                    for item in value):
                put(prefix, [
                    _clean_string(item) if isinstance(item, str) else item
                    for item in value])
            elif include_content and value:
                put(prefix, _clean_string(json.dumps(
                    redact_structure(value), sort_keys=True,
                    default=str)))

    if isinstance(payload, dict):
        walk("styx.payload", payload, 0)
    return out


# -- event normalisation ------------------------------------------------

def _time_ns(value, fallback_ns: int) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1e17:      # already nanoseconds
            return int(number)
        if number > 1e14:      # microseconds
            return int(number * 1e3)
        if number > 1e11:      # milliseconds
            return int(number * 1e6)
        return int(number * 1e9)
    if isinstance(value, str) and value:
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return fallback_ns
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1e9)
    return fallback_ns


def _normalise(events) -> list:
    normalised = []
    now_ns = time.time_ns()
    for raw in events or []:
        if not isinstance(raw, dict):
            continue
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            payload = {}
            if raw.get("payload_json"):
                try:
                    decoded = json.loads(raw["payload_json"])
                    if isinstance(decoded, dict):
                        payload = decoded
                except (TypeError, ValueError):
                    pass
        normalised.append({
            "seq": raw.get("seq"),
            "session_id": str(raw.get("session_id") or "unknown"),
            "event_id": str(raw.get("event_id") or ""),
            "type": str(raw.get("type") or raw.get("event_type")
                        or "event"),
            "created_at": raw.get("created_at"),
            "time_ns": _time_ns(raw.get("created_at"), now_ns),
            "payload": payload,
            "event_hash": str(raw.get("event_hash") or ""),
        })
    return normalised


def _group_sessions(events: list) -> dict:
    sessions = {}
    for event in events:
        sessions.setdefault(event["session_id"], []).append(event)
    return sessions


def _trace_id(session_id: str) -> str:
    digest = hashlib.sha256(
        ("styx-trace\0" + session_id).encode("utf-8")).hexdigest()[:32]
    return digest if int(digest, 16) else digest[:-1] + "1"


def _span_id(session_id: str, marker: str) -> str:
    digest = hashlib.sha256(
        ("styx-span\0%s\0%s" % (session_id, marker)).encode("utf-8")
    ).hexdigest()[:16]
    return digest if int(digest, 16) else digest[:-1] + "1"


def _event_marker(event: dict) -> str:
    return str(event["event_id"] or event["seq"] or event["time_ns"])


def _session_status(events: list) -> str:
    status = "running"
    for event in events:
        status = {
            "session_finished": "finished",
            "session_stopped": "stopped",
            "session_failed": "failed",
        }.get(event["type"], status)
    return status


def _resource(config: OtelConfig) -> dict:
    attrs = {}
    for key, value in config.resource_attributes.items():
        attrs[key] = ("[REDACTED]" if _is_sensitive_key(key)
                      else _clean_string(str(value)))
    attrs["service.name"] = config.service_name
    attrs.setdefault("service.version", __version__)
    attrs["telemetry.sdk.name"] = "styx-harness"
    attrs["telemetry.sdk.language"] = "python"
    attrs["telemetry.sdk.version"] = __version__
    return {"attributes": _attributes(attrs)}


def _scope() -> dict:
    return {"name": _SCOPE_NAME, "version": __version__}


# -- payload builders ----------------------------------------------------

def _spans(events: list, config: OtelConfig) -> list:
    spans = []
    for session_id, session_events in _group_sessions(events).items():
        trace_id = _trace_id(session_id)
        root_id = _span_id(session_id, "root")
        start = min(e["time_ns"] for e in session_events)
        end = max(e["time_ns"] for e in session_events)
        status = _session_status(session_events)
        root_status = {"finished": 1, "failed": 2}.get(status, 0)
        spans.append({
            "traceId": trace_id,
            "spanId": root_id,
            "name": "styx.session",
            "kind": 1,
            "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(max(end, start + 1_000_000)),
            "attributes": _attributes({
                "session.id": session_id,
                "styx.session.status": status,
                "styx.session.event_count": len(session_events),
            }),
            "status": {"code": root_status},
        })
        for index, event in enumerate(session_events):
            next_ns = (session_events[index + 1]["time_ns"]
                       if index + 1 < len(session_events)
                       else event["time_ns"] + 1_000_000)
            attrs = {
                "session.id": session_id,
                "styx.event.type": event["type"],
            }
            if event["seq"] is not None:
                attrs["styx.event.seq"] = int(event["seq"])
            if event["event_id"]:
                attrs["styx.event.id"] = event["event_id"]
            if event["event_hash"]:
                attrs["styx.event.hash"] = event["event_hash"]
            attrs.update(safe_payload_attributes(
                event["payload"], config.include_content))
            failed = (
                event["type"] in ("session_failed", "approval_denied")
                or bool(event["payload"].get("is_error"))
                or bool(event["payload"].get("error")))
            span = {
                "traceId": trace_id,
                "spanId": _span_id(session_id, _event_marker(event)),
                "parentSpanId": root_id,
                "name": "styx." + event["type"],
                "kind": 1,
                "startTimeUnixNano": str(event["time_ns"]),
                "endTimeUnixNano": str(
                    max(next_ns, event["time_ns"] + 1)),
                "attributes": _attributes(attrs),
                "status": {"code": 2 if failed else 0},
            }
            if failed:
                span["status"]["message"] = _clean_string(str(
                    event["payload"].get("error") or event["type"]))
            spans.append(span)
    return spans


def _trace_payload(spans: list, config: OtelConfig) -> dict:
    return {"resourceSpans": [{
        "resource": _resource(config),
        "scopeSpans": [{"scope": _scope(), "spans": spans}],
    }]}


def build_traces_payload(events, config: OtelConfig) -> dict:
    return _trace_payload(_spans(_normalise(events), config), config)


def _log_records(events: list, config: OtelConfig) -> list:
    records = []
    for event in events:
        if event["type"] == "session_failed" \
                or event["payload"].get("is_error") \
                or event["payload"].get("error"):
            severity, text = 17, "ERROR"
        elif event["type"] in ("approval_denied", "session_stopped"):
            severity, text = 13, "WARN"
        else:
            severity, text = 9, "INFO"
        attrs = {
            "session.id": event["session_id"],
            "styx.event.type": event["type"],
        }
        if event["seq"] is not None:
            attrs["styx.event.seq"] = int(event["seq"])
        if event["event_id"]:
            attrs["styx.event.id"] = event["event_id"]
        attrs.update(safe_payload_attributes(
            event["payload"], config.include_content))
        records.append({
            "timeUnixNano": str(event["time_ns"]),
            "observedTimeUnixNano": str(event["time_ns"]),
            "severityNumber": severity,
            "severityText": text,
            "body": {"stringValue": "styx." + event["type"]},
            "attributes": _attributes(attrs),
            "traceId": _trace_id(event["session_id"]),
            "spanId": _span_id(event["session_id"],
                               _event_marker(event)),
            "flags": 1,
        })
    return records


def _logs_payload(records: list, config: OtelConfig) -> dict:
    return {"resourceLogs": [{
        "resource": _resource(config),
        "scopeLogs": [{"scope": _scope(), "logRecords": records}],
    }]}


def build_logs_payload(events, config: OtelConfig) -> dict:
    return _logs_payload(_log_records(_normalise(events), config), config)


def _usage_fields(event: dict) -> dict:
    payload = event["payload"]
    nested = payload.get("usage")
    source = nested if isinstance(nested, dict) else payload
    fields = {}
    for key, value in source.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if key.endswith("_tokens") or key == "cost_usd":
            fields[key] = value
    if "cost_usd" not in fields \
            and isinstance(payload.get("cost_usd"), (int, float)) \
            and not isinstance(payload.get("cost_usd"), bool):
        fields["cost_usd"] = payload["cost_usd"]
    # Only usage-bearing events count; a stray *_tokens limit in
    # another payload is configuration, not consumption.
    if event["type"] not in ("usage", "assistant_message") \
            and not isinstance(nested, dict):
        return {}
    return fields


def build_metrics_payload(events, config: OtelConfig) -> dict:
    normalised = _normalise(events)
    return _metrics_payload(normalised, config)


def _metrics_payload(events: list, config: OtelConfig) -> dict:
    if not events:
        return {"resourceMetrics": [{
            "resource": _resource(config),
            "scopeMetrics": [{"scope": _scope(), "metrics": []}],
        }]}
    start_ns = min(e["time_ns"] for e in events)
    end_ns = max(e["time_ns"] for e in events)
    # (name, unit, description, kind) -> {attr tuple: value}
    series = {}

    def add(name, unit, description, kind, attrs, value):
        bucket = series.setdefault(
            (name, unit, description, kind), {})
        key = tuple(sorted(attrs.items()))
        bucket[key] = bucket.get(key, 0) + value

    sessions = _group_sessions(events)
    add("styx.sessions.total", "{session}",
        "Distinct sessions in the exported event window", "sum",
        {}, len(sessions))
    for event in events:
        add("styx.events.total", "{event}",
            "Events in the exported window by type", "sum",
            {"styx.event.type": event["type"]}, 1)
        for key, value in _usage_fields(event).items():
            if key == "cost_usd":
                add("styx.cost.usd", "USD",
                    "Reported model cost in the exported window",
                    "sum", {}, float(value))
            else:
                add("styx.usage." + key, "{token}",
                    "Reported token usage in the exported window",
                    "sum", {}, value)
        if event["type"] == "tool_result":
            outcome = ("error" if event["payload"].get("is_error")
                       or event["payload"].get("error") else "success")
            add("styx.tool.calls.total", "{call}",
                "Completed tool calls in the exported window", "sum",
                {"tool.name": _clean_string(str(
                    event["payload"].get("name") or "unknown")),
                 "styx.outcome": outcome}, 1)
        if event["type"] in ("approval_requested", "approval_resolved",
                             "approval_denied", "approval_approved"):
            if event["type"] == "approval_requested":
                outcome = "requested"
            elif event["type"] == "approval_denied":
                outcome = "denied"
            elif event["type"] == "approval_approved":
                outcome = "approved"
            else:
                approved = event["payload"].get("approved")
                outcome = ("approved" if approved is True else
                           "denied" if approved is False else "resolved")
            add("styx.approvals.total", "{approval}",
                "Approval events in the exported window", "sum",
                {"styx.outcome": outcome}, 1)
    for session_id, session_events in sessions.items():
        first = min(e["time_ns"] for e in session_events)
        last = max(e["time_ns"] for e in session_events)
        add("styx.session.duration", "s",
            "Session span covered by the exported window", "gauge",
            {"session.id": session_id,
             "styx.session.status": _session_status(session_events)},
            (last - first) / 1e9)

    metrics = []
    for (name, unit, description, kind), bucket in sorted(series.items()):
        points = []
        for attr_key in sorted(bucket, key=lambda item: str(item)):
            value = bucket[attr_key]
            point = {
                "attributes": _attributes(dict(attr_key)),
                "startTimeUnixNano": str(start_ns),
                "timeUnixNano": str(end_ns),
            }
            if isinstance(value, float):
                point["asDouble"] = value
            else:
                point["asInt"] = str(int(value))
            points.append(point)
        metric = {"name": name, "description": description,
                  "unit": unit}
        if kind == "sum":
            metric["sum"] = {
                "dataPoints": points,
                "aggregationTemporality": 2,
                "isMonotonic": True,
            }
        else:
            metric["gauge"] = {"dataPoints": points}
        metrics.append(metric)
    return {"resourceMetrics": [{
        "resource": _resource(config),
        "scopeMetrics": [{"scope": _scope(), "metrics": metrics}],
    }]}


def _metric_point_count(payload: dict) -> int:
    count = 0
    for resource in payload.get("resourceMetrics", []):
        for scope in resource.get("scopeMetrics", []):
            for metric in scope.get("metrics", []):
                for kind in ("sum", "gauge"):
                    count += len(metric.get(kind, {})
                                 .get("dataPoints", []))
    return count


def build_payloads(events, config: OtelConfig, signals=None) -> dict:
    """OTLP payload per signal, without sending anything."""
    selected = list(signals) if signals else list(SIGNALS)
    normalised = _normalise(events)
    payloads = {}
    for signal in selected:
        if signal == "traces":
            payloads[signal] = _trace_payload(
                _spans(normalised, config), config)
        elif signal == "metrics":
            payloads[signal] = _metrics_payload(normalised, config)
        elif signal == "logs":
            payloads[signal] = _logs_payload(
                _log_records(normalised, config), config)
        else:
            raise OtelConfigError("unknown signal %r" % (signal,))
    return payloads


# -- event store reading --------------------------------------------------

def read_events(source, session_id: str = "", after_seq: int = 0,
                limit: int = 0) -> list:
    """Read events from a DB path, an EventStore, or an iterable.

    A path is opened read-only: reading never creates the database
    or mutates the append-only log. Events come back oldest first;
    limit caps the window so --after-seq can page forward.
    """
    if hasattr(source, "list_events") and hasattr(source, "path"):
        if session_id:
            events = source.list_events(session_id, after_seq=after_seq)
            return events[:limit] if limit else events
        source = source.path
    if isinstance(source, (str, os.PathLike)):
        path = str(source)
        if not os.path.exists(path):
            raise FileNotFoundError("event store not found: %s" % path)
        uri = "file:%s?mode=ro" % urllib.parse.quote(
            os.path.abspath(path))
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        try:
            conn.row_factory = sqlite3.Row
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name = 'events'").fetchone()
            if table is None:
                raise ValueError(
                    "no events table in event store: %s" % path)
            sql = ("SELECT seq, session_id, event_id, type, created_at, "
                   "payload_json, prev_hash, event_hash FROM events "
                   "WHERE seq > ?")
            params = [int(after_seq)]
            if session_id:
                sql += " AND session_id = ?"
                params.append(session_id)
            sql += " ORDER BY seq ASC"
            if limit:
                sql += " LIMIT ?"
                params.append(int(limit))
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except ValueError:
                payload = {}
            events.append({
                "seq": row["seq"],
                "session_id": row["session_id"],
                "event_id": row["event_id"],
                "type": row["type"],
                "created_at": row["created_at"],
                "payload": payload if isinstance(payload, dict) else {},
                "prev_hash": row["prev_hash"],
                "event_hash": row["event_hash"],
            })
        return events
    events = [event for event in (source or [])
              if isinstance(event, dict)
              and (not session_id
                   or str(event.get("session_id")) == session_id)
              and int(event.get("seq") or 0) > int(after_seq)]
    return events[:limit] if limit else events


def event_store_stats(path) -> dict:
    """Read-only counts for `styx otel status`; creates nothing."""
    path = str(path)
    stats = {"path": path, "exists": os.path.exists(path),
             "events": 0, "sessions": 0, "last_seq": 0}
    if not stats["exists"]:
        return stats
    try:
        uri = "file:%s?mode=ro" % urllib.parse.quote(
            os.path.abspath(path))
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        try:
            row = conn.execute(
                "SELECT COUNT(*), COUNT(DISTINCT session_id), "
                "COALESCE(MAX(seq), 0) FROM events").fetchone()
        finally:
            conn.close()
        stats["events"], stats["sessions"], stats["last_seq"] = (
            int(row[0]), int(row[1]), int(row[2]))
    except (sqlite3.Error, TypeError, ValueError) as exc:
        stats["error"] = _clean_string(str(exc))
    return stats


# -- HTTP transport --------------------------------------------------------

def _partial_rejected(body: bytes) -> int:
    try:
        decoded = json.loads(body.decode("utf-8", "replace") or "{}")
    except ValueError:
        return 0
    partial = decoded.get("partialSuccess") if isinstance(decoded, dict) \
        else None
    if not isinstance(partial, dict):
        return 0
    rejected = 0
    for key, value in partial.items():
        if key.startswith("rejected"):
            try:
                rejected += int(value)
            except (TypeError, ValueError):
                pass
    return rejected


def _post_json(url, payload, headers, timeout_s, max_retries,
               opener=None, sleep=None) -> dict:
    opener = opener or urllib.request.urlopen
    sleep = sleep or time.sleep
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request_headers = {"Content-Type": "application/json",
                       "User-Agent": "styx-harness/%s" % __version__}
    request_headers.update(headers)
    attempts = 0
    while True:
        attempts += 1
        request = urllib.request.Request(
            url, data=body, headers=request_headers, method="POST")
        try:
            with opener(request, timeout=timeout_s) as response:
                status = int(getattr(response, "status", 200) or 200)
                response_body = response.read() or b""
            return {"status": status, "attempts": attempts,
                    "rejected": _partial_rejected(response_body)}
        except urllib.error.HTTPError as exc:
            try:
                response_body = exc.read() or b""
            except Exception:
                response_body = b""
            if exc.code in _RETRYABLE_STATUS \
                    and attempts <= max_retries:
                delay = 0.5 * (2 ** (attempts - 1))
                retry_after = (exc.headers or {}).get("Retry-After") \
                    if hasattr(exc, "headers") else None
                try:
                    delay = min(float(retry_after), 30.0)
                except (TypeError, ValueError):
                    pass
                sleep(max(delay, 0.0))
                continue
            raise OtelExportError(
                "collector returned HTTP %d for %s: %s"
                % (exc.code, redact_url(url),
                   _clean_string(response_body.decode(
                       "utf-8", "replace"))[:300]),
                status=exc.code)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            if attempts <= max_retries:
                sleep(0.5 * (2 ** (attempts - 1)))
                continue
            raise OtelExportError(
                "cannot reach collector at %s: %s"
                % (redact_url(url), _clean_string(str(exc))))


def _selected_signals(config: OtelConfig, signals) -> list:
    if signals:
        selected = []
        for signal in signals:
            if signal not in SIGNALS:
                raise OtelConfigError("unknown signal %r" % (signal,))
            if signal not in selected:
                selected.append(signal)
        for signal in selected:
            if str(config.exporters.get(signal, "otlp")).lower() \
                    == "none":
                raise OtelConfigError(
                    "%s exporter is disabled (OTEL_%s_EXPORTER=none)"
                    % (signal, signal.upper()))
        return selected
    return [signal for signal in SIGNALS if config.signal_enabled(signal)]


def export_events(events, config: OtelConfig, signals=None,
                  opener=None, sleep=None) -> dict:
    """Send events to the configured collector; returns a summary."""
    config.validate()
    if config.sdk_disabled:
        raise OtelConfigError(
            "OTEL_SDK_DISABLED is set: export is off")
    if not config.configured:
        raise OtelConfigError(
            "no OTEL endpoint configured: set "
            "OTEL_EXPORTER_OTLP_ENDPOINT (e.g. http://localhost:4318)")
    selected = _selected_signals(config, signals)
    normalised = _normalise(events)
    result = {
        "ok": True,
        "events": len(normalised),
        "sessions": len(_group_sessions(normalised)),
        "signals": {},
        "skipped": [signal for signal in SIGNALS
                    if signal not in selected],
    }
    if not normalised:
        result["skipped"] = list(SIGNALS)
        return result
    if not selected:
        raise OtelConfigError(
            "all OTEL exporters are disabled "
            "(OTEL_TRACES_EXPORTER / OTEL_METRICS_EXPORTER / "
            "OTEL_LOGS_EXPORTER=none)")
    for signal in selected:
        url = config.endpoint_for(signal)
        if not url:
            raise OtelConfigError(
                "no endpoint for %s: set OTEL_EXPORTER_OTLP_ENDPOINT "
                "or OTEL_EXPORTER_OTLP_%s_ENDPOINT"
                % (signal, signal.upper()))
        if signal == "traces":
            items = _spans(normalised, config)
            chunks = [_trace_payload(items[i:i + config.batch_size],
                                     config)
                      for i in range(0, len(items), config.batch_size)]
            item_count = len(items)
        elif signal == "logs":
            items = _log_records(normalised, config)
            chunks = [_logs_payload(items[i:i + config.batch_size],
                                    config)
                      for i in range(0, len(items), config.batch_size)]
            item_count = len(items)
        else:
            payload = _metrics_payload(normalised, config)
            chunks = [payload]
            item_count = _metric_point_count(payload)
        summary = {"endpoint": redact_url(url), "items": item_count,
                   "requests": 0, "attempts": 0, "status_codes": [],
                   "rejected": 0}
        for chunk in chunks:
            sent = _post_json(
                url, chunk, config.headers_for(signal),
                config.timeout_for(signal), config.max_retries,
                opener=opener, sleep=sleep)
            summary["requests"] += 1
            summary["attempts"] += sent["attempts"]
            summary["status_codes"].append(sent["status"])
            summary["rejected"] += sent["rejected"]
        if summary["rejected"]:
            result["ok"] = False
        result["signals"][signal] = summary
    return result


def export_from_store(source, config: OtelConfig, session_id: str = "",
                      after_seq: int = 0, limit: int = 0,
                      signals=None, opener=None, sleep=None) -> dict:
    events = read_events(source, session_id=session_id,
                         after_seq=after_seq, limit=limit)
    return export_events(events, config, signals=signals,
                         opener=opener, sleep=sleep)


def send_test(config: OtelConfig, signals=None, opener=None,
              sleep=None) -> dict:
    """Send one clearly-labelled synthetic event through every
    enabled signal, proving endpoint, headers, and collector."""
    now = datetime.now(timezone.utc).isoformat()
    event = {
        "seq": 0,
        "session_id": "styx-otel-test",
        "event_id": "styx-otel-test-%d" % time.time_ns(),
        "type": "otel_test",
        "created_at": now,
        "payload": {"test": True, "source": "styx otel test"},
    }
    result = export_events([event], config, signals=signals,
                           opener=opener, sleep=sleep)
    result["test"] = True
    return result
