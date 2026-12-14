"""speak / transcribe tools over the voice seam (voice.py).

Both tools execute an operator-configured command, so the
runtime gates them like other external actions: exact approval,
blocked in plan/observe mode. Audio files stay inside the
workspace. When no command is configured the tools return the
honest not-configured error instead of pretending.
"""
from __future__ import annotations

import os

from styx_harness.tools.base import Tool, ToolDefinition, ToolResult
from styx_harness.voice import CommandVoiceProvider, VoiceError


def _resolve_in_workspace(workspace: str, raw_path: str) -> str:
    root = os.path.abspath(workspace)
    resolved = os.path.abspath(os.path.join(root, raw_path)) \
        if not os.path.isabs(raw_path) else os.path.abspath(raw_path)
    try:
        inside = os.path.commonpath([resolved, root]) == root
    except ValueError:
        inside = False
    if not inside:
        raise VoiceError(
            "blocked_path",
            "audio paths are limited to the workspace: %s" % raw_path)
    return resolved


class SpeakTool(Tool):
    name = "speak"
    description = (
        "Speak text aloud (or write it to an audio file) through "
        "the operator-configured TTS command. Needs exact human "
        "approval. Errors honestly when TTS is not configured.")

    def __init__(self, options, provider=None):
        self.options = options
        self.provider = provider or CommandVoiceProvider(options)
        self.definition = ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "output_path": {
                        "type": "string",
                        "description": "workspace audio file to "
                                       "write, when the TTS "
                                       "command uses {out}"},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            tool_class="external",
            risk_level="medium",
            timeout_seconds=float(options.timeout_seconds),
            output_cap=20000,
            parallel_safe=False,
            plan_mode_safe=False,
            # Speaking is a parent-surface action; children do
            # not inherit it.
            subagent_inheritable=False,
        )

    def validate(self, args: dict) -> None:
        if not isinstance(args, dict):
            raise ValueError("args must be an object")
        if not str(args.get("text") or "").strip():
            raise ValueError("speak needs text")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
            out_path = ""
            if args.get("output_path"):
                out_path = _resolve_in_workspace(
                    self.options.workspace, str(args["output_path"]))
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
            data = self.provider.speak(str(args["text"]), out_path)
            if out_path:
                data["output_path"] = os.path.relpath(
                    out_path, os.path.abspath(self.options.workspace))
        except VoiceError as exc:
            return ToolResult(False, {"kind": exc.kind}, exc.message)
        except Exception as exc:
            return ToolResult(False, {}, "speak failed: %s" % exc)
        return ToolResult(True, data)


class TranscribeTool(Tool):
    name = "transcribe"
    description = (
        "Transcribe a workspace audio file through the "
        "operator-configured STT command. Needs exact human "
        "approval. Errors honestly when STT is not configured.")

    def __init__(self, options, provider=None):
        self.options = options
        self.provider = provider or CommandVoiceProvider(options)
        self.definition = ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "workspace audio file"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            tool_class="external",
            risk_level="medium",
            timeout_seconds=float(options.timeout_seconds),
            output_cap=20000,
            parallel_safe=False,
            plan_mode_safe=False,
            subagent_inheritable=True,
        )

    def validate(self, args: dict) -> None:
        if not isinstance(args, dict):
            raise ValueError("args must be an object")
        if not str(args.get("path") or "").strip():
            raise ValueError("transcribe needs path")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
            path = _resolve_in_workspace(
                self.options.workspace, str(args["path"]))
            data = self.provider.transcribe(path)
            data["path"] = os.path.relpath(
                path, os.path.abspath(self.options.workspace))
        except VoiceError as exc:
            return ToolResult(False, {"kind": exc.kind}, exc.message)
        except Exception as exc:
            return ToolResult(False, {}, "transcribe failed: %s" % exc)
        return ToolResult(True, data)
