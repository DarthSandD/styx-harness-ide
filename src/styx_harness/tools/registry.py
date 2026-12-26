"""Tool registry: tools are registered by name, looked up by name.

The runtime never calls a tool by a free-form string from a model
without this lookup. An unknown tool name is a validation error, not
a shell fallback.

Stage 0 adds typed definitions and OpenAI-style schemas, plus a
native registry builder that wires read/edit/write/glob/grep around
one shared FileState and exposes the existing terminal as a bash
tool. BashTool does not bypass policy: the runtime must classify
and approve the exact command before calling execute, exactly as it
did for the terminal tool before.
"""
from __future__ import annotations

from styx_harness.tools.base import Tool, ToolDefinition, ToolResult
from styx_harness.tools.files import (
    EditTool,
    FileState,
    GlobTool,
    GrepTool,
    ReadTool,
    WriteTool,
)
from styx_harness.tools.browser import BrowserOptions, BrowserTool
from styx_harness.tools.computer_use import ComputerOptions, ComputerTool
from styx_harness.tools.lsp_tool import LspTool
from styx_harness.tools.process_tool import ProcessTool
from styx_harness.tools.voice_tool import SpeakTool, TranscribeTool
from styx_harness.tools.web import WebFetchTool, WebOptions, WebSearchTool
from styx_harness.voice import VoiceOptions
from styx_harness.stack import build_stack_tools


class BashTool(Tool):
    """Native bash wrapper around the existing TerminalTool.

    Direct execute is only for the runtime after policy approval.
    This wrapper performs no classification of its own, so it can
    never weaken the policy engine decision.
    """

    name = "bash"
    description = "Run one shell command in the workspace after policy approval. Returns stdout, stderr, exit code, and timing."

    def __init__(self, terminal):
        self.terminal = terminal
        timeout = getattr(terminal, "timeout_seconds", 30.0) or 30.0
        output_cap = getattr(terminal, "max_output_chars", 20000) or 20000
        self.definition = ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_seconds": {"type": "number", "minimum": 0},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            tool_class="external",
            risk_level="medium",
            timeout_seconds=float(timeout),
            output_cap=int(output_cap),
            parallel_safe=False,
            plan_mode_safe=False,
            subagent_inheritable=True,
        )

    def validate(self, args: dict) -> None:
        if not isinstance(args, dict):
            raise ValueError("args must be an object")
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        if "timeout_seconds" in args and args["timeout_seconds"] is not None:
            value = args["timeout_seconds"]
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or value <= 0:
                raise ValueError("timeout_seconds must be a positive number")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))
        timeout = args.get("timeout_seconds")
        try:
            result = self.terminal.execute(
                args["command"],
                timeout_seconds=float(timeout) if timeout is not None else None,
            )
        except TypeError:
            # A terminal-like object with a narrower execute signature.
            result = self.terminal.execute(args["command"])
        except Exception as exc:
            return ToolResult(False, {}, str(exc))
        if hasattr(result, "to_dict"):
            data = result.to_dict()
        elif isinstance(result, dict):
            data = dict(result)
        else:
            data = {"output": str(result)}
        exit_code = data.get("exit_code", 0)
        ok = exit_code == 0
        error = "" if ok else "command exited with code %s" % exit_code
        return ToolResult(ok, data, error)


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self.file_state = None
        self.state = None

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool
        state = getattr(tool, "file_state", None) or getattr(tool, "state", None)
        if state is not None and self.file_state is None:
            self.file_state = state
            self.state = state

    def get(self, name: str) -> Tool:
        if name not in self._tools:
            raise KeyError("unknown tool: %s" % name)
        return self._tools[name]

    def names(self) -> list[str]:
        return sorted(self._tools.keys())

    def definitions(self) -> list[ToolDefinition]:
        out = []
        for name in self.names():
            definition = getattr(self._tools[name], "definition", None)
            if definition is not None:
                out.append(definition)
        return out

    def openai_schemas(self) -> list[dict]:
        return [definition.openai_schema() for definition in self.definitions()]

    def close(self) -> None:
        """Release session resources (browser, processes)."""
        for tool in self._tools.values():
            closer = getattr(tool, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass


def build_native_registry(workspace, terminal, state=None,
                          max_output_chars: int = 20000,
                          web_options: WebOptions | None = None,
                          browser_options: BrowserOptions | None = None,
                          process_enabled: bool = True,
                          stack_options: dict | None = None,
                          voice_options: VoiceOptions | None = None,
                          computer_options: ComputerOptions | None = None) -> ToolRegistry:
    """Build the native registry around one shared FileState.

    Web tools are always registered; whether they may reach the
    network is decided by permission rules, exact approval, the
    sandbox dial (web_options.network_blocked_reason), and the SSRF
    guard, never by hiding the tool from the model.
    """
    shared_state = state if state is not None else FileState()
    registry = ToolRegistry()
    registry.file_state = shared_state
    registry.state = shared_state
    for tool in (
        ReadTool(workspace, shared_state, max_output_chars),
        EditTool(workspace, shared_state, max_output_chars),
        WriteTool(workspace, shared_state, max_output_chars),
        GlobTool(workspace, shared_state, max_output_chars),
        GrepTool(workspace, shared_state, max_output_chars),
    ):
        registry.register(tool)
    registry.register(LspTool(workspace, max_output_chars))
    if terminal is not None:
        registry.register(BashTool(terminal))
    options = web_options or WebOptions(max_output_chars=max_output_chars)
    registry.register(WebFetchTool(options))
    registry.register(WebSearchTool(options))
    # Stage 7 computer use. The browser tool is registered whenever
    # browser_options is given; whether a browser binary exists is
    # reported honestly by the tool, never hidden from the model.
    if browser_options is not None:
        registry.register(BrowserTool(browser_options))
    # OS computer use is opt-in (computer_options given): it drives
    # the real desktop at high risk, so it is never advertised by
    # default. Availability is reported honestly by status.
    if computer_options is not None:
        registry.register(ComputerTool(computer_options))
    if terminal is not None and process_enabled:
        registry.register(ProcessTool(terminal, max_output_chars))
    # Stage 9 voice seam. Registered even when unconfigured, so
    # the model gets the honest not-configured error and the
    # operator hint instead of a missing tool.
    if voice_options is not None:
        registry.register(SpeakTool(voice_options))
        registry.register(TranscribeTool(voice_options))
    # Stage 8 wrapper stack: todo, goal, artifact, notify, connector.
    if stack_options:
        for tool in build_stack_tools(
                getattr(workspace, "root", workspace), stack_options["data_dir"],
                stack_options.get("styx_home", ""),
                stack_options.get("session_id", ""),
                cron_dir=stack_options.get("cron_dir", ""),
                profile=stack_options.get("profile", "default")):
            registry.register(tool)
    return registry
