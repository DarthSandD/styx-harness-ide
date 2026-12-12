"""Audit logging with secret redaction.

Every event is one JSON line. The logger never writes a raw secret:
all string values pass through redact() first. This is a defence in
depth, not a guarantee: callers must still avoid logging secrets, and
SECURITY.md says so plainly.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    # Telegram bot tokens: numeric bot id, colon, secret part.
    re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{30,}\b"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?i)(bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)[^\s\"',;]+"),
    re.compile(r"(?i)(password\s*[:=]\s*)[^\s\"',;]+"),
    re.compile(r"(?i)(token\s*[:=]\s*)[^\s\"',;]+"),
    re.compile(r"(?i)(secret\s*[:=]\s*)[^\s\"',;]+"),
]


def redact_text(text: str) -> str:
    if not isinstance(text, str):
        return text
    out = text
    for pattern in _PATTERNS:
        # Bearer-style patterns keep the label, hide the value.
        out = pattern.sub(lambda m: (m.group(1) + "[REDACTED]") if m.lastindex else "[REDACTED]", out)
    return out


def redact_value(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    return value


class AuditLogger:
    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)

    def log(self, event_type: str, session_id: str = "", **details) -> dict:
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event_type,
            "session_id": session_id,
            **redact_value(details),
        }
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True) + "\n")
        return event

    def read_all(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        events = []
        with open(self.path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    events.append(json.loads(line))
        return events
