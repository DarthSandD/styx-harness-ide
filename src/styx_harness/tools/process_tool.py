"""Long-running process control: dev servers, watchers, REPLs.

The bash tool runs one command to completion. Computer use also
needs the other half: start a server, keep working while it runs,
poll its output, write to its stdin, and stop it cleanly. That is
this tool. Processes are children of the harness, output is kept in
a bounded ring buffer per process, and every result says plainly
whether the process is running, exited, or was killed.

Starting a process goes through the same policy and exact-approval
gate as bash (the runtime enforces that; this module only executes
what was approved). Sandbox and terminal-backend wrapping match the
bash tool, so a process cannot escape a dial bash would obey.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import uuid

from styx_harness.logging.audit import redact_text
from styx_harness.sandbox import strip_secret_env
from styx_harness.tools.base import Tool, ToolDefinition, ToolResult
from styx_harness.tools.terminal import shell_argv

ACTIONS = ("start", "list", "poll", "write", "kill")
READ_ACTIONS = {"list", "poll"}
_MAX_BUFFER_CHARS = 200000
_MAX_PROCESSES = 16


class _ManagedProcess:
    def __init__(self, session_id: str, command: str, proc, cwd: str):
        self.session_id = session_id
        self.command = command
        self.proc = proc
        self.cwd = cwd
        self.started_at = time.time()
        self._buffer = ""
        self._read_offset = 0
        self._lock = threading.Lock()
        self._reader = threading.Thread(
            target=self._drain, name="styx-process-%s" % session_id,
            daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        try:
            for line in iter(self.proc.stdout.readline, ""):
                with self._lock:
                    self._buffer += line
                    if len(self._buffer) > _MAX_BUFFER_CHARS:
                        overflow = len(self._buffer) - _MAX_BUFFER_CHARS
                        self._buffer = self._buffer[overflow:]
                        self._read_offset = max(
                            0, self._read_offset - overflow)
        except Exception:
            pass

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def status(self) -> dict:
        code = self.proc.poll()
        return {
            "session_id": self.session_id,
            "command": redact_text(self.command),
            "cwd": self.cwd,
            "running": code is None,
            "exit_code": code,
            "pid": self.proc.pid,
            "uptime_seconds": round(time.time() - self.started_at, 1),
        }

    def poll(self, wait_seconds: float = 0.0) -> dict:
        if wait_seconds > 0 and self.running:
            deadline = time.monotonic() + min(wait_seconds, 60.0)
            while time.monotonic() < deadline and self.running:
                with self._lock:
                    if len(self._buffer) > self._read_offset:
                        break
                time.sleep(0.1)
        # Give the reader a beat to flush a just-exited process.
        if not self.running:
            self._reader.join(timeout=1.0)
        with self._lock:
            fresh = self._buffer[self._read_offset:]
            self._read_offset = len(self._buffer)
        data = self.status()
        data["output"] = redact_text(fresh)
        data["output_chars"] = len(fresh)
        return data

    def write(self, text: str) -> dict:
        if not self.running:
            raise ValueError("process %s already exited (code %s)"
                             % (self.session_id, self.proc.poll()))
        self.proc.stdin.write(text)
        self.proc.stdin.flush()
        return self.status()

    def kill(self) -> dict:
        if self.running:
            # The command runs under a shell, so terminate() alone
            # kills the shell and orphans the real process (a dev
            # server keeps its port and, on Windows, locks its cwd).
            # Kill the whole tree: process group on POSIX, taskkill
            # /T on Windows.
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10)
            else:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    try:
                        os.killpg(os.getpgid(self.proc.pid),
                                  signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        self.proc.kill()
                else:
                    self.proc.kill()
                self.proc.wait(timeout=5)
        return self.poll()


class ProcessManager:
    """All processes one runtime started. Thread-safe."""

    def __init__(self, terminal):
        self.terminal = terminal
        self._processes: dict[str, _ManagedProcess] = {}
        self._lock = threading.Lock()

    def start(self, command: str) -> dict:
        with self._lock:
            live = [p for p in self._processes.values() if p.running]
            if len(live) >= _MAX_PROCESSES:
                raise ValueError(
                    "too many running processes (%d); kill one first"
                    % _MAX_PROCESSES)
            cwd = self.terminal.current_dir
            argv = shell_argv(command)
            backend = getattr(self.terminal, "backend", None)
            sandbox = getattr(self.terminal, "sandbox", None)
            label = ""
            if backend is not None and getattr(backend, "kind", "local") != "local":
                available, reason = backend.availability()
                if not available:
                    raise ValueError(
                        "terminal backend unavailable: %s" % reason)
                argv = backend.build_argv(command, cwd)
                label = backend.label()
            elif sandbox is not None:
                argv = sandbox.wrap(command, cwd)
                label = sandbox.describe()
            # Own session/group so kill() can take down the whole
            # tree without touching the harness's own group.
            group_kwargs = (
                {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                if os.name == "nt" else {"start_new_session": True})
            # Same env rule as bash (Stage 60): local processes
            # never receive secret-shaped variables, sandbox or
            # not; a non-local backend keeps the full operator
            # environment for its local docker/ssh CLI, which is
            # not forwarded into the remote command.
            if backend is not None and \
                    getattr(backend, "kind", "local") != "local":
                command_env = dict(os.environ)
            elif sandbox is not None:
                command_env = sandbox.command_env()
            else:
                command_env = strip_secret_env(os.environ)
            proc = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
                env=command_env, **group_kwargs)
            session_id = "proc-" + uuid.uuid4().hex[:8]
            managed = _ManagedProcess(session_id, command, proc, cwd)
            self._processes[session_id] = managed
        # A short first poll so start returns the banner/port line
        # instead of making the model spend a turn asking.
        data = managed.poll(wait_seconds=1.0)
        if label:
            data["sandbox"] = label
        return data

    def get(self, session_id: str) -> _ManagedProcess:
        with self._lock:
            managed = self._processes.get(session_id)
        if managed is None:
            raise ValueError(
                "unknown process session %r; use process list"
                % session_id)
        return managed

    def list(self) -> dict:
        with self._lock:
            items = [p.status() for p in self._processes.values()]
        return {"processes": items}

    def close_all(self) -> None:
        with self._lock:
            items = list(self._processes.values())
        for managed in items:
            try:
                managed.kill()
            except Exception:
                pass


class ProcessTool(Tool):
    name = "process"
    description = (
        "Control long-running processes: start a dev server or "
        "watcher, poll its new output, write to stdin, kill it. "
        "Use bash for commands that finish; use process for anything "
        "that keeps running. Start returns a session_id and the "
        "first output.")

    def __init__(self, terminal, max_output_chars: int = 20000):
        self.manager = ProcessManager(terminal)
        self.definition = ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(ACTIONS)},
                    "command": {"type": "string"},
                    "session_id": {"type": "string"},
                    "input": {"type": "string",
                              "description": "stdin text for write"},
                    "wait_seconds": {"type": "number",
                                     "description": "poll waits up to "
                                                    "this long for output"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            tool_class="external",
            risk_level="medium",
            timeout_seconds=65.0,
            output_cap=int(max_output_chars),
            parallel_safe=False,
            plan_mode_safe=False,
            subagent_inheritable=True,
        )

    def validate(self, args: dict) -> None:
        if not isinstance(args, dict):
            raise ValueError("args must be an object")
        action = args.get("action")
        if action not in ACTIONS:
            raise ValueError("action must be one of: %s"
                             % ", ".join(ACTIONS))
        if action == "start" and not str(args.get("command") or "").strip():
            raise ValueError("start needs command")
        if action in ("poll", "write", "kill") \
                and not str(args.get("session_id") or "").strip():
            raise ValueError("%s needs session_id" % action)
        if action == "write" and "input" not in args:
            raise ValueError("write needs input")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
            action = args["action"]
            if action == "start":
                data = self.manager.start(str(args["command"]))
            elif action == "list":
                data = self.manager.list()
            elif action == "poll":
                data = self.manager.get(str(args["session_id"])).poll(
                    wait_seconds=float(args.get("wait_seconds") or 0))
            elif action == "write":
                data = self.manager.get(str(args["session_id"])).write(
                    str(args.get("input") or ""))
            else:  # kill
                data = self.manager.get(str(args["session_id"])).kill()
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))
        except Exception as exc:
            return ToolResult(False, {}, "process failed: %s" % exc)
        return ToolResult(True, data)

    def close(self) -> None:
        self.manager.close_all()
