"""MCP client basics with deferred tool schemas.

Model Context Protocol servers are configured in settings under
`mcpServers` (name -> {command, args, env}). Settings loading
already drops that key for untrusted workspaces, so a repository
cannot register a server the user never approved. This module is a
stdio JSON-RPC client: newline-delimited JSON, initialize handshake,
tools/list, tools/call. Standard library only.

Deferred schemas are the context point: the session prompt lists
MCP tool names with one-line descriptions, never full schemas. The
model calls the tool_search tool to load a schema on demand; only
then may it call that tool through mcp_call, and every call still
passes exact human approval in the runtime. A server that fails to
start is reported as a warning with its tools absent, never faked.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading

PROTOCOL_VERSION = "2024-11-05"
DEFAULT_TIMEOUT_SECONDS = 20.0


class McpError(RuntimeError):
    pass


class McpServer:
    """One stdio MCP server process, spoken to over JSON-RPC."""

    def __init__(self, name: str, command: str, args=None, env=None,
                 cwd: str = "", timeout: float = DEFAULT_TIMEOUT_SECONDS):
        self.name = name
        self.command = command
        self.args = [str(arg) for arg in (args or [])]
        self.env = {str(k): str(v) for k, v in (env or {}).items()}
        self.cwd = cwd or None
        self.timeout = float(timeout)
        self.process: subprocess.Popen | None = None
        self.tools: list[dict] = []
        self._next_id = 0
        self._lock = threading.Lock()

    def start(self) -> list[dict]:
        """Spawn, handshake, and list tools. Raises McpError."""
        env = dict(os.environ)
        env.update(self.env)
        try:
            self.process = subprocess.Popen(
                [self.command] + self.args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1,
                cwd=self.cwd, env=env)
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
            result = self._request("tools/list", {})
        except McpError:
            self.stop()
            raise
        tools = result.get("tools") if isinstance(result, dict) else None
        self.tools = [tool for tool in (tools or [])
                      if isinstance(tool, dict) and tool.get("name")]
        return self.tools

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        result = self._request("tools/call", {
            "name": tool_name,
            "arguments": arguments or {},
        })
        return result if isinstance(result, dict) else {"result": result}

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

    # -- JSON-RPC plumbing ---------------------------------------------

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
            self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: dict) -> dict:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._send({"jsonrpc": "2.0", "id": request_id,
                        "method": method, "params": params})
            return self._read_response(request_id, method)

    def _read_response(self, request_id: int, method: str) -> dict:
        # Read with a deadline so a hung server cannot hang the agent.
        result_holder: dict = {}

        def reader():
            try:
                while True:
                    line = self.process.stdout.readline()
                    if not line:
                        result_holder["error"] = (
                            "MCP server %s closed the connection during %s"
                            % (self.name, method))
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
                    # Server notifications and unrelated messages are
                    # skipped; Styx does not act on them in Stage 2.
            except Exception as exc:  # reader thread must not die loudly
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
                              error.get("message", error)))
        result = message.get("result")
        return result if isinstance(result, dict) else {}


class McpRegistry:
    """All configured servers plus the deferred-schema state.

    Schemas start deferred. `load_schema` (via the tool_search tool)
    marks a tool as loaded and returns its full schema text; the
    runtime refuses mcp_call for a tool whose schema was never
    loaded, so the model always sees the contract before calling.
    """

    def __init__(self, servers: dict, warnings: list):
        self.servers = servers  # name -> McpServer
        self.warnings = warnings
        self.loaded: set[tuple[str, str]] = set()

    @classmethod
    def from_settings(cls, values: dict, workspace: str,
                      timeout: float = DEFAULT_TIMEOUT_SECONDS) -> "McpRegistry":
        raw = values.get("mcpServers") or values.get("mcp_servers") or {}
        servers: dict[str, McpServer] = {}
        warnings: list[str] = []
        if not isinstance(raw, dict):
            warnings.append("Ignoring mcpServers settings: not an object")
            return cls(servers, warnings)
        for name in sorted(raw):
            spec = raw[name]
            if not isinstance(spec, dict) or not spec.get("command"):
                warnings.append(
                    "Ignoring MCP server %r: needs a command" % name)
                continue
            server = McpServer(
                name=name, command=str(spec["command"]),
                args=spec.get("args") or [], env=spec.get("env") or {},
                cwd=workspace, timeout=timeout)
            try:
                server.start()
            except McpError as exc:
                warnings.append(str(exc))
                continue
            servers[name] = server
        return cls(servers, warnings)

    def tool_index(self) -> list[tuple[str, str, str]]:
        """(server, tool, one-line description) for every tool."""
        index = []
        for server_name in sorted(self.servers):
            for tool in self.servers[server_name].tools:
                description = " ".join(
                    str(tool.get("description") or "").split())[:160]
                index.append((server_name, str(tool["name"]), description))
        return index

    def render_index(self) -> str:
        index = self.tool_index()
        if not index:
            return ""
        lines = ["MCP tools available (schemas deferred). Call the "
                 "tool_search tool with a query to load a tool's full "
                 "schema, then call it through mcp_call. MCP calls "
                 "need exact human approval."]
        for server_name, tool_name, description in index:
            lines.append("- %s/%s: %s" % (server_name, tool_name, description))
        return "\n".join(lines)

    def search(self, query: str) -> list[tuple[str, str]]:
        terms = [term.lower() for term in (query or "").split() if term]
        matches = []
        for server_name, tool_name, description in self.tool_index():
            haystack = ("%s %s %s" % (server_name, tool_name, description)).lower()
            if not terms or any(term in haystack for term in terms):
                matches.append((server_name, tool_name))
        return matches

    def load_schema(self, server_name: str, tool_name: str) -> str:
        server = self.servers.get(server_name)
        if server is None:
            raise ValueError("unknown MCP server %r; available: %s"
                             % (server_name,
                                ", ".join(sorted(self.servers)) or "none"))
        for tool in server.tools:
            if tool.get("name") == tool_name:
                self.loaded.add((server_name, tool_name))
                return ("[MCP schema loaded: %s/%s]\n%s"
                        % (server_name, tool_name,
                           json.dumps(tool, indent=2, sort_keys=True)))
        raise ValueError("unknown MCP tool %r on server %r"
                         % (tool_name, server_name))

    def is_loaded(self, server_name: str, tool_name: str) -> bool:
        return (server_name, tool_name) in self.loaded

    def call(self, server_name: str, tool_name: str,
             arguments: dict) -> dict:
        if not self.is_loaded(server_name, tool_name):
            raise ValueError(
                "MCP tool %s/%s schema is not loaded; call tool_search "
                "first" % (server_name, tool_name))
        server = self.servers[server_name]
        return server.call_tool(tool_name, arguments)

    def stop_all(self) -> None:
        for server in self.servers.values():
            server.stop()
