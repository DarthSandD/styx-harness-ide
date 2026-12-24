"""Sandbox dial for shell commands, separate from approvals.

Approvals decide whether a command may run. This module decides what the
command can touch while it runs. The dial has three modes:

- "off": no isolation. Commands run as plain `sh -c`, but
  secret-shaped environment variables are still stripped (below).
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
Credential hiding (Stage 9, matching the Claude Code sandbox
stance): a sandboxed command must not read the operator's
credential stores even when the workspace is the home directory.
Known credential paths under home (~/.ssh, ~/.aws, ~/.gnupg,
cloud CLI config, ~/.hermes/.env, the Styx profile home with the
vault, and friends) are masked in bubblewrap (empty read-only
tmpfs over directories, /dev/null over files) and denied in the
macOS profile. The environment handed to a sandboxed command is
scrubbed of secret-shaped variables (see scrubbed_env), and the
policy classifier hard-denies credential-path reads outside the
workspace, so the layers agree. Secret-env stripping is always
on (Stage 60, matching Hermes v1.1.0): it applies in every mode,
including "off" and when no sandbox object is configured at all,
so a local command never inherits the operator's API keys or
tokens by accident. Credential-path masking, by contrast, only
applies when a sandbox mode is on; with the sandbox off there is
no filesystem isolation and the plan label says so. The one
escape hatch is env_passthrough, an operator-only list of exact
variable names exempt from stripping (no wildcards); it is
blocked from untrusted workspace settings, so a repository
cannot exempt its own access to the operator's secrets.

Ask paths (Stage 56, matching Claude Code 2.1.354
``sandbox.filesystem.ask``): operator-listed paths a sandboxed
command cannot open until the human approves them. An entry is a
path string, or an object with ``path`` plus optional ``access``
("write" blocks only writes; the default blocks reads and writes),
``reason`` (shown in the approval prompt), and ``yesLasts``
("session", the default, or "always"). A pending ask path inside
the visible tree is masked like a credential path (write-only
entries are remounted read-only); a pending path outside it is
simply not mounted. Approval lifts the mask for the session and,
for a path outside the workspace, binds it in (writable only in
workspace-write mode). Credential masking always wins over an
approved ask path. Entries come from operator configuration only:
an untrusted workspace cannot list ask paths, so a repository can
neither widen its own access nor write its own prompt text. Only
sandboxed shell commands are gated; file tools follow permission
rules, exactly as in the reference.

- A fresh proc mount is preferred, but some container setups mask parts
  of /proc, which makes mounting a new proc fail when pid and user
  namespaces are combined. plan() probes once with a trivial command and,
  only if that probe fails, falls back to binding the host /proc
  read-only. The plan label says when that fallback is in effect, because
  a bound host /proc exposes host process information.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

MODES = ("off", "workspace-write", "read-only")

_SYSTEM_DIRS = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc")

# Credential stores under the operator home, relative to home.
# Directories get an empty read-only mask; files get /dev/null.
_CREDENTIAL_HOME_DIRS = (
    ".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker",
    ".config/gcloud", ".config/gh", ".config/hub",
    ".password-store", ".local/share/keyrings",
    "Library/Keychains",
)
_CREDENTIAL_HOME_FILES = (
    ".env", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    ".hermes/.env", ".claude/.credentials.json",
    ".config/claude/.credentials.json",
)

# Environment variables a local command never receives, in any
# sandbox mode (Stage 60): exact names plus secret-shaped
# patterns. PATH, LANG, TERM, HOME, and other ordinary variables
# pass through unchanged; scrubbed_env additionally resets HOME
# for sandboxed modes. Operator-listed env_passthrough names are
# the only exemption.
_SECRET_ENV_EXACT = {
    "SSH_AUTH_SOCK", "GPG_AGENT_INFO", "GNUPGHOME",
    "GOOGLE_APPLICATION_CREDENTIALS", "AWS_SESSION_TOKEN",
    "STYX_VAULT_PASSPHRASE", "STYX_VAULT_PASSPHRASE_FILE",
}
_SECRET_ENV_RE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?key|secret|token|password|passwd|"
    r"credential|private[_-]?key|auth|session|cookie|bearer|"
    r"^AWS_|^AZURE_|^GCP_|^GOOGLE_.*(KEY|CREDENTIAL)|"
    r"^(GH|GITHUB|GITLAB|NPM|PYPI|DOCKER|KUBE)_)")


def credential_paths(home=None, extra=()) -> list:
    """Absolute credential paths to hide from sandboxed commands.

    ``extra`` carries operator paths the sandbox cannot guess,
    notably the Styx profile home (vault.json lives there).
    """
    home_dir = os.path.abspath(os.path.expanduser(
        str(home))) if home else os.path.expanduser("~")
    paths = [os.path.join(home_dir, *rel.split("/"))
             for rel in _CREDENTIAL_HOME_DIRS + _CREDENTIAL_HOME_FILES]
    paths.append(os.path.join(home_dir, ".styx"))
    for item in extra or ():
        if item:
            paths.append(os.path.abspath(os.path.expanduser(str(item))))
    seen = []
    for path in paths:
        if path not in seen:
            seen.append(path)
    return seen


def is_secret_env_name(name: str) -> bool:
    # Exact names match case-insensitively (ssh_auth_sock is the
    # same credential channel as SSH_AUTH_SOCK on case-insensitive
    # filesystems and in sloppy exports); the pattern is already
    # case-insensitive.
    return (name.upper() in _SECRET_ENV_EXACT
            or bool(_SECRET_ENV_RE.search(name)))


def _passthrough_names(passthrough) -> set:
    """Normalized env_passthrough names: exact, case-insensitive."""
    if isinstance(passthrough, str):
        passthrough = (passthrough,)
    return {str(name).strip().upper() for name in (passthrough or ())
            if str(name).strip()}


def strip_secret_env(environ=None, passthrough=()) -> dict:
    """Environment minus secret-shaped variables (Stage 60).

    Always on for local commands, whatever the sandbox mode:
    HOME, PATH, and every non-secret variable pass through
    unchanged. ``passthrough`` names exact variables the operator
    exempted (case-insensitive, no wildcards).
    """
    source = os.environ if environ is None else environ
    exempt = _passthrough_names(passthrough)
    return {k: v for k, v in source.items()
            if k.upper() in exempt or not is_secret_env_name(k)}


def scrubbed_env(environ=None, home: str = "/tmp",
                 passthrough=()) -> dict:
    """Environment for a sandboxed command: no secret-shaped vars.

    strip_secret_env plus HOME reset: HOME points at the sandbox
    tmp home so tools that resolve ~/.ssh and friends land in the
    empty masked home, not the operator's. Everything non-secret
    passes through unchanged.
    """
    env = strip_secret_env(environ, passthrough=passthrough)
    env["HOME"] = home
    return env


class SandboxUnavailable(Exception):
    """Raised when a required sandbox has no backend on this platform."""


@dataclass(frozen=True)
class AskPath:
    """One operator-listed path gated behind human approval."""

    path: str
    access: str = "read"  # "read" blocks read+write, "write" writes only
    reason: str = ""
    yes_lasts: str = "session"  # "session" or "always"


def ask_allow_file(data_dir) -> str:
    """Where yesLasts="always" approvals persist (deletable)."""
    return os.path.join(os.fspath(data_dir), "sandbox-ask-allow.json")


def load_always_approved(data_dir) -> list:
    """Persisted always-approved ask paths; corrupt file = none."""
    import json

    try:
        with open(ask_allow_file(data_dir), "r",
                  encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    paths = data.get("approved") if isinstance(data, dict) else None
    if not isinstance(paths, list):
        return []
    return [str(p) for p in paths if isinstance(p, str) and p]


def record_always_approved(data_dir, path: str) -> bool:
    """Persist one always-approved ask path. Atomic replace."""
    import json

    target = ask_allow_file(data_dir)
    approved = load_always_approved(data_dir)
    absolute = os.path.abspath(os.path.expanduser(str(path)))
    if absolute not in approved:
        approved.append(absolute)
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"approved": approved}, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, target)
    except OSError:
        return False
    return True


def _resolve_ask_path(raw: str, workspace: str, home: str) -> str:
    text = str(raw).strip()
    if text == "~" or text.startswith("~/"):
        text = os.path.join(home, text[2:]) if len(text) > 1 else home
    elif not os.path.isabs(text):
        text = os.path.join(workspace, text)
    return os.path.abspath(text)


def parse_ask_paths(entries, workspace=".", home=None):
    """Parse sandbox ask-path entries. Returns (ask_paths, warnings).

    Malformed entries are skipped with a warning, never guessed:
    a typo must not silently widen or narrow the gate.
    """
    workspace = os.path.abspath(os.fspath(workspace))
    home_dir = (os.path.abspath(os.path.expanduser(str(home)))
                if home else os.path.expanduser("~"))
    parsed, warnings, seen = [], [], set()
    if entries is None:
        return parsed, warnings
    if isinstance(entries, (str, dict)):
        entries = [entries]
    if not isinstance(entries, (list, tuple)):
        return [], ["sandbox ask paths ignored: expected a list, "
                    "got %s" % type(entries).__name__]
    for entry in entries:
        if isinstance(entry, str):
            raw, access, reason, yes_lasts = entry, "read", "", "session"
        elif isinstance(entry, dict):
            raw = entry.get("path", "")
            access = str(entry.get("access", "read") or "read").lower()
            reason = str(entry.get("reason", "") or "")[:200]
            yes_lasts = str(entry.get("yesLasts",
                                      entry.get("yes_lasts", "session"))
                            or "session").lower()
        else:
            warnings.append(
                "sandbox ask path ignored: %r is not a path or object"
                % (entry,))
            continue
        if not str(raw).strip():
            warnings.append("sandbox ask path ignored: empty path")
            continue
        if access not in ("read", "write"):
            warnings.append(
                "sandbox ask path %r ignored: access must be "
                "'read' or 'write', got %r" % (raw, access))
            continue
        if yes_lasts not in ("session", "always"):
            warnings.append(
                "sandbox ask path %r ignored: yesLasts must be "
                "'session' or 'always', got %r" % (raw, yes_lasts))
            continue
        path = _resolve_ask_path(raw, workspace, home_dir)
        if path in seen:
            continue
        seen.add(path)
        parsed.append(AskPath(path=path, access=access, reason=reason,
                              yes_lasts=yes_lasts))
    return parsed, warnings


@dataclass
class SandboxPlan:
    mode: str
    backend: str
    available: bool
    label: str


class Sandbox:
    """Builds argv lists that run a shell command under the chosen mode."""

    def __init__(self, mode: str = "off", workspace=".",
                 allow_network: bool = False, required: bool = False,
                 home=None, extra_credential_paths=(),
                 ask_paths=(), approved_ask_paths=(),
                 env_passthrough=()):
        if mode not in MODES:
            raise ValueError(
                f"invalid sandbox mode {mode!r}: expected one of {MODES}")
        self.mode = mode
        self.workspace = os.path.abspath(os.fspath(workspace))
        self.allow_network = bool(allow_network)
        self.required = bool(required)
        self.home = (os.path.abspath(os.path.expanduser(str(home)))
                     if home else os.path.expanduser("~"))
        self.extra_credential_paths = tuple(
            extra_credential_paths or ())
        self.ask_paths = tuple(ask_paths or ())
        # Operator-only exact names exempt from secret-env
        # stripping (Stage 60); stored stripped and non-empty.
        if isinstance(env_passthrough, str):
            env_passthrough = (env_passthrough,)
        self.env_passthrough = tuple(
            str(name).strip() for name in (env_passthrough or ())
            if str(name).strip())
        self._approved_ask = {
            os.path.abspath(os.path.expanduser(str(p)))
            for p in (approved_ask_paths or ()) if p}
        self._plan = None
        self._proc_fallback = False

    # -- ask paths ------------------------------------------------------

    def pending_ask_paths(self) -> list:
        """Ask paths not yet approved this session."""
        if self.mode == "off":
            return []
        return [entry for entry in self.ask_paths
                if entry.path not in self._approved_ask]

    def approved_ask_paths(self) -> list:
        return [entry for entry in self.ask_paths
                if entry.path in self._approved_ask]

    def approve_ask_path(self, path: str) -> bool:
        """Lift the gate on one ask path for this session."""
        target = os.path.abspath(os.path.expanduser(str(path)))
        if target not in {entry.path for entry in self.ask_paths}:
            return False
        self._approved_ask.add(target)
        self._plan = None
        return True

    def ask_paths_in_command(self, command: str) -> list:
        """Pending ask paths the command text names.

        Matches the absolute path, the ``~/`` form, and the
        workspace-relative form. This decides when to prompt
        before running; the mask itself is the enforcement, so a
        command that reaches the path without naming it (a glob,
        a script) still cannot open it unapproved.
        """
        text = str(command or "")
        hits = []
        for entry in self.pending_ask_paths():
            forms = [entry.path]
            if entry.path == self.home or entry.path.startswith(
                    self.home + os.sep):
                forms.append("~" + entry.path[len(self.home):])
            rel = os.path.relpath(entry.path, self.workspace)
            if not rel.startswith(".." + os.sep) and rel != "..":
                forms += [rel, "./" + rel]
            # Commands are written with forward slashes even on
            # Windows, so match both separator spellings.
            forms += [form.replace(os.sep, "/") for form in forms]
            if any(form and form in text for form in forms):
                hits.append(entry)
        return hits

    # -- public API -----------------------------------------------------

    def plan(self) -> SandboxPlan:
        """The resolved backend and an honest label. Cached per instance."""
        if self._plan is not None:
            return self._plan
        network = "network allowed" if self.allow_network else "network blocked"
        if self.mode == "off":
            plan = SandboxPlan(
                mode=self.mode, backend="none", available=True,
                label="sandbox off: commands run directly, no isolation; "
                      "secret-shaped env vars stripped")
        elif sys.platform.startswith("linux") and shutil.which("bwrap"):
            self._proc_fallback = not self._probe_fresh_proc()
            if self.mode == "workspace-write":
                reach = "only the workspace and /tmp are writable"
            else:
                reach = "the workspace is read-only and only /tmp is writable"
            label = (f"sandbox {self.mode} via bubblewrap ({network}): "
                     f"{reach}; credential paths masked and secret "
                     f"environment scrubbed")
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
                       f"{reach}; credential paths denied and secret "
                       f"environment scrubbed"))
        else:
            plan = SandboxPlan(
                mode=self.mode, backend="none", available=False,
                label=(f"sandbox {self.mode} requested but no sandbox "
                       f"backend is available on this platform; commands "
                       f"would run unsandboxed"))
        if self.ask_paths and self.mode != "off":
            pending = len(self.pending_ask_paths())
            plan = SandboxPlan(
                mode=plan.mode, backend=plan.backend,
                available=plan.available,
                label=plan.label + (
                    "; %d sandbox ask path(s) pending approval, "
                    "%d approved" % (pending,
                                     len(self.ask_paths) - pending)))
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
        workspace = _sbpl_string(_posix_path(self.workspace))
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
        # Ask paths: pending entries deny (read+write, or writes
        # only); approved entries outside the workspace get an
        # explicit allow (writes only in workspace-write mode).
        # Credential denies below come after, so they still win
        # over an approved ask path.
        for entry in self.ask_paths:
            target = _sbpl_string(_posix_path(entry.path))
            if entry.path in self._approved_ask:
                lines.append(
                    f"(allow file-read* (subpath \"{target}\") "
                    f"(literal \"{target}\"))")
                if self.mode == "workspace-write":
                    lines.append(
                        f"(allow file-write* (subpath \"{target}\") "
                        f"(literal \"{target}\"))")
            elif entry.access == "write":
                lines.append(
                    f"(deny file-write* (subpath \"{target}\") "
                    f"(literal \"{target}\"))")
            else:
                lines.append(
                    f"(deny file-read* file-write* "
                    f"(subpath \"{target}\") (literal \"{target}\"))")
        # Credential hiding: SBPL is last-match-wins, so these
        # denies come last, after the broad read allow and any
        # workspace write allow, carving the credential stores
        # back out even when the workspace is the home directory.
        for path in credential_paths(
                self.home, self.extra_credential_paths):
            lines.append(
                f"(deny file-read* file-write* "
                f"(subpath \"{_sbpl_string(_posix_path(path))}\") "
                f"(literal \"{_sbpl_string(_posix_path(path))}\"))")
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
        argv += self._ask_path_args()
        # Credential masks last: they win over an approved ask
        # path bind, so approval can never unhide a credential
        # store.
        argv += self._credential_mask_args()
        argv += ["--chdir", self._resolve_cwd(cwd),
                 "--setenv", "HOME", "/tmp",
                 "sh", "-c", command]
        return argv

    def _ask_path_args(self) -> list:
        """Bubblewrap binds/masks for ask paths.

        Pending and visible (under the workspace or a system
        bind): masked like a credential path, or remounted
        read-only for a write-only entry. Pending and not
        visible: nothing to do, it is not mounted. Approved:
        bound in at its real path (writable only in
        workspace-write mode) when it exists; a missing approved
        path is not created as a side effect. An approved path
        already inside the workspace bind needs no extra bind
        unless the mode is read-only and the entry was approved
        for writes, which read-only mode never grants.
        """
        visible_roots = [self.workspace] + [
            path for path in _SYSTEM_DIRS if os.path.exists(path)]
        args = []
        for entry in self.ask_paths:
            path = entry.path
            if path == self.workspace:
                continue
            visible = any(path == root
                          or path.startswith(root + os.sep)
                          for root in visible_roots)
            if path in self._approved_ask:
                if visible or not os.path.exists(path):
                    continue
                if self.mode == "workspace-write":
                    args += ["--bind", path, path]
                else:
                    args += ["--ro-bind", path, path]
            elif visible and os.path.exists(path):
                if entry.access == "write":
                    args += ["--ro-bind", path, path]
                elif os.path.isdir(path):
                    args += ["--tmpfs", path, "--remount-ro", path]
                else:
                    args += ["--ro-bind", "/dev/null", path]
        return args

    def _credential_mask_args(self) -> list:
        """Bubblewrap masks for credential paths in the sandbox view.

        Only paths that would otherwise be visible need masking:
        under the workspace bind or a system bind. A credential
        path elsewhere is simply not mounted. Only existing paths
        are masked, because masking a missing directory would
        create it on the host workspace as a side effect; a
        missing path has nothing to hide.
        """
        visible_roots = [self.workspace] + [
            path for path in _SYSTEM_DIRS if os.path.exists(path)]
        args = []
        for path in credential_paths(
                self.home, self.extra_credential_paths):
            if path == self.workspace:
                continue
            if not any(path == root
                       or path.startswith(root + os.sep)
                       for root in visible_roots):
                continue
            if os.path.isdir(path):
                args += ["--tmpfs", path, "--remount-ro", path]
            elif os.path.exists(path):
                args += ["--ro-bind", "/dev/null", path]
        return args

    def command_env(self, environ=None) -> dict:
        """Environment for a command under this sandbox dial.

        Secret-shaped variables are stripped in every mode
        (Stage 60), including off and including when the backend
        is missing and the command runs unsandboxed with a
        warning label, so no path leaks more than the real
        sandbox would. Mode off keeps HOME and the rest of the
        operator environment; sandbox modes also reset HOME to
        the sandbox tmp. env_passthrough names are exempt.
        """
        if self.mode == "off":
            return strip_secret_env(
                environ, passthrough=self.env_passthrough)
        return scrubbed_env(environ, passthrough=self.env_passthrough)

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


def _posix_path(value: str) -> str:
    """Path as macOS sees it, whatever host generated the profile."""
    text = str(value).replace(os.sep, "/")
    if len(text) > 2 and text[1] == ":" and text[2] == "/":
        text = text[2:]
    return text


def _sbpl_string(value: str) -> str:
    """Escape a path for use inside a quoted SBPL string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')
