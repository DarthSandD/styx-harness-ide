"""SQLite append-only event store with a per-session hash chain.

Every session fact (start, messages, tool calls and results,
approvals, usage, finish) is one immutable row. UPDATE and DELETE
are blocked by triggers, payloads are secret-redacted before they
are stored, and each event hashes the previous event hash for its
session plus its own session, type, timestamp, and canonical JSON
payload. Replay is a pure projection of the stored rows: it
generates no timestamps and reads nothing outside the log, so the
same log always replays to the same dict.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from styx_harness.logging.audit import redact_value

GENESIS_HASH = "0" * 64


class _Result:
    """Materialised cursor result from a short-lived connection."""

    def __init__(self, rows, lastrowid=None):
        self._rows = rows
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class ShortLivedConnection:
    """One sqlite connection per statement, closed immediately.

    A long-lived connection keeps the database file locked on
    Windows, so temp directories and profile folders cannot be
    deleted while a store object exists. Opening per statement
    (with WAL and a busy timeout) keeps the file deletable and
    lets several processes share one database safely. Every
    statement commits before the connection closes.
    """

    def __init__(self, path):
        self.path = str(path)

    def _open(self):
        # isolation_level=None: autocommit, so transaction() below
        # controls BEGIN/COMMIT explicitly and single statements
        # still commit before the connection closes.
        conn = sqlite3.connect(self.path, timeout=30.0,
                               isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextlib.contextmanager
    def transaction(self, immediate: bool = False):
        """One short-lived connection holding a single transaction.

        Same lifetime rules as execute() (opened, used, closed),
        but a batch commits or rolls back as a unit instead of
        paying an open/commit/close per statement. immediate=True
        takes the write lock up front (BEGIN IMMEDIATE) so a
        read-check-write sequence inside cannot race another
        writer; keep Python work outside the block so the lock is
        held only for the statements themselves.
        """
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    def execute(self, sql, params=()):
        conn = self._open()
        try:
            cursor = conn.execute(sql, params)
            rows = cursor.fetchall()
            lastrowid = cursor.lastrowid
            conn.commit()
            return _Result(rows, lastrowid)
        finally:
            conn.close()

    def executescript(self, script):
        conn = self._open()
        try:
            conn.executescript(script)
            conn.commit()
        finally:
            conn.close()

    def commit(self):
        pass

    def close(self):
        pass

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    event_id TEXT UNIQUE,
    type TEXT,
    created_at TEXT,
    payload_json TEXT,
    prev_hash TEXT,
    event_hash TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_session_seq
    ON events (session_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_session_type
    ON events (session_id, type);
CREATE TRIGGER IF NOT EXISTS events_no_update
BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;
CREATE TRIGGER IF NOT EXISTS events_no_delete
BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;
"""


def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _event_hash(prev_hash: str, session_id: str, event_type: str,
                created_at: str, payload_json: str) -> str:
    material = "\n".join([prev_hash, session_id, event_type, created_at,
                          payload_json])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _row_to_dict(row) -> dict:
    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
    return {
        "seq": row["seq"],
        "session_id": row["session_id"],
        "event_id": row["event_id"],
        "type": row["type"],
        "event_type": row["type"],
        "created_at": row["created_at"],
        "payload": payload,
        "payload_json": row["payload_json"],
        "prev_hash": row["prev_hash"],
        "event_hash": row["event_hash"],
    }


class EventStore:
    def __init__(self, path):
        self.path = str(path)
        directory = os.path.dirname(os.path.abspath(self.path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = ShortLivedConnection(self.path)
        with self._lock:
            self._conn.executescript(_SCHEMA)

    def append(self, session_id: str, event_type: str, payload: dict,
               created_at: str | None = None,
               event_id: str | None = None) -> dict:
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("event_type must be a non-empty string")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        clean_payload = redact_value(payload)
        payload_json = _canonical_json(clean_payload)
        stamp = created_at or datetime.now(timezone.utc).isoformat()
        eid = event_id or uuid.uuid4().hex
        with self._lock:
            # SELECT prev_hash + INSERT must be one immediate
            # transaction on one connection. As separate
            # short-lived connections (the old code) two processes
            # appending to one session both read the same prev_hash
            # and forked the chain: reproduced with 4 processes
            # producing duplicate prev_hash values. BEGIN IMMEDIATE
            # takes the write lock before the read, so the read
            # always sees the last committed event.
            with self._conn.transaction(immediate=True) as conn:
                row = conn.execute(
                    "SELECT event_hash FROM events WHERE session_id = ? "
                    "ORDER BY seq DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
                prev_hash = row["event_hash"] if row else GENESIS_HASH
                digest = _event_hash(prev_hash, session_id, event_type,
                                     stamp, payload_json)
                cursor = conn.execute(
                    "INSERT INTO events (session_id, event_id, type, "
                    "created_at, payload_json, prev_hash, event_hash) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (session_id, eid, event_type, stamp, payload_json,
                     prev_hash, digest),
                )
                seq = cursor.lastrowid
                # Close explicitly: a live cursor can keep the
                # database file handle open past conn.close() on
                # Windows, which is exactly what the short-lived
                # connection design exists to avoid.
                cursor.close()
        return {
            "seq": seq,
            "session_id": session_id,
            "event_id": eid,
            "type": event_type,
            "event_type": event_type,
            "created_at": stamp,
            "payload": clean_payload,
            "payload_json": payload_json,
            "prev_hash": prev_hash,
            "event_hash": digest,
        }

    def list_events(self, session_id: str, after_seq: int = 0) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, session_id, event_id, type, created_at, "
                "payload_json, prev_hash, event_hash FROM events "
                "WHERE session_id = ? AND seq > ? ORDER BY seq ASC",
                (session_id, int(after_seq)),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    def verify_chain(self, session_id: str) -> bool:
        prev_hash = GENESIS_HASH
        for event in self.list_events(session_id):
            if event["prev_hash"] != prev_hash:
                return False
            expected = _event_hash(
                event["prev_hash"], event["session_id"], event["type"],
                event["created_at"], event["payload_json"],
            )
            if expected != event["event_hash"]:
                return False
            # Stored payload must be the canonical form that was hashed.
            if _canonical_json(event["payload"]) != event["payload_json"]:
                return False
            prev_hash = event["event_hash"]
        return True

    def replay(self, session_id: str) -> dict:
        events = self.list_events(session_id)
        messages: list[dict] = []
        tool_calls: list = []
        tool_results: list = []
        approvals: list = []
        compactions: list = []
        usage: dict = {}
        cost_usd = None
        final_text = ""
        status = "running" if events else "unknown"

        def add_usage(source: dict) -> None:
            nonlocal cost_usd
            nested = source.get("usage")
            fields = nested if isinstance(nested, dict) else source
            for key, value in fields.items():
                if key == "cost_usd":
                    continue
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, float)):
                    usage[key] = usage.get(key, 0) + value
            cost = source.get("cost_usd")
            if cost is None and isinstance(nested, dict):
                cost = nested.get("cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                cost_usd = (cost_usd or 0.0) + float(cost)

        for event in events:
            kind = event["type"]
            payload = event["payload"] if isinstance(event["payload"], dict) else {}
            if kind == "session_started":
                system_prompt = payload.get("system_prompt")
                if system_prompt:
                    messages.append({"role": "system", "content": system_prompt})
                system_extra = payload.get("system_extra")
                if system_extra:
                    messages.append({"role": "system",
                                     "content": system_extra})
                task = payload.get("task")
                if task:
                    messages.append({"role": "user", "content": task})
                status = "running"
            elif kind == "user_message":
                content = payload.get("content", payload.get("text", ""))
                messages.append({"role": "user", "content": content})
            elif kind == "assistant_message":
                text = payload.get("text", payload.get("content", ""))
                message = {"role": "assistant", "content": text}
                calls = payload.get("tool_calls") or []
                if calls:
                    message["tool_calls"] = calls
                    tool_calls.extend(calls)
                messages.append(message)
                if isinstance(payload.get("usage"), dict) \
                        or payload.get("cost_usd") is not None:
                    add_usage(payload)
            elif kind == "tool_result":
                content = payload.get("content", "")
                if not isinstance(content, str):
                    content = _canonical_json(content)
                messages.append({
                    "role": "tool",
                    "tool_call_id": payload.get("tool_call_id", ""),
                    "name": payload.get("name", ""),
                    "content": content,
                })
                tool_results.append(dict(payload))
            elif kind == "compaction":
                # The full pre-compaction transcript stays in the
                # log and in ``messages`` above; the compaction is
                # surfaced explicitly (with the summary text when
                # the event carries it) so replay consumers never
                # mistake the projection for what the model saw
                # after compaction, and the summary is recoverable
                # even if the session record was lost.
                entry = {"seq": event.get("seq")}
                for key in ("stage", "pruned_tool_results",
                            "compacted_messages", "tokens_before",
                            "tokens_after", "window_tokens",
                            "summary_source", "summary_model",
                            "summary_text"):
                    if payload.get(key) is not None:
                        entry[key] = payload[key]
                compactions.append(entry)
            elif kind in ("approval_requested", "approval_resolved",
                          "approval_denied", "approval_approved"):
                entry = {"type": kind}
                entry.update(payload)
                approvals.append(entry)
            elif kind == "usage":
                add_usage(payload)
            elif kind in ("session_finished", "session_stopped",
                          "session_failed"):
                status = {
                    "session_finished": "finished",
                    "session_stopped": "stopped",
                    "session_failed": "failed",
                }[kind]
                final_text = (
                    payload.get("final_text")
                    or payload.get("text")
                    or payload.get("result")
                    or payload.get("error")
                    or final_text
                )
            # Any other event type is preserved in the log and ignored
            # by this projection, which keeps replay forward compatible.

        return {
            "session_id": session_id,
            "event_count": len(events),
            "last_hash": events[-1]["event_hash"] if events else GENESIS_HASH,
            "messages": messages,
            "compactions": compactions,
            "compacted": bool(compactions),
            "tool_calls": tool_calls,
            "tool_results": tool_results,
            "approvals": approvals,
            "usage": usage,
            "cost_usd": cost_usd,
            "final_text": final_text,
            "status": status,
        }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "EventStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
