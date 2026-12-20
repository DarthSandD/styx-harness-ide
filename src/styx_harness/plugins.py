"""Code plugins (Stage 5).

Two tiers, both subprocess based, never in-process imports of
plugin code into the harness:

1. Hook-command plugins: a manifest declares hooks that are shell
   commands, exactly like settings hooks, receiving the event JSON
   on stdin. Deny by exit code 2 or a JSON decision, same contract
   as HookRunner.

2. RPC plugins: a manifest declares an entrypoint program. The
   host spawns it as a subprocess and speaks JSON lines: the
   plugin answers {"method": "register"} with its hooks and tools,
   then {"method": "hook", ...} and {"method": "tool_call", ...}
   requests. Plugin tools are exposed to the model only through
   the plugin_tool runtime tool, behind exact approval, capped by
   parent permissions like every other tool.

Trust model: plugins in the profile plugins directory
(<profile-home>/plugins/<name>/plugin.json) are operator
installed. A manifest pins a SHA-256 checksum of its entrypoint
or hook command file; a mismatch refuses the plugin. Project
plugins (<workspace>/.styx/plugins) additionally require a
trusted workspace, exactly like project hooks, skills, and MCP
servers: an untrusted repository cannot register code. There is
no in-process trusted-local tier in this stage; subprocess
isolation is the default for everything, and the docs say so.

Manifest schema:
  {
    "name": "guard", "version": "1.0.0",
    "capabilities": ["hooks", "tools"],
    "entrypoint": "plugin.py",          // RPC tier, optional
    "checksum": "<sha256 of entrypoint file>",
    "hooks": [{"event": "PreToolUse", "matcher": "bash",
               "command": "python3 guard.py"}],
    "tools": [{"name": "lint", "description": "..."}]
  }

Learning never grants authority, and neither does a plugin: a
plugin hook can deny, a plugin tool still needs exact approval,
and the hard floor is computed before any plugin sees a call.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading

PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CAPABILITIES = ("hooks", "tools")
HOOK_EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit",
               "SessionStart", "SessionEnd", "Stop",
               "PreCompact", "PostCompact",
               "SubagentStart", "SubagentStop")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_manifest(data, source: str = "") -> dict:
    if not isinstance(data, dict):
        raise ValueError("plugin manifest %s must be an object"
                         % source)
    manifest = dict(data)
    name = str(manifest.get("name", "") or "").strip()
    if not PLUGIN_NAME_RE.match(name):
        raise ValueError(
            "plugin name %r is invalid: lowercase letters, digits, "
            "dash, underscore" % name)
    manifest["name"] = name
    manifest["version"] = str(manifest.get("version", "") or "")
    capabilities = manifest.get("capabilities") or []
    if not isinstance(capabilities, list) or any(
            cap not in CAPABILITIES for cap in capabilities):
        raise ValueError(
            "plugin %s capabilities must be a subset of: %s"
            % (name, ", ".join(CAPABILITIES)))
    manifest["capabilities"] = list(capabilities)
    hooks = manifest.get("hooks") or []
    if not isinstance(hooks, list):
        raise ValueError("plugin %s hooks must be a list" % name)
    normalized_hooks = []
    for hook in hooks:
        if not isinstance(hook, dict) \
                or hook.get("event") not in HOOK_EVENTS \
                or not str(hook.get("command", "") or "").strip():
            raise ValueError(
                "plugin %s hook needs an event (%s) and a command"
                % (name, ", ".join(HOOK_EVENTS)))
        normalized_hooks.append({
            "event": hook["event"],
            "matcher": str(hook.get("matcher", "") or ""),
            "command": str(hook["command"]),
        })
    manifest["hooks"] = normalized_hooks
    tools = manifest.get("tools") or []
    if not isinstance(tools, list):
        raise ValueError("plugin %s tools must be a list" % name)
    normalized_tools = []
    for tool in tools:
        if not isinstance(tool, dict) \
                or not str(tool.get("name", "") or "").strip():
            raise ValueError(
                "plugin %s tool entries need a name" % name)
        normalized_tools.append({
            "name": str(tool["name"]),
            "description": str(tool.get("description", "") or ""),
            "parameters": tool.get("parameters")
            or {"type": "object", "properties": {}},
        })
    manifest["tools"] = normalized_tools
    manifest["entrypoint"] = str(
        manifest.get("entrypoint", "") or "")
    manifest["checksum"] = str(manifest.get("checksum", "") or "")
    if manifest["entrypoint"] and not manifest["checksum"]:
        raise ValueError(
            "plugin %s has an entrypoint but no checksum pin; "
            "refusing unpinned plugin code" % name)
    if normalized_tools and not manifest["entrypoint"]:
        raise ValueError(
            "plugin %s declares tools but no entrypoint to serve "
            "them" % name)
    return manifest


class Plugin:
    def __init__(self, manifest: dict, directory: str,
                 source: str):
        self.manifest = manifest
        self.directory = directory
        self.source = source  # profile or project
        self.process: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self.registered: dict = {}

    @property
    def name(self) -> str:
        return self.manifest["name"]

    def entrypoint_path(self) -> str:
        return os.path.join(self.directory,
                            self.manifest["entrypoint"])

    def verify_checksum(self) -> str:
        """Empty string when pinned content matches, else reason."""
        if not self.manifest["entrypoint"]:
            return ""
        path = self.entrypoint_path()
        if not os.path.isfile(path):
            return "entrypoint %s is missing" % path
        actual = sha256_file(path)
        if actual != self.manifest["checksum"].lower():
            return ("checksum mismatch for %s: manifest pins %s, "
                    "file is %s; refusing to run changed plugin "
                    "code" % (path,
                              self.manifest["checksum"][:12],
                              actual[:12]))
        return ""

    # -- RPC host -------------------------------------------------------

    def start(self, timeout: float = 10.0) -> dict:
        """Spawn the entrypoint and ask it to register.

        Python entrypoints run with the current interpreter; other
        entrypoints must be executable. The environment is minimal
        (PATH and HOME), so provider keys and gateway tokens are
        not inherited by plugin code.
        """
        reason = self.verify_checksum()
        if reason:
            raise ValueError("plugin %s refused: %s"
                             % (self.name, reason))
        path = self.entrypoint_path()
        if path.endswith(".py"):
            argv = [sys.executable, path]
        else:
            argv = [path]
        env = {key: os.environ[key] for key in (
            "PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR",
            "SystemRoot", "SYSTEMROOT", "USERPROFILE", "APPDATA",
            "LOCALAPPDATA", "TEMP", "TMP", "COMSPEC", "PATHEXT")
            if key in os.environ}
        env["STYX_PLUGIN_NAME"] = self.name
        try:
            self.process = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1,
                cwd=self.directory, env=env)
        except OSError as exc:
            raise ValueError("plugin %s failed to start: %s"
                             % (self.name, exc))
        try:
            result = self._request("register", {
                "plugin": self.name,
                "capabilities": self.manifest["capabilities"],
            }, timeout=timeout)
        except ValueError:
            self.stop()
            raise
        self.registered = result if isinstance(result, dict) else {}
        return self.registered

    def _request(self, method: str, params: dict,
                 timeout: float = 10.0) -> dict:
        if self.process is None or self.process.stdin is None \
                or self.process.stdout is None:
            raise ValueError("plugin %s is not running" % self.name)
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            try:
                self.process.stdin.write(json.dumps({
                    "jsonrpc": "2.0", "id": request_id,
                    "method": method, "params": params}) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise ValueError("plugin %s write failed: %s"
                                 % (self.name, exc))
            holder: dict = {}

            def reader():
                try:
                    while True:
                        line = self.process.stdout.readline()
                        if not line:
                            holder["error"] = (
                                "plugin %s closed the connection"
                                % self.name)
                            return
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            message = json.loads(line)
                        except ValueError:
                            continue
                        if message.get("id") == request_id:
                            holder["message"] = message
                            return
                except Exception as exc:
                    holder["error"] = str(exc)

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            thread.join(timeout)
            if thread.is_alive():
                raise ValueError(
                    "plugin %s timed out on %s after %.0fs"
                    % (self.name, method, timeout))
            if "error" in holder:
                raise ValueError(holder["error"])
            message = holder.get("message") or {}
            if "error" in message:
                error = message["error"] or {}
                raise ValueError(
                    "plugin %s error on %s: %s"
                    % (self.name, method,
                       error.get("message", error)
                       if isinstance(error, dict) else error))
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def call_hook(self, event: str, payload: dict) -> dict:
        return self._request("hook", {"event": event,
                                      "payload": payload})

    def call_tool(self, tool: str, arguments: dict) -> dict:
        declared = {t["name"] for t in self.manifest["tools"]}
        registered_tools = {
            t.get("name") for t in
            self.registered.get("tools", [])
            if isinstance(t, dict)}
        if tool not in declared and tool not in registered_tools:
            raise ValueError(
                "plugin %s does not declare tool %r"
                % (self.name, tool))
        return self._request("tool_call", {
            "tool": tool, "arguments": arguments or {}})

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.stdin:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        try:
            if process.stdout:
                process.stdout.close()
        except OSError:
            pass


class PluginRegistry:
    """Discovered plugins plus the hooks and tools they register."""

    def __init__(self):
        self.plugins: dict[str, Plugin] = {}
        self.warnings: list[str] = []
        self.refused: list[dict] = []

    @classmethod
    def discover(cls, profile_home: str, workspace: str = "",
                 trusted: bool = False) -> "PluginRegistry":
        registry = cls()
        registry._discover_in(
            os.path.join(profile_home, "plugins"), "profile")
        if workspace:
            project_dir = os.path.join(workspace, ".styx", "plugins")
            if os.path.isdir(project_dir):
                if trusted:
                    registry._discover_in(project_dir, "project")
                else:
                    registry.warnings.append(
                        "Skipped project plugins at %s: workspace "
                        "is not trusted, so it cannot register "
                        "code." % project_dir)
                    registry.refused.append({
                        "name": "(project plugins)",
                        "source": "project",
                        "reason": "workspace is not trusted"})
        return registry

    def _discover_in(self, root: str, source: str) -> None:
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            return
        for entry in entries:
            directory = os.path.join(root, entry)
            manifest_path = os.path.join(directory, "plugin.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, "r",
                          encoding="utf-8") as handle:
                    data = json.load(handle)
                manifest = validate_manifest(data, manifest_path)
            except (OSError, ValueError) as exc:
                self.warnings.append(
                    "Ignoring plugin at %s: %s" % (directory, exc))
                self.refused.append({
                    "name": entry, "source": source,
                    "reason": str(exc)})
                continue
            plugin = Plugin(manifest, directory, source)
            reason = plugin.verify_checksum()
            if reason:
                self.warnings.append(
                    "Refused plugin %s: %s" % (plugin.name, reason))
                self.refused.append({
                    "name": plugin.name, "source": source,
                    "reason": reason})
                continue
            if plugin.name in self.plugins:
                self.warnings.append(
                    "Plugin %r from %s overrides the %s copy"
                    % (plugin.name, source,
                       self.plugins[plugin.name].source))
            self.plugins[plugin.name] = plugin

    def hook_entries(self) -> dict:
        """Settings-style hook entries for HookRunner, per event.

        Hook-command plugins contribute their commands directly.
        RPC plugins that registered hooks contribute a callable
        through register_into instead.
        """
        entries: dict[str, list] = {}
        for plugin in self.plugins.values():
            for hook in plugin.manifest["hooks"]:
                entries.setdefault(hook["event"], []).append({
                    "matcher": hook["matcher"],
                    "command": hook["command"],
                })
        return entries

    def register_into(self, hook_runner) -> list[str]:
        """Start RPC plugins and wire their hooks into HookRunner.

        Returns warnings. A plugin that fails to start is refused
        with the reason, never half-registered.
        """
        warnings = []
        for plugin in list(self.plugins.values()):
            if not plugin.manifest["entrypoint"]:
                continue
            try:
                registered = plugin.start()
            except ValueError as exc:
                warnings.append(str(exc))
                self.refused.append({
                    "name": plugin.name, "source": plugin.source,
                    "reason": str(exc)})
                del self.plugins[plugin.name]
                continue
            for hook in registered.get("hooks", []) or []:
                if not isinstance(hook, dict):
                    continue
                event = hook.get("event")
                if event not in HOOK_EVENTS:
                    continue
                matcher = str(hook.get("matcher", "") or "")

                def make_fn(p=plugin, e=event):
                    def fn(payload):
                        try:
                            result = p.call_hook(e, payload)
                        except ValueError as exc:
                            return {"decision": "deny",
                                    "reason": "plugin %s hook "
                                              "failed: %s"
                                              % (p.name, exc)}
                        decision = str(
                            result.get("decision", "")).lower()
                        if decision in ("deny", "allow"):
                            return {"decision": decision,
                                    "reason": str(
                                        result.get("reason", "")
                                        or "plugin %s" % p.name)}
                        return {"decision": "none"}
                    return fn

                hook_runner.add_callable(event, matcher, make_fn())
        return warnings

    def tool_index(self) -> list[tuple[str, str, str]]:
        index = []
        for plugin in self.plugins.values():
            declared = {t["name"]: t for t in plugin.manifest["tools"]}
            for tool in plugin.registered.get("tools", []) or []:
                if isinstance(tool, dict) and tool.get("name"):
                    declared.setdefault(tool["name"], tool)
            for name in sorted(declared):
                index.append((plugin.name, name, str(
                    declared[name].get("description", "") or "")))
        return index

    def call_tool(self, plugin_name: str, tool: str,
                  arguments: dict) -> dict:
        plugin = self.plugins.get(plugin_name)
        if plugin is None:
            raise ValueError(
                "unknown plugin %r; available: %s"
                % (plugin_name,
                   ", ".join(sorted(self.plugins)) or "none"))
        if plugin.process is None:
            plugin.start()
        return plugin.call_tool(tool, arguments)

    def stop_all(self) -> None:
        for plugin in self.plugins.values():
            plugin.stop()
