"""Controlled terminal tool.

Runs one command at a time, inside the workspace, with a timeout and an
output limit. It tracks a persistent working directory for the session:
a plain `cd <dir>` updates that directory (after a workspace check)
instead of spawning a shell, and every other command runs with that
directory as its cwd. It does not preserve background jobs, shell
history, or exported variables across calls, and the README says so.

The result shape is the one required by the task, plus a truncated
flag so a caller can tell a shortened output from a complete one.
Secrets are redacted in the stored and returned output.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field

from styx_harness.logging.audit import redact_text
from styx_harness.sandbox import strip_secret_env
from styx_harness.workspace.manager import WorkspaceManager, WorkspaceError

_CD_RE = re.compile(r"^\s*cd\s+(.+?)\s*$")


def shell_argv(command: str) -> list:
    """Argv that runs one command string in a shell, per platform.

    POSIX uses sh. Windows has no sh on PATH by default, so look for
    the Git for Windows shell first (same POSIX semantics), and fall
    back to PowerShell when Git is not installed.
    """
    if os.name != "nt":
        return ["sh", "-c", command]
    candidates = [shutil.which("sh")]
    for root in (os.environ.get("ProgramFiles", ""),
                 os.environ.get("ProgramFiles(x86)", "")):
        if root:
            candidates.append(os.path.join(
                root, "Git", "bin", "sh.exe"))
            candidates.append(os.path.join(
                root, "Git", "usr", "bin", "sh.exe"))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return [candidate, "-c", command]
    powershell = shutil.which("powershell") or "powershell"
    return [powershell, "-NoProfile", "-NonInteractive",
            "-Command", command]


@dataclass
class CommandResult:
    command: str
    working_directory: str
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: int
    timed_out: bool
    approved: bool
    risk_level: str
    truncated: bool = False
    sandbox: str = ""

    def to_dict(self) -> dict:
        return {
            "command": self.command,
            "working_directory": self.working_directory,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "approved": self.approved,
            "risk_level": self.risk_level,
            "truncated": self.truncated,
            "sandbox": self.sandbox,
        }


class TerminalTool:
    def __init__(self, workspace: WorkspaceManager, timeout_seconds: float = 30.0,
                 max_output_chars: int = 20000, sandbox=None,
                 backend=None):
        self.workspace = workspace
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        # Optional Sandbox dial, separate from approvals. When set,
        # commands run through its argv wrapper and every result
        # carries the honest sandbox label.
        self.sandbox = sandbox
        # Stage 5 terminal backend (local, docker, ssh). Policy
        # gates run before this; the backend only decides where an
        # approved command executes, and labels the result.
        self.backend = backend
        self.current_dir = workspace.root
        self.history: list[CommandResult] = []

    def _truncate(self, text: str) -> tuple[str, bool]:
        if len(text) <= self.max_output_chars:
            return text, False
        return text[: self.max_output_chars] + "\n[output truncated]", True

    def change_directory(self, target: str) -> CommandResult:
        try:
            resolved = self.workspace.resolve(target)
        except WorkspaceError as exc:
            return CommandResult(target, self.current_dir, "", str(exc), 1, 0, False, True, "high")
        if not os.path.isdir(resolved):
            return CommandResult(target, self.current_dir, "", "not a directory: %s" % target, 1, 0, False, True, "low")
        self.current_dir = resolved
        return CommandResult("cd %s" % target, self.current_dir, "", "", 0, 0, False, True, "low")

    def execute(self, command: str, timeout_seconds: float | None = None,
                approved: bool = True, risk_level: str = "low") -> CommandResult:
        if not command or not command.strip():
            return CommandResult(command, self.current_dir, "", "empty command", 2, 0, False, approved, risk_level)
        match = _CD_RE.match(command)
        if match:
            target = match.group(1).strip().strip('"').strip("'")
            # A cd with extra operators is not a plain cd; let the shell
            # path handle it, after policy has already classified it.
            if not any(op in target for op in (";", "&&", "||", "|", ">", "<", "$", "`")):
                return self.change_directory(target)
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        start = time.monotonic()
        try:
            argv = shell_argv(command)
            sandbox_label = ""
            if self.backend is not None and \
                    getattr(self.backend, "kind", "local") != "local":
                available, reason = self.backend.availability()
                if not available:
                    result = CommandResult(
                        command, self.current_dir, "",
                        "terminal backend unavailable: %s" % reason,
                        1, 0, False, approved, risk_level,
                        sandbox=self.backend.label())
                    self.history.append(result)
                    return result
                argv = self.backend.build_argv(
                    command, self.current_dir)
                sandbox_label = self.backend.label()
            elif self.sandbox is not None:
                argv = self.sandbox.wrap(command, self.current_dir)
                sandbox_label = self.sandbox.describe()
            # Secret-env stripping is always on for local
            # commands (Stage 60): sandbox modes also reset HOME,
            # sandbox off and no sandbox strip only. A non-local
            # backend keeps the full operator environment: the
            # local docker/ssh CLI needs it to authenticate, and
            # it is not forwarded into the remote command.
            if self.backend is not None and \
                    getattr(self.backend, "kind", "local") != "local":
                command_env = dict(os.environ)
            elif self.sandbox is not None:
                command_env = self.sandbox.command_env()
            else:
                command_env = strip_secret_env(os.environ)
            proc = subprocess.run(
                argv,
                cwd=self.current_dir,
                # Non-interactive capture: never inherit caller
                # stdin (an ACP/gateway protocol pipe).
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=command_env,
            )
            duration = int((time.monotonic() - start) * 1000)
            stdout, trunc_out = self._truncate(proc.stdout or "")
            stderr, trunc_err = self._truncate(proc.stderr or "")
            result = CommandResult(
                command=command,
                working_directory=self.current_dir,
                stdout=redact_text(stdout),
                stderr=redact_text(stderr),
                exit_code=proc.returncode,
                duration_ms=duration,
                timed_out=False,
                approved=approved,
                risk_level=risk_level,
                truncated=trunc_out or trunc_err,
                sandbox=sandbox_label,
            )
        except subprocess.TimeoutExpired as exc:
            duration = int((time.monotonic() - start) * 1000)
            stdout, _ = self._truncate((exc.stdout or "") if isinstance(exc.stdout, str) else "")
            stderr, _ = self._truncate((exc.stderr or "") if isinstance(exc.stderr, str) else "")
            result = CommandResult(
                command=command,
                working_directory=self.current_dir,
                stdout=redact_text(stdout),
                stderr=redact_text(stderr + "\n[command timed out]"),
                exit_code=124,
                duration_ms=duration,
                timed_out=True,
                approved=approved,
                risk_level=risk_level,
                truncated=False,
            )
        except Exception as exc:  # never hide a failure as success
            duration = int((time.monotonic() - start) * 1000)
            result = CommandResult(command, self.current_dir, "", str(exc), 1, duration, False, approved, risk_level)
        self.history.append(result)
        return result
