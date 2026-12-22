"""Session presence: notice when a session is already open elsewhere.

Resuming a conversation in one surface while it is still open in
another (desktop, another terminal, the gateway, an editor) means
the two copies cannot see each other's work. Presence files make
that visible as a warning; they never block a resume.

Each holder writes one small JSON file under
``<data_dir>/sessions/.presence/`` (a subdirectory, so
``SessionManager.list_sessions`` never sees them) and refreshes its
heartbeat while it holds the session. A holder counts as live when
its pid is alive (procutil.pid_alive, Windows-safe) and its
heartbeat is fresh; a holder on another hostname is judged by
heartbeat alone, since its pid means nothing here. Stale files are
pruned opportunistically and every filesystem error is ignored:
presence is a notice, never a failure mode.

Within one process, re-acquiring the same (data_dir, session,
surface) refcounts instead of warning about itself, so a surface
that registers a session and then resumes it stays silent.
"""
from __future__ import annotations

import atexit
import json
import os
import socket
import threading
import time
import uuid

from styx_harness.procutil import pid_alive

HEARTBEAT_SECONDS = 15.0
STALE_AFTER_SECONDS = 120.0

_registry_lock = threading.Lock()
_registry: dict = {}


def _safe_id(session_id: str) -> str:
    return "".join(c for c in str(session_id)
                   if c.isalnum() or c in "-_") or "session"


def presence_dir(data_dir: str) -> str:
    return os.path.join(str(data_dir), "sessions", ".presence")


def format_warning(holder: dict) -> str:
    return ("This session is also open in %s (pid %s); "
            "the two will not see each other's work."
            % (holder.get("surface") or "another surface",
               holder.get("pid")))


def format_warnings(holders) -> str:
    return " ".join(format_warning(holder) for holder in holders or [])


def _hostname() -> str:
    try:
        return socket.gethostname()
    except Exception:
        return ""


def _is_live(record: dict, now: float, mtime: float = 0) -> bool:
    # Heartbeat age is the file's mtime: every heartbeat rewrites
    # the file, so mtime is the freshest evidence and cannot be
    # forged by a stale record body.
    if now - mtime >= STALE_AFTER_SECONDS:
        return False
    if str(record.get("hostname") or "") != _hostname():
        # Another machine sharing the data dir: its pid is not
        # ours to probe, the heartbeat is the only evidence.
        return True
    return pid_alive(record.get("pid"))


def _scan(data_dir: str, session_id: str, exclude_path: str = ""):
    """Live other holders of session_id; prunes stale files."""
    directory = presence_dir(data_dir)
    holders = []
    try:
        names = os.listdir(directory)
    except OSError:
        return holders
    now = time.time()
    prefix = _safe_id(session_id) + "."
    for name in names:
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        if exclude_path and os.path.abspath(path) == \
                os.path.abspath(exclude_path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                record = json.load(handle)
        except Exception:
            # Unreadable (partial write, Windows sharing): ignore,
            # never prune what we could not read.
            continue
        if not isinstance(record, dict) \
                or str(record.get("session_id") or "") != str(session_id):
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if _is_live(record, now, mtime):
            record["_path"] = path
            holders.append(record)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass
    holders.sort(key=lambda r: (str(r.get("surface") or ""),
                                int(r.get("pid") or 0)))
    return holders


def check(data_dir: str, session_id: str) -> list:
    """Read-only: live holders of the session, excluding this
    process's own registration for any surface."""
    if not session_id:
        return []
    own_paths = set()
    with _registry_lock:
        for (key_dir, key_session, _surface), entry in \
                _registry.items():
            if key_session == str(session_id) and \
                    key_dir == os.path.abspath(str(data_dir)):
                own_paths.add(os.path.abspath(entry["handle"].path))
    holders = _scan(data_dir, session_id)
    return [holder for holder in holders
            if os.path.abspath(str(holder.get("_path") or ""))
            not in own_paths] if own_paths else holders


class PresenceHandle:
    """One process's registration of one session on one surface."""

    def __init__(self, data_dir: str, session_id: str, surface: str):
        self.data_dir = str(data_dir)
        self.session_id = str(session_id)
        self.surface = str(surface or "terminal")
        self.pid = os.getpid()
        self.hostname = _hostname()
        self.started_at = time.time()
        self.path = os.path.join(
            presence_dir(self.data_dir),
            "%s.%d.%s.json" % (_safe_id(self.session_id), self.pid,
                               uuid.uuid4().hex[:8]))
        self._released = False
        self._stop = threading.Event()
        self._thread = None

    def _record(self) -> dict:
        return {
            "session_id": self.session_id,
            "pid": self.pid,
            "surface": self.surface,
            "hostname": self.hostname,
            "started_at": self.started_at,
            "heartbeat_at": time.time(),
        }

    def _write(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = "%s.tmp.%d.%d" % (self.path, self.pid,
                                    threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self._record(), handle, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            self._write()

    def start(self) -> None:
        self._write()
        self._thread = threading.Thread(
            target=self._heartbeat_loop,
            name="styx-presence-%s" % self.session_id, daemon=True)
        self._thread.start()
        atexit.register(self._release_at_exit)

    def _release_at_exit(self) -> None:
        with _registry_lock:
            key = (os.path.abspath(self.data_dir), self.session_id,
                   self.surface)
            entry = _registry.get(key)
            if entry is not None and entry["handle"] is self:
                entry["count"] = 1
        self.release()

    def release(self) -> None:
        """Idempotent; removes only this holder's own file."""
        with _registry_lock:
            if self._released:
                return
            key = (os.path.abspath(self.data_dir), self.session_id,
                   self.surface)
            entry = _registry.get(key)
            if entry is not None and entry["handle"] is self:
                entry["count"] -= 1
                if entry["count"] > 0:
                    return
                del _registry[key]
            self._released = True
        self._stop.set()
        try:
            os.unlink(self.path)
        except OSError:
            pass


def acquire(data_dir: str, session_id: str, surface: str):
    """Register this process as holding the session.

    Returns (handle, warnings): warnings lists the other live
    holders (dicts with surface/pid) found before registering.
    Re-acquiring the same session+surface in this process returns
    the same handle with no warnings; each acquire needs one
    release. A falsy session_id registers nothing.
    """
    if not session_id:
        return None, []
    key = (os.path.abspath(str(data_dir)), str(session_id),
           str(surface or "terminal"))
    with _registry_lock:
        entry = _registry.get(key)
        if entry is not None and not entry["handle"]._released:
            entry["count"] += 1
            return entry["handle"], []
    handle = PresenceHandle(data_dir, session_id, surface)
    warnings = _scan(data_dir, session_id, exclude_path=handle.path)
    # Our own earlier registration under another surface in this
    # process is still us: never warn about ourselves.
    with _registry_lock:
        own_paths = {
            os.path.abspath(item["handle"].path)
            for (key_dir, key_session, _s), item in _registry.items()
            if key_dir == key[0] and key_session == key[1]}
    warnings = [holder for holder in warnings
                if os.path.abspath(str(holder.get("_path") or ""))
                not in own_paths]
    with _registry_lock:
        entry = _registry.get(key)
        if entry is not None and not entry["handle"]._released:
            entry["count"] += 1
            return entry["handle"], []
        _registry[key] = {"handle": handle, "count": 1}
    handle.start()
    return handle, warnings
