"""Deterministic mock provider for offline testing and demos.

The mock returns a fixed list of actions, in order, then a finish
action. Running the same script twice gives the same actions, which
is what makes the integration tests deterministic. It makes no model
call, costs nothing, and needs no credentials.

A demo script is built in for the documented demo task, and callers
can pass any other script explicitly.
"""
from __future__ import annotations

from styx_harness.models.base import ModelProvider

DEMO_SCRIPT = [
    {"type": "terminal", "command": "printf 'Hello from Styx\\n' > hello.txt"},
    {"type": "terminal", "command": "ls -1"},
    {"type": "terminal", "command": "cat hello.txt"},
    {"type": "finish", "summary": "Created hello.txt, listed the workspace, and verified its contents."},
]


class MockProvider(ModelProvider):
    name = "mock"

    def __init__(self, actions: list[dict] | None = None):
        self.actions = list(actions) if actions is not None else list(DEMO_SCRIPT)
        self.index = 0

    def next_action(self, context: dict) -> dict:
        if self.index < len(self.actions):
            action = dict(self.actions[self.index])
            self.index += 1
            return action
        return {"type": "finish", "summary": "Mock script complete."}
