"""Background sessions with a durable supervisor state.

A background session is a detached subprocess running the same CLI
entry point (`styx background-worker <id>`), so it survives the
starting CLI exiting. State lives under
<data_dir>/background/<id>.json plus an output log and a heartbeat
file the worker touches while it runs. The supervisor commands
(list, status, output, cancel) read and act on that state; status
reports "stalled" when the process is alive but the heartbeat is
older than the threshold, and "failed" when the process died
without recording completion. Completion is also appended to the
event store under the background id as session id.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

DEFAULT_STALL_SECONDS = 120.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def background_dir(data_dir: str) -> str:
    path = os.path.join(data_dir, "background")
    os.makedirs(path, exist_ok=True)
    return path


def _safe_id(background_id: str) -> str:
    return "".join(c for c in str(background_id)
                   if c.isalnum() or c in "-_")


def state_path(data_dir: str, background_id: str) -> str:
    return os.path.join(data_dir, "background",
                        "%s.json" % _safe_id(background_id))


def load_state(data_dir: str, background_id: str) -> dict:
    with open(state_path(data_dir, background_id), "r",
              encoding="utf-8") as handle:
        return json.load(handle)


def save_state(data_dir: str, state: dict) -> None:
    background_dir(data_dir)
    path = state_path(data_dir, state["id"])
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


def refresh_status(data_dir: str, state: dict,
                   stall_seconds: float = DEFAULT_STALL_SECONDS) -> dict:
    """Compute the live status view; does not mutate the file."""
    view = dict(state)
    status = view.get("status", "unknown")
    if status in ("running", "starting"):
        if not _pid_alive(view.get("pid")):
            view["status"] = "failed"
            view["detail"] = ("process exited without recording "
                              "completion")
        else:
            heartbeat = view.get("heartbeat_path") or ""
            age = None
            try:
                age = time.time() - os.path.getmtime(heartbeat)
            except OSError:
                age = None
            view["heartbeat_age_seconds"] = (
                round(age, 1) if age is not None else None)
            if age is not None and age > stall_seconds:
                view["status"] = "stalled"
                view["detail"] = (
                    "process alive but no heartbeat for %.0f seconds "
                    "(threshold %.0f)" % (age, stall_seconds))
            else:
                view["status"] = "running"
    return view


def list_states(data_dir: str,
                stall_seconds: float = DEFAULT_STALL_SECONDS) -> list:
    store = os.path.join(data_dir, "background")
    if not os.path.isdir(store):
        return []
    states = []
    for name in sorted(os.listdir(store)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(store, name), "r",
                      encoding="utf-8") as handle:
                state = json.load(handle)
        except (OSError, ValueError):
            continue
        states.append(refresh_status(data_dir, state, stall_seconds))
    states.sort(key=lambda item: item.get("created_at", ""))
    return states


def start_background(data_dir: str, inner_argv: list,
                     task: str = "", profile: str = "default") -> dict:
    """Spawn the detached worker. inner_argv is a styx CLI argv
    (for example ["run", "--task", ..., "--workspace", ...])."""
    background_id = uuid.uuid4().hex[:12]
    store = background_dir(data_dir)
    log_path = os.path.join(store, "%s.log" % background_id)
    heartbeat_path = os.path.join(store, "%s.heartbeat" % background_id)
    state = {
        "id": background_id,
        "task": task,
        "styx_profile": profile,
        "status": "starting",
        "argv": list(inner_argv),
        "data_dir": os.path.abspath(data_dir),
        "log_path": log_path,
        "heartbeat_path": heartbeat_path,
        "created_at": _now(),
        "pid": None,
        "exit_code": None,
    }
    save_state(data_dir, state)
    with open(heartbeat_path, "w", encoding="utf-8") as handle:
        handle.write(_now())
    # Make sure the worker can import the package from a checkout
    # as well as from an installed distribution.
    package_root = os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = package_root + (
        os.pathsep + existing if existing else "")
    log_handle = open(log_path, "ab")
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "styx_harness.cli",
             "background-worker", background_id,
             "--data-dir", os.path.abspath(data_dir)],
            stdout=log_handle, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, env=env,
            start_new_session=True, close_fds=True)
    finally:
        log_handle.close()
    state["pid"] = process.pid
    state["status"] = "running"
    state["started_at"] = _now()
    save_state(data_dir, state)
    return state


def cancel_background(data_dir: str, background_id: str) -> dict:
    state = load_state(data_dir, background_id)
    view = refresh_status(data_dir, state)
    if view["status"] not in ("running", "stalled", "starting"):
        return {"ok": False, "state": view,
                "error": "background session %s is %s, not running"
                         % (background_id, view["status"])}
    pid = int(state.get("pid") or 0)
    # Mark first so the worker does not overwrite cancelled with a
    # completion status if it finishes during shutdown.
    state["status"] = "cancelled"
    state["finished_at"] = _now()
    save_state(data_dir, state)
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    return {"ok": True, "state": refresh_status(data_dir, state),
            "error": ""}


def read_output(data_dir: str, background_id: str,
                tail_chars: int = 20000) -> str:
    state = load_state(data_dir, background_id)
    log_path = state.get("log_path") or ""
    try:
        with open(log_path, "r", encoding="utf-8",
                  errors="replace") as handle:
            text = handle.read()
    except OSError:
        return ""
    if len(text) > tail_chars:
        text = "[output truncated to last %d chars]\n" % tail_chars \
            + text[-tail_chars:]
    return text


def run_worker(data_dir: str, background_id: str, run_inner) -> int:
    """Worker body, executed in the detached process.

    run_inner(argv) -> exit code runs the stored CLI argv. A
    heartbeat thread touches the heartbeat file every second.
    Completion (or failure) is recorded in the state file and as
    an event-store event under the background id.
    """
    state = load_state(data_dir, background_id)
    heartbeat_path = state.get("heartbeat_path") or ""
    stop = threading.Event()

    def beat():
        while not stop.is_set():
            try:
                with open(heartbeat_path, "w", encoding="utf-8") as handle:
                    handle.write(_now())
            except OSError:
                pass
            stop.wait(1.0)

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    exit_code = 1
    try:
        exit_code = int(run_inner(list(state.get("argv") or [])))
    except Exception as exc:  # worker must record, not vanish
        print("background worker error: %s" % exc, flush=True)
        exit_code = 1
    finally:
        stop.set()
    try:
        current = load_state(data_dir, background_id)
    except (OSError, ValueError):
        current = state
    if current.get("status") != "cancelled":
        current["status"] = "completed" if exit_code == 0 else "failed"
        current["exit_code"] = exit_code
        current["finished_at"] = _now()
        save_state(data_dir, current)
    try:
        from styx_harness.events.store import EventStore

        store = EventStore(os.path.join(data_dir, "events.sqlite3"))
        store.append(background_id, "background_finished", {
            "status": current.get("status"),
            "exit_code": exit_code,
            "task": current.get("task", ""),
        })
    except Exception:
        pass
    return exit_code
