"""Tool interfaces. A tool is a named, validated, auditable action.

Tools never run unchecked: the agent runtime validates the action
against the tool schema, the policy engine classifies it, and the
approval manager may require a human decision before execution.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolResult:
    ok: bool
    data: dict = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "data": self.data, "error": self.error}


class Tool:
    name: str = ""
    description: str = ""

    def validate(self, args: dict) -> None:
        raise NotImplementedError

    def execute(self, args: dict) -> ToolResult:
        raise NotImplementedError
