"""Tool registry: tools are registered by name, looked up by name.

The runtime never calls a tool by a free-form string from a model
without this lookup. An unknown tool name is a validation error, not
a shell fallback.
"""
from __future__ import annotations

from styx_harness.tools.base import Tool


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        if name not in self._tools:
            raise KeyError("unknown tool: %s" % name)
        return self._tools[name]

    def names(self) -> list[str]:
        return sorted(self._tools.keys())
