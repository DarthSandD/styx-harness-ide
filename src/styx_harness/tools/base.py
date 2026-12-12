"""Tool interfaces. A tool is a named, validated, auditable action.

Tools never run unchecked: the agent runtime validates the action
against the tool schema, the policy engine classifies it, and the
approval manager may require a human decision before execution.

Stage 0 adds a typed ToolDefinition so the native tool-calling loop
can advertise OpenAI-style function schemas and reason about tool
class, risk, timeout, output cap, and parallel safety without
hard-coding those facts in the runtime. The legacy validate/execute
surface is preserved unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ToolResult:
    ok: bool
    data: dict = field(default_factory=dict)
    error: str = ""
    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "data": self.data,
            "error": self.error,
            "metadata": self.metadata,
        }


@dataclass
class ToolDefinition:
    """Static description of one tool, shared by runtime and policy."""

    name: str
    description: str = ""
    input_schema: dict = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    tool_class: str = "read"
    risk_level: str = "low"
    timeout_seconds: float = 30.0
    output_cap: int = 20000
    parallel_safe: bool = False
    # Read-only in plan mode (no workspace or external mutation).
    plan_mode_safe: bool = False
    # May be inherited by a subagent, still under the parent
    # permission rules and approval gate (Stage 3 delegation).
    subagent_inheritable: bool = True

    def openai_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "tool_class": self.tool_class,
            "risk_level": self.risk_level,
            "timeout_seconds": self.timeout_seconds,
            "output_cap": self.output_cap,
            "parallel_safe": self.parallel_safe,
            "plan_mode_safe": self.plan_mode_safe,
            "subagent_inheritable": self.subagent_inheritable,
        }


class Tool:
    name: str = ""
    description: str = ""
    definition: ToolDefinition | None = None

    def schema(self) -> dict:
        """Return the OpenAI-style function schema for this tool."""
        if self.definition is not None:
            return self.definition.openai_schema()
        return ToolDefinition(
            name=self.name,
            description=self.description,
        ).openai_schema()

    def validate(self, args: dict) -> None:
        raise NotImplementedError

    def execute(self, args: dict) -> ToolResult:
        raise NotImplementedError
