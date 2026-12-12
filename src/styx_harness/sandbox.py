"""Sandbox dial for shell commands, separate from approvals.

Approvals decide whether a command may run. This module decides what the
command can touch while it runs. The dial has three modes:

- "off": no isolation. Commands run as plain `sh -c`.
- "workspace-write": the workspace (and a private /tmp) are writable,
  system directories are read-only, everything else is not visible.
- "read-only": the workspace is read-only too. Only /tmp is writable.

Backends are bubblewrap on Linux and sandbox-exec on macOS. When a mode is
requested but no backend exists on this platform, the plan says so in plain
words and wrap() falls back to a plain shell, unless required=True, in
which case wrap() raises SandboxUnavailable instead of pretending.

Two bubblewrap details worth knowing:
- --unshare-user-try is always passed. Unprivileged users need a user
  namespace for the mounts, and when the harness itself runs as root the
  network namespace cannot be set up without one.
- A fresh proc mount is preferred, but some container setups mask parts
  of /proc, which makes mounting a new proc fail when pid and user
  namespaces are combined. plan() probes once with a trivial command and,
  only if that probe fails, falls back to binding the host /proc
  read-only. The plan label says when that fallback is in effect, because
  a bound host /proc exposes host process information.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass

MODES = ("off", "workspace-write", "read-only")

_SYSTEM_DIRS = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc")


class SandboxUnavailable(Exception):
    """Raised when a required sandbox has no backend on this platform."""


@dataclass
class SandboxPlan:
    mode: str
    backend: str
    available: bool
    label: str


class Sandbox:
    """Builds argv lists that run a shell command under the chosen mode."""

    def __init__(self, mode: str = "off", workspace=".",
                 allow_network: bool = False, required: bool = False):
        if mode not in MODES:
            raise ValueError(
                f"invalid sandbox mode {mode!r}: expected one of {MODES}")
        self.mode = mode
        self.workspace = os.path.abspath(os.fspath(workspace))
        self.allow_network = bool(allow_network)
        self.required = bool(required)
        self._plan = None
        self._proc_fallback = False

    # -- public API -----------------------------------------------------

    def plan(self) -> SandboxPlan:
        """The resolved backend and an honest label. Cached per instance."""
        if self._plan is not None:
            return self._plan
        network = "network allowed" if self.allow_network else "network blocked"
        if self.mode == "off":
            plan = SandboxPlan(
                mode=self.mode, backend="none", available=True,
                label="sandbox off: commands run directly, with no isolation")
        elif sys.platform.startswith("linux") and shutil.which("bwrap"):
            self._proc_fallback = not self._probe_fresh_proc()
            if self.mode == "workspace-write":
                reach = "only the workspace and /tmp are writable"
            else:
                reach = "the workspace is read-only and only /tmp is writable"
            label = (f"sandbox {self.mode} via bubblewrap ({network}): "
                     f"{reach}")
            if self._proc_fallback:
                label += ("; host /proc is bound read-only because a fresh "
                          "proc mount is unavailable here")
            plan = SandboxPlan(mode=self.mode, backend="bubblewrap",
                               available=True, label=label)
        elif sys.platform == "darwin" and shutil.which("sandbox-exec"):
            if self.mode == "workspace-write":
                reach = "writes are limited to the workspace and /tmp"
            else:
                reach = "writes are limited to /tmp"
            plan = SandboxPlan(
                mode=self.mode, backend="sandbox-exec", available=True,
                label=(f"sandbox {self.mode} via sandbox-exec ({network}): "
                       f"{reach}"))
        else:
            plan = SandboxPlan(
                mode=self.mode, backend="none", available=False,
                label=(f"sandbox {self.mode} requested but no sandbox "
                       f"backend is available on this platform; commands "
                       f"would run unsandboxed"))
        self._plan = plan
        return plan

    def describe(self) -> str:
        return self.plan().label

    def wrap(self, command: str, cwd=None) -> list:
        """Argv that runs `command` in a shell under the sandbox mode.

        The caller executes the argv without a shell of its own. For the
        plain-shell fallbacks the caller should also pass cwd to the
        subprocess call; bubblewrap receives it as --chdir.
        """
        plan = self.plan()
        if self.mode == "off" or plan.backend == "none":
            if plan.backend == "none" and self.mode != "off" and self.required:
                raise SandboxUnavailable(plan.label)
            return ["sh", "-c", command]
        if plan.backend == "bubblewrap":
            return self._bwrap_argv(command, cwd)
        return ["sandbox-exec", "-p", self.macos_profile(), "sh", "-c", command]

    def macos_profile(self) -> str:
        """The sandbox-exec profile for this mode. Pure string building."""
        workspace = _sbpl_string(self.workspace)
        lines = [
            "(version 1)",
            f"; styx sandbox mode={self.mode} workspace={self.workspace}",
            "(deny default)",
            "(allow process-exec)",
            "(allow process-fork)",
            "(allow signal (target self))",
            "(allow sysctl-read)",
            "(allow mach-lookup)",
            "(allow ipc-posix-shm)",
            "(allow file-read*)",
            "(allow file-write-data (literal \"/dev/null\"))",
        ]
        if self.mode == "workspace-write":
            lines.append(
                f"(allow file-write* (subpath \"{workspace}\") "
                f"(subpath \"/tmp\") (subpath \"/private/tmp\"))")
        elif self.mode == "read-only":
            lines.append(
                "(allow file-write* (subpath \"/tmp\") "
                "(subpath \"/private/tmp\"))")
        if self.allow_network:
            lines.append("(allow network*)")
        else:
            lines.append("(deny network*)")
        return "\n".join(lines) + "\n"

    # -- internals ------------------------------------------------------

    def _resolve_cwd(self, cwd) -> str:
        if cwd is None:
            return self.workspace
        cwd = os.fspath(cwd)
        if os.path.isabs(cwd):
            return os.path.abspath(cwd)
        return os.path.abspath(os.path.join(self.workspace, cwd))

    def _namespace_args(self) -> list:
        args = ["--die-with-parent", "--unshare-user-try",
                "--unshare-pid", "--unshare-ipc", "--unshare-uts"]
        if not self.allow_network:
            args.append("--unshare-net")
        return args

    def _system_bind_args(self) -> list:
        args = []
        for path in _SYSTEM_DIRS:
            if os.path.exists(path):
                args += ["--ro-bind-try", path, path]
        return args

    def _bwrap_argv(self, command: str, cwd) -> list:
        argv = ["bwrap", *self._namespace_args(), *self._system_bind_args()]
        if self._proc_fallback:
            argv += ["--ro-bind-try", "/proc", "/proc"]
        else:
            argv += ["--proc", "/proc"]
        argv += ["--dev", "/dev", "--tmpfs", "/tmp"]
        # The workspace bind comes after the /tmp tmpfs so a workspace
        # under /tmp stays visible.
        if self.mode == "workspace-write":
            argv += ["--bind", self.workspace, self.workspace]
        else:
            argv += ["--ro-bind", self.workspace, self.workspace]
        argv += ["--chdir", self._resolve_cwd(cwd),
                 "--setenv", "HOME", "/tmp",
                 "sh", "-c", command]
        return argv

    def _probe_fresh_proc(self) -> bool:
        """True when bubblewrap can mount a fresh /proc in this setup."""
        argv = ["bwrap", *self._namespace_args(), *self._system_bind_args(),
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "sh", "-c", "true"]
        try:
            result = subprocess.run(argv, capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0


def _sbpl_string(value: str) -> str:
    """Escape a path for use inside a quoted SBPL string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')
