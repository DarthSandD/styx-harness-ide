"""Model provider interface.

The runtime talks only to this interface. Swapping a provider means
implementing next_action() and returning a validated action dict. It
never means rewriting the terminal tool, policy engine, session store,
or audit logger.

Action schema, validated by the runtime:
  {"type": "terminal", "command": str}
  {"type": "finish", "summary": str}
  {"type": "ask_user", "question": str}
  {"type": "remember", "kind": str, "text": str}
"""
from __future__ import annotations


class ModelProvider:
    name: str = ""

    def next_action(self, context: dict) -> dict:
        raise NotImplementedError
