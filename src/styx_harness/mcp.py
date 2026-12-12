"""MCP client: deferred schemas, full scopes and limits (Stage 5).

Model Context Protocol servers are configured in settings under
`mcpServers` (name -> spec). Three scopes exist, mirroring
settings scopes: user (the profile home settings.json), project
(<workspace>/.styx/settings.json), and local
(<workspace>/.styx/settings.local.json). Precedence is whole-entry:
a local entry replaces a project or user entry of the same name
entirely, never merges fields. Project and local servers require
a trusted workspace; settings loading already drops them for
untrusted workspaces, and the registry refuses them again as
defense in depth, because a repository must not register a server
the user never approved.

Transports:
  stdio  newline-delimited JSON-RPC to a spawned process.
  http   streamable HTTP JSON-RPC over urllib: POST one request,
         accept application/json or text/event-stream replies,
         carry the Mcp-Session-Id header when the server issues
         one. Auth headers come from environment variables named
         in headers_env; token values never live in settings.

Per-server limits, all operator configured:
  allow_tools / deny_tools   tool filtering, deny wins; a denied
                             tool is absent from the index and
                             refused on call
  timeout_seconds            per-request deadline
  max_output_chars           serialized result cap, truncated
                             with a visible marker
  rate_limit_per_minute      sliding-window call cap, 0 = no cap
  env / env_from / env_allowlist
                             stdio environment filtering. Only
                             PATH, HOME, LANG, and declared names
                             pass through; provider keys and
                             gateway tokens are never inherited by
                             default. env sets literal values,
                             env_from maps a variable name to the
                             environment variable to read it from,
                             so secrets stay out of settings files.

Deferred schemas are the context point, unchanged from Stage 2:
the session prompt lists MCP tool names with one-line
descriptions, never full schemas. The model calls tool_search to
load a schema on demand; only then may it call that tool through
mcp_call, and every call still passes exact human approval in the
runtime. A server that fails to start is reported as a warning
with its tools absent, never faked.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2024-11-05"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_OUTPUT_CHARS = 20000
BASE_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TERM",
                      "TMPDIR", "SystemRoot", "SYSTEMROOT",
                      "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                      "TEMP", "TMP", "COMSPEC", "PATHEXT")
SCOPES = ("user", "project", "local")


class McpError(RuntimeError):
    pass


def _spec_limits(spec: dict) -> dict:
    return {
        "allow_tools": [str(t) for t in spec.get("allow_tools", [])],
        "deny_tools": [str(t) for t in spec.get("deny_tools", [])],
        "timeout": float(spec.get("timeout_seconds",
                                  DEFAULT_TIMEOUT_SECONDS)
                         or DEFAULT_TIMEOUT_SECONDS),
        "max_output_chars": int(
            spec.get("max_output_chars", DEFAULT_MAX_OUTPUT_CHARS)
            or DEFAULT_MAX_OUTPUT_CHARS),
        "rate_limit_per_minute": int(
            spec.get("rate_limit_per_minute", 0) or 0),
    }


class _ServerBase:
    """Shared filtering, rate limiting, and output capping."""

    transport = "stdio"

    def _init_limits(self, spec: dict, scope: str):
        limits = _spec_limits(spec)
        self.scope = scope
        self.allow_tools = limits["allow_tools"]
        self.deny_tools = limits["deny_tools"]
        self.timeout = limits["timeout"]
        self.max_output_chars = limits["max_output_chars"]
        self.rate_limit_per_minute = limits["rate_limit_per_minute"]
        self.tools: list[dict] = []
        self._call_times: list[float] = []
        self._rate_lock = threading.Lock()

    def _filter_tools(self, tools) -> list[dict]:
        kept = []
        for tool in tools or []:
            if not isinstance(tool, dict) or not tool.get("name"):
                continue
            name = str(tool["name"])
            if name in self.deny_tools:
                continue
            if self.allow_tools and name not in self.allow_tools:
                continue
            kept.append(tool)
        return kept

    def _check_call_allowed(self, tool_name: str) -> None:
        if tool_name in self.deny_tools:
            raise McpError(
                "MCP tool %s/%s is denied by server configuration"
                % (self.name, tool_name))
        if self.allow_tools and tool_name not in self.allow_tools:
            raise McpError(
                "MCP tool %s/%s is not in the server allow list"
                % (self.name, tool_name))
        if self.rate_limit_per_minute:
            now = time.monotonic()
            with self._rate_lock:
                self._call_times = [
                    t for t in self._call_times if now - t < 60.0]
                if len(self._call_times) >= \
                        self.rate_limit_per_minute:
                    raise McpError(
                        "MCP server %s rate limit reached (%d "
                        "calls per minute); call refused"
                        % (self.name, self.rate_limit_per_minute))
                self._call_times.append(now)

    def _cap_result(self, result: dict) -> dict:
        serialized = json.dumps(result, default=str)
        if len(serialized) <= self.max_output_chars:
            return result
        return {
            "content": [{
                "type": "text",
                "text": serialized[:self.max_output_chars]
                + "\n[output truncated at %d chars by MCP "
                  "server limit]" % self.max_output_chars,
            }],
            "isError": False,
            "truncated": True,
        }

    def health(self) -> dict:
        started = time.monotonic()
        try:
            tools = self.refresh_tools()
            return {
                "name": self.name, "scope": self.scope,
                "transport": self.transport, "ok": True,
                "tools": [str(t["name"]) for t in tools],
                "error": "",
                "latency_ms": int(
                    (time.monotonic() - started) * 1000),
            }
        except McpError as exc:
            return {
                "name": self.name, "scope": self.scope,
                "transport": self.transport, "ok": False,
                "tools": [], "error": str(exc),
                "latency_ms": int(
                    (time.monotonic() - started) * 1000),
            }


class McpServer(_ServerBase):
    """One stdio MCP server process, spoken to over JSON-RPC."""

    transport = "stdio"

    def __init__(self, name: str, command: str, args=None, env=None,
                 cwd: str = "",
                 timeout: float = DEFAULT_TIMEOUT_SECONDS,
                 spec: dict | None = None, scope: str = "user"):
        self.name = name
        self.command = command
        self.args = [str(arg) for arg in (args or [])]
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.cwd = cwd or None
        spec = dict(spec or {})
        if timeout != DEFAULT_TIMEOUT_SECONDS:
            spec.setdefault("timeout_seconds", timeout)
        self._init_limits(spec, scope)
        self.env_from = {str(k): str(v) for k, v in
                         (spec.get("env_from") or {}).items()}
        self.env_allowlist = [str(item) for item in
                              spec.get("env_allowlist", [])]
        self.process: subprocess.Popen | None = None
        self._next_id = 0
        self._lock = threading.Lock()

    def child_env(self) -> dict:
        """Filtered environment: declared names only, no secrets
        inherited by default."""
        env = {}
        for name in BASE_ENV_ALLOWLIST + tuple(self.env_allowlist):
            if name in os.environ:
                env[name] = os.environ[name]
        env.update(self.env)
        for target, source in self.env_from.items():
            if source in os.environ:
                env[target] = os.environ[source]
        return env

    def start(self) -> list[dict]:
        """Spawn, handshake, and list tools. Raises McpError."""
        try:
            self.process = subprocess.Popen(
                [self.command] + self.args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1,
                cwd=self.cwd, env=self.child_env())
        except OSError as exc:
            raise McpError("MCP server %s failed to start: %s"
                           % (self.name, exc))
        try:
            self._request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "styx", "version": "0.1"},
            })
            self._notify("notifications/initialized", {})
            self.tools = self.refresh_tools()
        except McpError:
            self.stop()
            raise
        return self.tools

    def refresh_tools(self) -> list[dict]:
        result = self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) \
            else None
        self.tools = self._filter_tools(tools)
        return self.tools

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        self._check_call_allowed(tool_name)
        result = self._request("tools/call", {
            "name": tool_name,
            "arguments": arguments or {},
        })
        return self._cap_result(
            result if isinstance(result, dict)
            else {"result": result})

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

    def _send(self, payload: dict) -> None:
        if self.process is None or self.process.stdin is None:
            raise McpError("MCP server %s is not running" % self.name)
        try:
            self.process.stdin.write(json.dumps(payload) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise McpError("MCP server %s write failed: %s"
                           % (self.name, exc))

    def _notify(self, method: str, params: dict) -> None:
        with self._lock:
            self._send({"jsonrpc": "2.0", "method": method,
                        "params": params})

    def _request(self, method: str, params: dict) -> dict:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._send({"jsonrpc": "2.0", "id": request_id,
                        "method": method, "params": params})
            return self._read_response(request_id, method)

    def _read_response(self, request_id: int, method: str) -> dict:
        result_holder: dict = {}

        def reader():
            try:
                while True:
                    line = self.process.stdout.readline()
                    if not line:
                        result_holder["error"] = (
                            "MCP server %s closed the connection "
                            "during %s" % (self.name, method))
                        return
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if message.get("id") == request_id:
                        result_holder["message"] = message
                        return
            except Exception as exc:
                result_holder["error"] = str(exc)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        thread.join(self.timeout)
        if thread.is_alive():
            raise McpError("MCP server %s timed out on %s after %.0fs"
                           % (self.name, method, self.timeout))
        if "error" in result_holder:
            raise McpError(result_holder["error"])
        message = result_holder.get("message") or {}
        if "error" in message:
            error = message["error"] or {}
            raise McpError("MCP server %s error on %s: %s"
                           % (self.name, method,
                              error.get("message", error)
                              if isinstance(error, dict) else error))
        result = message.get("result")
        return result if isinstance(result, dict) else {}


class HttpMcpServer(_ServerBase):
    """Streamable HTTP MCP server over urllib.

    One POST per JSON-RPC request. Replies may be plain JSON or
    an SSE stream (text/event-stream) carrying the response as a
    data event; both are parsed. The Mcp-Session-Id response
    header, when issued, is replayed on later requests. Auth
    headers are read from environment variables named in
    headers_env at request time and never logged.
    """

    transport = "http"

    def __init__(self, name: str, url: str, spec: dict | None = None,
                 scope: str = "user"):
        self.name = name
        self.url = str(url)
        spec = dict(spec or {})
        self._init_limits(spec, scope)
        self.headers = {str(k): str(v) for k, v in
                        (spec.get("headers") or {}).items()}
        self.headers_env = {str(k): str(v) for k, v in
                            (spec.get("headers_env") or {}).items()}
        self.session_id = ""
        self._next_id = 0
        self._lock = threading.Lock()

    def start(self) -> list[dict]:
        self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "styx", "version": "0.1"},
        })
        try:
            self._notify("notifications/initialized", {})
        except McpError:
            pass
        self.tools = self.refresh_tools()
        return self.tools

    def refresh_tools(self) -> list[dict]:
        result = self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) \
            else None
        self.tools = self._filter_tools(tools)
        return self.tools

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        self._check_call_allowed(tool_name)
        result = self._request("tools/call", {
            "name": tool_name,
            "arguments": arguments or {},
        })
        return self._cap_result(
            result if isinstance(result, dict)
            else {"result": result})

    def stop(self) -> None:
        self.session_id = ""

    def _request_headers(self) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.headers)
        for header, env_name in self.headers_env.items():
            value = os.environ.get(env_name, "")
            if value:
                headers[header] = value
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _notify(self, method: str, params: dict) -> None:
        self._post({"jsonrpc": "2.0", "method": method,
                    "params": params}, expect_response=False)

    def _request(self, method: str, params: dict) -> dict:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
        message = self._post({
            "jsonrpc": "2.0", "id": request_id,
            "method": method, "params": params},
            expect_response=True)
        if message is None:
            raise McpError(
                "MCP server %s returned no response to %s"
                % (self.name, method))
        if "error" in message:
            error = message["error"] or {}
            raise McpError("MCP server %s error on %s: %s"
                           % (self.name, method,
                              error.get("message", error)
                              if isinstance(error, dict) else error))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _post(self, payload: dict, expect_response: bool):
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"),
            headers=self._request_headers(), method="POST")
        try:
            with urllib.request.urlopen(
                    request, timeout=self.timeout) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    self.session_id = session
                content_type = response.headers.get(
                    "Content-Type", "")
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise McpError(
                "MCP server %s HTTP %d on %s"
                % (self.name, exc.code, payload.get("method", "")))
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise McpError(
                "MCP server %s unreachable: %s" % (self.name, reason))
        if not expect_response or not body.strip():
            return None
        if "text/event-stream" in content_type:
            for line in body.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if not data:
                        continue
                    try:
                        message = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and \
                            message.get("id") == payload.get("id"):
                        return message
            raise McpError(
                "MCP server %s SSE reply carried no response to %s"
                % (self.name, payload.get("method", "")))
        try:
            message = json.loads(body)
        except ValueError:
            raise McpError(
                "MCP server %s returned invalid JSON" % self.name)
        return message if isinstance(message, dict) else {}


def merge_scopes(scopes: dict) -> dict:
    """Whole-entry precedence: local over project over user.

    Returns name -> (scope, spec).
    """
    merged: dict[str, tuple[str, dict]] = {}
    for scope in SCOPES:
        entries = (scopes or {}).get(scope) or {}
        if not isinstance(entries, dict):
            continue
        for name, spec in entries.items():
            if isinstance(spec, dict):
                merged[str(name)] = (scope, spec)
    return merged


def build_server(name: str, spec: dict, workspace: str,
                 scope: str = "user",
                 timeout: float = DEFAULT_TIMEOUT_SECONDS):
    """Construct (not start) one server from its spec."""
    transport = str(spec.get("type", "") or "").lower()
    if transport in ("http", "streamable-http", "sse") \
            or spec.get("url"):
        if not spec.get("url"):
            raise McpError(
                "MCP server %r is http but has no url" % name)
        return HttpMcpServer(name, str(spec["url"]), spec=spec,
                             scope=scope)
    if not spec.get("command"):
        raise McpError(
            "MCP server %r needs a command (stdio) or a url (http)"
            % name)
    return McpServer(
        name=name, command=str(spec["command"]),
        args=spec.get("args") or [], env=spec.get("env") or {},
        cwd=workspace, timeout=timeout, spec=spec, scope=scope)


class McpRegistry:
    """All configured servers plus the deferred-schema state.

    Schemas start deferred. load_schema (via the tool_search
    tool) marks a tool as loaded and returns its full schema text;
    the runtime refuses mcp_call for a tool whose schema was never
    loaded, so the model always sees the contract before calling.
    """

    def __init__(self, servers: dict, warnings: list, owned: bool = True):
        self.servers = servers
        self.warnings = warnings
        self.loaded: set[tuple[str, str]] = set()
        # A child view shares the parent server processes but does
        # not own them: closing the child must not stop servers the
        # parent still uses.
        self.owned = owned

    def child_view(self) -> "McpRegistry":
        """Same servers, fresh deferred-schema state, not owned.

        Subagents inherit MCP access through this view: schemas are
        deferred again for the child, so it must tool_search before
        mcp_call, and every call still needs exact approval routed
        to the parent human.
        """
        return McpRegistry(dict(self.servers), list(self.warnings),
                           owned=False)

    @classmethod
    def from_settings(cls, values: dict, workspace: str,
                      timeout: float = DEFAULT_TIMEOUT_SECONDS
                      ) -> "McpRegistry":
        raw = values.get("mcpServers") or values.get("mcp_servers") \
            or {}
        return cls.from_scopes({"user": raw}, workspace,
                               trusted=True, timeout=timeout)

    @classmethod
    def from_scopes(cls, scopes: dict, workspace: str,
                    trusted: bool = False,
                    timeout: float = DEFAULT_TIMEOUT_SECONDS,
                    start: bool = True) -> "McpRegistry":
        merged = merge_scopes(scopes)
        servers: dict = {}
        warnings: list[str] = []
        for name in sorted(merged):
            scope, spec = merged[name]
            if scope in ("project", "local") and not trusted:
                warnings.append(
                    "Refused MCP server %r from %s settings: "
                    "workspace is not trusted, so it cannot "
                    "register servers" % (name, scope))
                continue
            try:
                server = build_server(name, spec, workspace,
                                      scope=scope, timeout=timeout)
            except McpError as exc:
                warnings.append(str(exc))
                continue
            if start:
                try:
                    server.start()
                except McpError as exc:
                    warnings.append(str(exc))
                    continue
            servers[name] = server
        return cls(servers, warnings)

    def tool_index(self) -> list[tuple[str, str, str]]:
        index = []
        for server_name in sorted(self.servers):
            for tool in self.servers[server_name].tools:
                description = " ".join(
                    str(tool.get("description") or "").split())[:160]
                index.append((server_name, str(tool["name"]),
                               description))
        return index

    def render_index(self) -> str:
        index = self.tool_index()
        if not index:
            return ""
        lines = ["MCP tools available (schemas deferred). Call the "
                 "tool_search tool with a query to load a tool's "
                 "full schema, then call it through mcp_call. MCP "
                 "calls need exact human approval."]
        for server_name, tool_name, description in index:
            lines.append("- %s/%s: %s"
                         % (server_name, tool_name, description))
        return "\n".join(lines)

    def search(self, query: str) -> list[tuple[str, str]]:
        terms = [term.lower() for term in (query or "").split()
                 if term]
        matches = []
        for server_name, tool_name, description in self.tool_index():
            haystack = ("%s %s %s" % (server_name, tool_name,
                                      description)).lower()
            if not terms or any(term in haystack for term in terms):
                matches.append((server_name, tool_name))
        return matches

    def load_schema(self, server_name: str, tool_name: str) -> str:
        server = self.servers.get(server_name)
        if server is None:
            raise ValueError("unknown MCP server %r; available: %s"
                             % (server_name,
                                ", ".join(sorted(self.servers))
                                or "none"))
        for tool in server.tools:
            if tool.get("name") == tool_name:
                self.loaded.add((server_name, tool_name))
                return ("[MCP schema loaded: %s/%s]\n%s"
                        % (server_name, tool_name,
                           json.dumps(tool, indent=2,
                                      sort_keys=True)))
        raise ValueError("unknown MCP tool %r on server %r"
                         % (tool_name, server_name))

    def is_loaded(self, server_name: str, tool_name: str) -> bool:
        return (server_name, tool_name) in self.loaded

    def call(self, server_name: str, tool_name: str,
             arguments: dict) -> dict:
        if not self.is_loaded(server_name, tool_name):
            raise ValueError(
                "MCP tool %s/%s schema is not loaded; call "
                "tool_search first" % (server_name, tool_name))
        server = self.servers[server_name]
        return server.call_tool(tool_name, arguments)

    def health(self) -> list[dict]:
        return [self.servers[name].health()
                for name in sorted(self.servers)]

    def describe(self) -> list[dict]:
        rows = []
        for name in sorted(self.servers):
            server = self.servers[name]
            rows.append({
                "name": name,
                "scope": server.scope,
                "transport": server.transport,
                "tools": [str(t["name"]) for t in server.tools],
                "allow_tools": list(server.allow_tools),
                "deny_tools": list(server.deny_tools),
                "timeout_seconds": server.timeout,
                "max_output_chars": server.max_output_chars,
                "rate_limit_per_minute":
                    server.rate_limit_per_minute,
            })
        return rows

    def stop_all(self) -> None:
        if not self.owned:
            return
        for server in self.servers.values():
            server.stop()
