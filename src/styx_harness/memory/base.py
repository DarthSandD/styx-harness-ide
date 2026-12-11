"""Memory interface. Persistent memory is separate from session context.

Session context is the current task history. Persistent memory is
small, inspectable, deletable, and never treated as unquestionably
correct: current workspace evidence wins over a remembered note.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class MemoryEntry:
    id: str
    kind: str
    text: str
    source: str
    created_at: str


class MemoryStore:
    def add(self, kind: str, text: str, source: str) -> MemoryEntry:
        raise NotImplementedError

    def list_entries(self, kind: str = "") -> list[MemoryEntry]:
        raise NotImplementedError

    def delete(self, entry_id: str) -> bool:
        raise NotImplementedError
