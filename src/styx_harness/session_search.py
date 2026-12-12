"""Session search over the append-only event store (Stage 4).

Keyword search over sessions, messages, and tool calls with no LLM
calls. The index is SQLite FTS5 in the same database file as the
event log (a derived index: it can be dropped and rebuilt from the
events at any time, and syncing it never touches the append-only
events table). When the local SQLite build has no FTS5, search
falls back to LIKE matching over the stored payloads and every
result is labelled with the fallback engine so nobody mistakes it
for ranked full-text search.

Modes, following the Hermes session-search shape:

  discovery  keyword matches across all sessions, ranked, with
             session id, timestamp, and a redacted snippet
  scroll     events surrounding one match (by seq or event id)
  read       one whole session as ordered events
  browse     recent sessions with task, status, and event count

Snippets pass through secret redaction. Event payloads were
already redacted before storage; redacting again here is defence
in depth for rows written by older versions.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3

from styx_harness.logging.audit import redact_text

# Payload keys worth indexing, in priority order. Anything else is
# flattened generically so new event types stay searchable.
_TEXT_KEYS = ("task", "text", "content", "summary", "final_text",
              "name", "error", "command", "query", "url", "path",
              "objective", "question", "answer", "result", "output")

MAX_SNIPPET_CHARS = 240


def fts5_available(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS temp._styx_fts5_probe "
            "USING fts5(x)")
        conn.execute("DROP TABLE IF EXISTS temp._styx_fts5_probe")
        return True
    except sqlite3.Error:
        return False


def _flatten(value, out: list, depth: int = 0) -> None:
    if depth > 4:
        return
    if isinstance(value, str):
        if value.strip() and value not in out:
            out.append(value)
    elif isinstance(value, dict):
        for key in _TEXT_KEYS:
            if key in value:
                _flatten(value[key], out, depth + 1)
        for key, item in value.items():
            if key not in _TEXT_KEYS:
                _flatten(item, out, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _flatten(item, out, depth + 1)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        out.append(str(value))


def event_search_text(event_type: str, payload) -> str:
    parts: list[str] = [event_type]
    _flatten(payload if isinstance(payload, dict) else {}, parts)
    return redact_text("\n".join(parts))


def _snippet(body: str, terms: list[str]) -> str:
    text = redact_text(" ".join((body or "").split()))
    lowered = text.lower()
    best = -1
    for term in terms:
        pos = lowered.find(term.lower())
        if pos >= 0 and (best < 0 or pos < best):
            best = pos
    if best < 0:
        return text[:MAX_SNIPPET_CHARS]
    start = max(0, best - 80)
    end = min(len(text), best + MAX_SNIPPET_CHARS - 80)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return prefix + text[start:end] + suffix


def _query_terms(query: str) -> list[str]:
    return [term for term in re.findall(r"[A-Za-z0-9_./-]+", query or "")
            if term]


class SessionSearch:
    """FTS5 (or labelled LIKE fallback) search over events.sqlite3."""

    def __init__(self, db_path, force_like: bool = False):
        self.db_path = str(db_path)
        directory = os.path.dirname(os.path.abspath(self.db_path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self.fts5 = (not force_like) and fts5_available(self._conn)
        self.engine = "fts5" if self.fts5 else "like-fallback"
        if self.fts5:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING "
                "fts5(session_id, event_id, type, created_at, body, "
                "seq UNINDEXED)")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS search_index_meta "
                "(key TEXT PRIMARY KEY, value TEXT)")
            self._conn.commit()

    # -- index sync ---------------------------------------------------

    def _events_table_exists(self) -> bool:
        row = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='events'").fetchone()
        return row is not None

    def sync_index(self) -> int:
        """Index events newer than the last indexed seq. Returns count."""
        if not self.fts5 or not self._events_table_exists():
            return 0
        row = self._conn.execute(
            "SELECT value FROM search_index_meta WHERE key='last_seq'"
        ).fetchone()
        last_seq = int(row["value"]) if row else 0
        rows = self._conn.execute(
            "SELECT seq, session_id, event_id, type, created_at, "
            "payload_json FROM events WHERE seq > ? ORDER BY seq ASC",
            (last_seq,)).fetchall()
        for item in rows:
            try:
                payload = json.loads(item["payload_json"] or "{}")
            except ValueError:
                payload = {}
            self._conn.execute(
                "INSERT INTO events_fts (session_id, event_id, type, "
                "created_at, body, seq) VALUES (?, ?, ?, ?, ?, ?)",
                (item["session_id"], item["event_id"], item["type"],
                 item["created_at"],
                 event_search_text(item["type"], payload), item["seq"]))
            last_seq = item["seq"]
        if rows:
            self._conn.execute(
                "INSERT INTO search_index_meta (key, value) VALUES "
                "('last_seq', ?) ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value", (str(last_seq),))
            self._conn.commit()
        return len(rows)

    def rebuild_index(self) -> int:
        if not self.fts5:
            return 0
        self._conn.execute("DELETE FROM events_fts")
        self._conn.execute(
            "DELETE FROM search_index_meta WHERE key='last_seq'")
        self._conn.commit()
        return self.sync_index()

    # -- modes ----------------------------------------------------------

    def discovery(self, query: str, limit: int = 20,
                  session_id: str = "") -> dict:
        """Keyword matches across sessions, best first."""
        terms = _query_terms(query)
        if not terms:
            raise ValueError("search query has no searchable terms")
        limit = max(1, min(int(limit or 20), 200))
        if not self._events_table_exists():
            return {"engine": self.engine, "query": query, "matches": []}
        if self.fts5:
            self.sync_index()
            match_expr = " AND ".join(
                '"%s"' % term.replace('"', '""') for term in terms)
            sql = ("SELECT session_id, event_id, type, created_at, seq, "
                   "body, bm25(events_fts) AS rank FROM events_fts "
                   "WHERE events_fts MATCH ?")
            params: list = [match_expr]
            if session_id:
                sql += " AND session_id = ?"
                params.append(session_id)
            sql += " ORDER BY rank ASC, seq DESC LIMIT ?"
            params.append(limit)
            try:
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.Error:
                rows = []
            matches = [{
                "session_id": row["session_id"],
                "event_id": row["event_id"],
                "seq": row["seq"],
                "type": row["type"],
                "created_at": row["created_at"],
                "snippet": _snippet(row["body"], terms),
                "rank": row["rank"],
            } for row in rows]
        else:
            # Honest fallback: substring LIKE over stored payloads,
            # newest first, no ranking. Labelled in every result.
            clauses = []
            params = []
            for term in terms:
                clauses.append("payload_json LIKE ? ESCAPE '\\'")
                params.append("%" + term.replace("\\", "\\\\")
                              .replace("%", "\\%").replace("_", "\\_") + "%")
            sql = ("SELECT seq, session_id, event_id, type, created_at, "
                   "payload_json FROM events WHERE " + " AND ".join(clauses))
            if session_id:
                sql += " AND session_id = ?"
                params.append(session_id)
            sql += " ORDER BY seq DESC LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            matches = []
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except ValueError:
                    payload = {}
                body = event_search_text(row["type"], payload)
                matches.append({
                    "session_id": row["session_id"],
                    "event_id": row["event_id"],
                    "seq": row["seq"],
                    "type": row["type"],
                    "created_at": row["created_at"],
                    "snippet": _snippet(body, terms),
                    "rank": None,
                })
        return {"engine": self.engine, "query": query, "matches": matches}

    def _event_rows(self, session_id: str) -> list[dict]:
        if not self._events_table_exists():
            return []
        rows = self._conn.execute(
            "SELECT seq, session_id, event_id, type, created_at, "
            "payload_json, event_hash FROM events WHERE session_id = ? "
            "ORDER BY seq ASC", (session_id,)).fetchall()
        out = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except ValueError:
                payload = {}
            out.append({
                "seq": row["seq"],
                "session_id": row["session_id"],
                "event_id": row["event_id"],
                "type": row["type"],
                "created_at": row["created_at"],
                "payload": payload,
                "event_hash": row["event_hash"],
                "snippet": _snippet(
                    event_search_text(row["type"], payload), []),
            })
        return out

    def scroll(self, session_id: str, around_seq: int = 0,
               around_event_id: str = "", before: int = 3,
               after: int = 3) -> dict:
        """Events surrounding one match inside its session."""
        events = self._event_rows(session_id)
        if not events:
            raise ValueError("no events for session %r" % session_id)
        index = None
        for position, event in enumerate(events):
            if around_event_id and event["event_id"] == around_event_id:
                index = position
                break
            if around_seq and event["seq"] == int(around_seq):
                index = position
                break
        if index is None:
            raise ValueError(
                "no event with seq %r or id %r in session %s"
                % (around_seq, around_event_id, session_id))
        start = max(0, index - max(0, int(before)))
        end = min(len(events), index + max(0, int(after)) + 1)
        return {"engine": self.engine, "session_id": session_id,
                "center_seq": events[index]["seq"],
                "events": events[start:end]}

    def read(self, session_id: str, limit: int = 200) -> dict:
        """One whole session as ordered events (capped)."""
        events = self._event_rows(session_id)
        if not events:
            raise ValueError("no events for session %r" % session_id)
        limit = max(1, min(int(limit or 200), 2000))
        return {"engine": self.engine, "session_id": session_id,
                "event_count": len(events),
                "truncated": len(events) > limit,
                "events": events[:limit]}

    def browse(self, limit: int = 20) -> dict:
        """Recent sessions with task, status, and event count."""
        if not self._events_table_exists():
            return {"engine": self.engine, "sessions": []}
        limit = max(1, min(int(limit or 20), 200))
        rows = self._conn.execute(
            "SELECT session_id, COUNT(*) AS n, MIN(created_at) AS "
            "started, MAX(created_at) AS last_at, MAX(seq) AS last_seq "
            "FROM events GROUP BY session_id ORDER BY last_seq DESC "
            "LIMIT ?", (limit,)).fetchall()
        sessions = []
        for row in rows:
            events = self._event_rows(row["session_id"])
            task = ""
            status = "running"
            for event in events:
                payload = event["payload"]
                if event["type"] == "session_started":
                    task = str(payload.get("task") or task)
                if event["type"] in ("session_finished",
                                     "session_stopped",
                                     "session_failed"):
                    status = str(payload.get("status") or status)
            sessions.append({
                "session_id": row["session_id"],
                "task": redact_text(task)[:200],
                "status": status,
                "event_count": row["n"],
                "started_at": row["started"],
                "last_at": row["last_at"],
            })
        return {"engine": self.engine, "sessions": sessions}

    def session_ids(self) -> list[str]:
        if not self._events_table_exists():
            return []
        rows = self._conn.execute(
            "SELECT session_id, MIN(seq) AS first_seq FROM events "
            "GROUP BY session_id ORDER BY first_seq ASC").fetchall()
        return [row["session_id"] for row in rows]

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def render_search_result(result: dict) -> str:
    """Plain text rendering shared by CLI, REPL, and the model tool."""
    engine = result.get("engine", "?")
    label = ("FTS5" if engine == "fts5"
             else "LIKE fallback (this SQLite build has no FTS5; "
                  "results are unranked substring matches)")
    lines = ["Session search engine: %s" % label]
    if "matches" in result:
        matches = result["matches"]
        lines.append("Query: %s (%d match(es))"
                     % (result.get("query", ""), len(matches)))
        for match in matches:
            lines.append("- %s seq %s %s %s" % (
                match["session_id"], match["seq"], match["created_at"],
                match["type"]))
            lines.append("  %s" % match["snippet"])
        if not matches:
            lines.append("No matches.")
    elif "sessions" in result:
        for item in result["sessions"]:
            lines.append("- %s %s %d events, started %s: %s" % (
                item["session_id"], item["status"], item["event_count"],
                item["started_at"], item["task"]))
        if not result["sessions"]:
            lines.append("No sessions recorded yet.")
    elif "events" in result:
        lines.append("Session %s (%d event(s)%s)" % (
            result["session_id"], len(result["events"]),
            ", truncated" if result.get("truncated") else ""))
        for event in result["events"]:
            marker = ">" if event["seq"] == result.get("center_seq") else " "
            lines.append("%s seq %s %s %s" % (
                marker, event["seq"], event["created_at"], event["type"]))
            lines.append("  %s" % event["snippet"])
    return "\n".join(lines)
