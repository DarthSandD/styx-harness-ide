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
import threading
import uuid
from datetime import datetime, timezone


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
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def list_sessions(self) -> list[dict]:
        out = []
        for name in sorted(os.listdir(self.sessions_dir)):
            if name.endswith(".json"):
                with open(os.path.join(self.sessions_dir, name), "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                out.append({"id": data.get("id"), "task": data.get("task"), "status": data.get("status")})
        return out
