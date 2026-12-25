"""Session manager: JSON persistence behind a replaceable interface.

A session holds the task, the iteration history, approved command
hashes, the terminal working directory, and the final status. History
entries are already redacted by the audit layer and by the terminal
tool before they reach here, so a session file should not contain a
secret. If a secret does reach a session, that is a bug, not a feature.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import uuid
from datetime import datetime, timezone


class SessionNotFoundError(FileNotFoundError):
    """No session file for this id; creating a new one is safe."""


class SessionCorruptError(ValueError):
    """A session file exists but cannot be read as a record.

    Distinct from not-found so callers never treat corruption as
    "start fresh" and overwrite the only copy (the reproduced
    make_runtime defect). Carries the path.
    """

    def __init__(self, path: str, reason: str = ""):
        self.path = path
        message = "session file is corrupt or unreadable: %s" % path
        if reason:
            message += " (%s)" % reason
        super().__init__(message)


def repair_messages(messages) -> tuple:
    """Make a crashed conversation resumable. Returns (messages, repairs).

    A crash mid tool-batch leaves an assistant message whose
    tool_calls have no tool results; providers reject that shape.
    Missing results are filled with an explicit interrupted
    observation (never a fake success), and orphan tool messages
    with no preceding call are dropped. The model is told to
    check state before repeating side effects.
    """
    if not isinstance(messages, list):
        return [], 0
    repaired = []
    repairs = 0
    index = 0
    while index < len(messages):
        message = messages[index]
        if not isinstance(message, dict):
            index += 1
            repairs += 1
            continue
        if message.get("role") == "tool":
            # Orphan: tool results are consumed with their
            # assistant message below, so one reaching here has
            # no call to answer.
            repairs += 1
            index += 1
            continue
        repaired.append(message)
        index += 1
        calls = message.get("tool_calls") or []
        if message.get("role") != "assistant" or not calls:
            continue
        call_ids = []
        for call in calls:
            if isinstance(call, dict) and call.get("id"):
                call_ids.append(str(call["id"]))
        answered = {}
        while index < len(messages) and isinstance(
                messages[index], dict) \
                and messages[index].get("role") == "tool":
            tool_message = messages[index]
            answered[str(tool_message.get("tool_call_id", ""))] = \
                tool_message
            index += 1
        for call_id in call_ids:
            if call_id in answered:
                repaired.append(answered.pop(call_id))
            else:
                repairs += 1
                repaired.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": (
                        '{"ok": false, "data": {}, "error": '
                        '"interrupted: the previous run stopped '
                        'before this tool call completed; check '
                        'current state before repeating any side '
                        'effect"}'),
                })
        repairs += len(answered)  # answers to unknown calls
    return repaired, repairs


class SessionManager:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.sessions_dir = os.path.join(data_dir, "sessions")
        os.makedirs(self.sessions_dir, exist_ok=True)

    def new_session(self, task: str, session_id: str = "") -> dict:
        session_id = session_id or uuid.uuid4().hex[:12]
        session = {
            "id": session_id,
            "task": task,
            "status": "running",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "history": [],
            "approved_hashes": [],
            "files_changed": [],
            "commands_run": [],
            "summary": "",
        }
        self.save(session)
        return session

    def path_for(self, session_id: str) -> str:
        safe = "".join(c for c in session_id if c.isalnum() or c in "-_")
        return os.path.join(self.sessions_dir, "%s.json" % safe)

    def save(self, session: dict) -> dict:
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        path = self.path_for(session["id"])
        # Parallel subagents save sessions concurrently; a shared
        # tmp name races on rename.
        tmp = "%s.tmp.%d.%d" % (path, os.getpid(),
                                threading.get_ident())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(session, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
        return session

    def load(self, session_id: str) -> dict:
        path = self.path_for(session_id)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            raise SessionNotFoundError(
                "no session %s at %s" % (session_id, path)) from None
        except (OSError, ValueError) as exc:
            raise SessionCorruptError(path, str(exc)) from exc
        if not isinstance(data, dict):
            raise SessionCorruptError(
                path, "top-level JSON is not an object")
        return data

    def fork(self, session_id: str, task: str = "") -> dict:
        """Copy a session under a new id (lineage recorded).

        History and messages are deep-copied; approved hashes
        are NOT carried over, so the fork re-approves exact
        actions in its own context. A standing /goal loop is
        not carried over either: it belongs to the source
        session, and the fork must not auto-continue toward a
        goal its user never set there.
        """
        import copy
        source = self.load(session_id)
        forked = copy.deepcopy(source)
        forked["id"] = uuid.uuid4().hex[:12]
        forked["forked_from"] = source.get("id", session_id)
        forked["status"] = "forked"
        forked["approved_hashes"] = []
        forked.pop("goal_loop", None)
        if task:
            forked["task"] = task
        self.save(forked)
        return forked

    def recent(self, limit: int = 10,
               workspace: str = "") -> list[dict]:
        """Full session records, most recently updated first.

        With ``workspace`` given, sessions stamped for that
        workspace come first (newest first), then legacy sessions
        with no workspace stamp; sessions stamped for a different
        workspace are excluded, so ``--continue`` in one project
        never silently resumes another project's conversation.
        Unreadable/corrupt files are skipped, never fatal: one bad
        record must not block resuming the rest.
        """
        # resolve() also expands Windows 8.3 short paths, so a
        # session stamped via RUNNER~1 still matches its workspace.
        from pathlib import Path

        want = str(Path(workspace).resolve()) if workspace else ""
        stamped, legacy = [], []
        try:
            names = os.listdir(self.sessions_dir)
        except OSError:
            return []
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.sessions_dir, name),
                          "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("id"):
                continue
            session_ws = str(data.get("workspace") or "")
            if want and session_ws:
                if str(Path(session_ws).resolve()) != want:
                    continue
                stamped.append(data)
            elif want:
                legacy.append(data)
            else:
                stamped.append(data)
        key = lambda s: str(s.get("updated_at")
                            or s.get("created_at") or "")
        stamped.sort(key=key, reverse=True)
        legacy.sort(key=key, reverse=True)
        return (stamped + legacy)[:max(0, limit)]

    def list_sessions(self) -> list[dict]:
        # Skip-and-report like recent(): one corrupt record must
        # not crash the listing (the old code raised on the first
        # bad file), but skipping silently would hide data loss,
        # so each skipped file is named on stderr.
        out = []
        try:
            names = sorted(os.listdir(self.sessions_dir))
        except OSError:
            return []
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(self.sessions_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError) as exc:
                print("Warning: skipping unreadable session file "
                      "%s (%s)" % (path, exc),
                      file=sys.stderr, flush=True)
                continue
            if not isinstance(data, dict):
                print("Warning: skipping session file %s "
                      "(top-level JSON is not an object)" % path,
                      file=sys.stderr, flush=True)
                continue
            out.append({"id": data.get("id"),
                        "task": data.get("task"),
                        "status": data.get("status")})
        return out
