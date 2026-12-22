"""Deterministic mock provider for offline testing and demos.

The mock replays a fixed script, in order, then finishes. Script
entries may be legacy action dicts ({"type": "terminal", ...}),
native turn dicts ({"text": ..., "tool_calls": [...], "usage": {...}})
or AssistantTurn objects. Legacy actions are converted to native tool
calls by complete(); next_action() keeps returning legacy dicts.

It makes no model call, costs nothing, and needs no credentials. A
demo script is built in for the documented demo task, and callers can
pass any other script explicitly.
"""
from __future__ import annotations

import copy
import threading

from styx_harness.models.base import (
    AssistantTurn,
    ModelProvider,
    ToolCall,
    Usage,
    parse_arguments,
    usage_from_mapping,
)

DEMO_SCRIPT = [
    {"type": "terminal", "command": "printf 'Hello from Styx\\n' > hello.txt"},
    {"type": "terminal", "command": "ls -1"},
    {"type": "terminal", "command": "cat hello.txt"},
    {"type": "finish", "summary": "Created hello.txt, listed the workspace, and verified its contents."},
]


class MockProvider(ModelProvider):
    name = "mock"

    def __init__(self, actions=None, effort: str = ""):
        # Recorded for parity with the live providers (/effort
        # retunes it in place); the mock makes no model call, so
        # effort changes nothing it returns.
        from styx_harness.config import normalize_effort

        self.effort = normalize_effort(effort) or ""
        self.actions = list(actions) if actions is not None else list(DEMO_SCRIPT)
        self.index = 0
        self._call_counter = 0
        # Parallel subagents may share one mock script; taking the
        # next entry must be atomic.
        self._lock = threading.Lock()

    def _next_id(self) -> str:
        with self._lock:
            self._call_counter += 1
            return "call_%d" % self._call_counter

    def _take(self):
        with self._lock:
            if self.index < len(self.actions):
                entry = self.actions[self.index]
                self.index += 1
                return entry
            return None

    def complete(self, messages, tools=None, on_text_delta=None) -> AssistantTurn:
        entry = self._take()
        if entry is None:
            turn = AssistantTurn(
                text="Mock script complete.",
                finish_reason="stop",
                model="mock",
            )
        elif isinstance(entry, AssistantTurn):
            turn = copy.deepcopy(entry)
            for call in turn.tool_calls:
                if not call.id:
                    call.id = self._next_id()
            if not turn.model:
                turn.model = "mock"
            if not turn.finish_reason:
                turn.finish_reason = "tool_calls" if turn.tool_calls else "stop"
        elif isinstance(entry, dict) and "type" in entry:
            turn = self._legacy_to_turn(entry)
        elif isinstance(entry, dict):
            turn = self._native_to_turn(entry)
        else:
            turn = AssistantTurn(
                text=str(entry), finish_reason="stop", model="mock"
            )
        if on_text_delta is not None and turn.text:
            on_text_delta(turn.text)
        return turn

    def _legacy_to_turn(self, action: dict) -> AssistantTurn:
        kind = action.get("type", "")
        if kind == "finish":
            return AssistantTurn(
                text=str(action.get("summary", "")),
                finish_reason="stop",
                model="mock",
                raw={"legacy_action": dict(action)},
            )
        if kind == "terminal":
            name, arguments = "bash", {"command": action.get("command", "")}
        elif kind == "read_file":
            name, arguments = "read", {"path": action.get("path", "")}
        elif kind == "write_file":
            name = "write"
            arguments = {
                "path": action.get("path", ""),
                "content": action.get("content", ""),
            }
        elif kind == "list_files":
            name = "glob"
            arguments = {
                "pattern": "**/*",
                "path": action.get("subdir") or action.get("path") or ".",
            }
        elif kind == "search_files":
            name, arguments = "grep", {"pattern": action.get("query", "")}
        else:
            # ask_user, remember and anything unknown keep their exact
            # name so the runtime can handle or fail them visibly.
            name = str(kind)
            arguments = {k: v for k, v in action.items() if k != "type"}
        return AssistantTurn(
            tool_calls=[ToolCall(id=self._next_id(), name=name, arguments=arguments)],
            finish_reason="tool_calls",
            model="mock",
            raw={"legacy_action": dict(action)},
        )

    def _native_to_turn(self, entry: dict) -> AssistantTurn:
        calls = []
        for item in entry.get("tool_calls") or []:
            if isinstance(item, ToolCall):
                call = copy.deepcopy(item)
                if not call.id:
                    call.id = self._next_id()
                calls.append(call)
                continue
            if not isinstance(item, dict):
                continue
            function = item.get("function") if isinstance(item.get("function"), dict) else {}
            name = item.get("name") or function.get("name") or ""
            raw_args = item.get("arguments", function.get("arguments", {}))
            arguments, raw_arguments = parse_arguments(raw_args)
            calls.append(
                ToolCall(
                    id=item.get("id") or self._next_id(),
                    name=str(name),
                    arguments=arguments,
                    raw_arguments=raw_arguments,
                )
            )
        usage_data = entry.get("usage")
        if isinstance(usage_data, Usage):
            usage = copy.deepcopy(usage_data)
        elif isinstance(usage_data, dict):
            usage = usage_from_mapping(usage_data)
        else:
            usage = Usage()
        text = entry.get("text", entry.get("content", "")) or ""
        finish_reason = entry.get("finish_reason") or (
            "tool_calls" if calls else "stop"
        )
        raw = entry.get("raw") if isinstance(entry.get("raw"), dict) else {}
        return AssistantTurn(
            text=str(text),
            tool_calls=calls,
            usage=usage,
            finish_reason=str(finish_reason),
            model=str(entry.get("model") or "mock"),
            raw=dict(raw),
        )

    def next_action(self, context: dict) -> dict:
        entry = self._take()
        if entry is None:
            return {"type": "finish", "summary": "Mock script complete."}
        if isinstance(entry, dict) and "type" in entry:
            return dict(entry)
        # Native entries are mapped back to one legacy action.
        if isinstance(entry, AssistantTurn):
            turn = entry
        elif isinstance(entry, dict):
            turn = self._native_to_turn(entry)
        else:
            return {"type": "finish", "summary": str(entry)}
        if turn.tool_calls:
            from styx_harness.models.base import LEGACY_ACTION_TYPES

            call = turn.tool_calls[0]
            action = {"type": LEGACY_ACTION_TYPES.get(call.name, call.name)}
            action.update(call.arguments)
            return action
        return {"type": "finish", "summary": turn.text}
