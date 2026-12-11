"""JSON memory store. Secrets are refused, not stored and redacted later.

If the text looks like it contains a credential pattern, the store
raises instead of saving it. Redaction in logs is a second layer, not
the first: memory must not become a credential vault.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone

from styx_harness.logging.audit import redact_text
from styx_harness.memory.base import MemoryEntry, MemoryStore

_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,})")


class JsonMemoryStore(MemoryStore):
    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as handle:
                json.dump([], handle)

    def _read(self) -> list[dict]:
        with open(self.path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []

    def _write(self, entries: list[dict]) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def add(self, kind: str, text: str, source: str) -> MemoryEntry:
        if _SECRET_RE.search(text):
            raise ValueError("refusing to store text that looks like a credential")
        entry = MemoryEntry(
            id=uuid.uuid4().hex[:12],
            kind=kind,
            text=redact_text(text),
            source=source,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        entries = self._read()
        entries.append(entry.__dict__)
        self._write(entries)
        return entry

    def list_entries(self, kind: str = "") -> list[MemoryEntry]:
        out = []
        for item in self._read():
            if kind and item.get("kind") != kind:
                continue
            out.append(MemoryEntry(**item))
        return out

    def delete(self, entry_id: str) -> bool:
        entries = self._read()
        kept = [e for e in entries if e.get("id") != entry_id]
        if len(kept) == len(entries):
            return False
        self._write(kept)
        return True
