"""Terminal backends for the bash tool (Stage 5).

Local is the default and the only backend that runs on this
machine. Docker and SSH backends shell out to the docker and ssh
CLIs when the operator configures them:

  docker  docker run --rm -v <workspace>:/workspace -w /workspace
          <image> sh -c <command>
  ssh     ssh <target> sh -c <quoted command>   (workspace path is
          not assumed to exist remotely; the command runs in the
          remote login directory and the result says so)

Both are policy-gated exactly like local bash: the permission
rules, exact approval, and hard floor run before any backend sees
the command, because the backend only changes where an approved
command executes. Availability is checked honestly: a missing
docker or ssh CLI, an unreachable daemon, or a missing image or
target produces a clear unavailable error, never a silent local
fallback. Every result carries the backend label.

The sandbox dial stays a local concept. With a docker or ssh
backend the sandbox wrapper is not applied locally (the container
or remote host is the isolation boundary the operator chose), and
the result label says which boundary applied.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess

BACKENDS = ("local", "docker", "ssh")


class BackendUnavailable(RuntimeError):
    pass


class TerminalBackend:
    def __init__(self, kind: str = "local", docker_image: str = "",
                 ssh_target: str = "", workspace: str = ""):
        kind = str(kind or "local").strip().lower()
        if kind not in BACKENDS:
            raise ValueError(
                "terminal backend must be one of: %s"
                % ", ".join(BACKENDS))
        self.kind = kind
        self.docker_image = str(docker_image or "")
        self.ssh_target = str(ssh_target or "")
        self.workspace = workspace

    def describe(self) -> str:
        if self.kind == "docker":
            return "terminal backend: docker (image %s)" % (
                self.docker_image or "not set")
        if self.kind == "ssh":
            return "terminal backend: ssh (target %s)" % (
                self.ssh_target or "not set")
        return "terminal backend: local"

    def availability(self) -> tuple[bool, str]:
        """(available, reason). Checked without side effects."""
        if self.kind == "local":
            return True, "local shell"
        if self.kind == "docker":
            if not self.docker_image:
                return False, ("docker backend needs an image: set "
                               "docker_image or STYX_DOCKER_IMAGE")
            if shutil.which("docker") is None:
                return False, ("docker CLI not found on PATH; the "
                               "docker terminal backend is "
                               "unavailable on this machine")
            try:
                proc = subprocess.run(
                    ["docker", "info", "--format", "{{.ServerVersion}}"],
                    capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return False, "docker daemon check failed: %s" % exc
            if proc.returncode != 0:
                return False, ("docker daemon is not reachable: %s"
                               % (proc.stderr or "").strip()[:200])
            return True, "docker daemon reachable"
        # ssh
        if not self.ssh_target:
            return False, ("ssh backend needs a target: set "
                           "ssh_target or STYX_SSH_TARGET "
                           "(user@host)")
        if shutil.which("ssh") is None:
            return False, ("ssh CLI not found on PATH; the ssh "
                           "terminal backend is unavailable on "
                           "this machine")
        return True, "ssh CLI present (reachability is proven by " \
                     "the first command, not assumed)"

    def build_argv(self, command: str, cwd: str) -> list[str]:
        """The exact argv for one command. Pure and unit-testable."""
        if self.kind == "local":
            return ["sh", "-c", command]
        if self.kind == "docker":
            if not self.docker_image:
                raise BackendUnavailable(
                    "docker backend needs an image: set "
                    "docker_image or STYX_DOCKER_IMAGE")
            workspace = os.path.abspath(self.workspace or cwd)
            relative = os.path.relpath(os.path.abspath(cwd),
                                       workspace)
            container_cwd = "/workspace" if relative == "." else \
                "/workspace/" + relative.replace(os.sep, "/")
            return [
                "docker", "run", "--rm",
                "-v", "%s:/workspace" % workspace,
                "-w", container_cwd,
                "--network", "none",
                self.docker_image,
                "sh", "-c", command,
            ]
        if not self.ssh_target:
            raise BackendUnavailable(
                "ssh backend needs a target: set ssh_target or "
                "STYX_SSH_TARGET (user@host)")
        # BatchMode: never prompt for a password inside an agent
        # run; key auth or an honest failure.
        return [
            "ssh", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            self.ssh_target,
            "sh -c %s" % shlex.quote(command),
        ]

    def label(self) -> str:
        if self.kind == "docker":
            return "docker:%s" % self.docker_image
        if self.kind == "ssh":
            return "ssh:%s" % self.ssh_target
        return "local"
