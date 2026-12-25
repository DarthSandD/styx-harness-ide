"""Typed desktop/runtime event protocol, version 1.

Every event has: version, id, timestamp, type, session_id, task_id,
and a structured payload. The frontend never infers task state from
raw terminal text; it renders these events. Duplicate protection is
by the monotonic id: the frontend polls with since=<last id> and the
server only returns events after that id.
"""
from __future__ import annotations

import itertools
import threading
from datetime import datetime, timezone

EVENT_TYPES = {
    "runtime.ready", "runtime.unavailable", "runtime.error",
    "workspace.opened", "workspace.closed", "workspace.changed",
    "session.started", "session.updated", "session.completed", "session.failed", "session.cancelled",
    "session.new", "session.rewound", "session.presence_warning",
    "agent.action_summary", "agent.message", "agent.waiting", "agent.error",
    "tool.proposed", "tool.started", "tool.output", "tool.completed", "tool.failed",
    "approval.requested", "approval.resolved",
    "command.started", "command.output", "command.completed", "command.failed",
    "file.created", "file.updated", "file.deleted", "file.renamed", "file.changed",
    "test.started", "test.completed",
    "memory.created", "memory.deleted",
    "task.started", "task.updated", "task.completed", "task.failed", "task.cancelled",
    "checkpoint.restored", "inbox.approve", "inbox.reject",
    "profile.switched", "model.switched",
    "team.peer", "team.updated",
    "hook.wake_steered", "hook.wake_started", "hook.wake_dropped",
    # Stage 59: transient provider failure, same turn retrying
    # after a backoff delay (attempt/max_attempts/delay_seconds).
    "provider.retry",
    # Stage 64 /goal loop lifecycle.
    "goal.set", "goal.continue", "goal.achieved", "goal.paused",
    "goal.cleared", "goal.resumed", "goal.needs_user",
    "goal.blocked", "goal.subgoal_added", "goal.subgoal_removed",
    "goal.updated",
}


class EventBus:
    def __init__(self):
        self._lock = threading.Lock()
        self._counter = itertools.count(1)
        self._events: list[dict] = []
        self._last_id = 0

    def emit(self, event_type: str, session_id: str = "", task_id: str = "", payload: dict | None = None) -> dict:
        if event_type not in EVENT_TYPES:
            raise ValueError("unknown event type: %s" % event_type)
        event = {
            "version": 1,
            "id": next(self._counter),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "type": event_type,
            "session_id": session_id,
            "task_id": task_id,
            "payload": payload or {},
            "redacted": True,
        }
        with self._lock:
            self._last_id = event["id"]
            self._events.append(event)
            # Keep the in-memory stream bounded; sessions and audit logs
            # are the durable record, not this queue.
            if len(self._events) > 2000:
                self._events = self._events[-2000:]
        return event

    def cursor(self) -> int:
        """Id of the newest event (0 when none).

        A renderer that has just replayed a stored session, or
        just loaded, adopts this cursor so the poll stream does
        not re-render history it already shows.
        """
        with self._lock:
            return self._last_id

    def after(self, last_id: int) -> list[dict]:
        with self._lock:
            return [e for e in self._events if e["id"] > last_id]

    def all_events(self) -> list[dict]:
        with self._lock:
            return list(self._events)
