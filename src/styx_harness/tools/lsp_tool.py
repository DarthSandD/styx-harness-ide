"""Agent `lsp` tool: read-only code intelligence (Stage 18)."""
from __future__ import annotations

import os

from styx_harness.lsp import LspError, query, server_status
from styx_harness.tools.base import Tool, ToolDefinition, ToolResult

OPERATIONS = ("status", "diagnostics", "symbols", "definition",
              "references", "hover")


class LspTool(Tool):
    name = "lsp"
    description = (
        "Code intelligence via an installed language server: "
        "diagnostics, document symbols, go-to-definition, references, "
        "hover. Read-only. Use status to see which servers exist; "
        "prefer this over grep for symbol questions in typed code.")

    def __init__(self, workspace, max_output_chars=20000):
        self.workspace = workspace
        self.max_output_chars = max_output_chars
        self.definition = ToolDefinition(
            name=self.name, description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": list(OPERATIONS)},
                    "path": {"type": "string"},
                    "line": {"type": "integer", "minimum": 1},
                    "column": {"type": "integer", "minimum": 1},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
            tool_class="read", risk_level="low", timeout_seconds=30.0,
            output_cap=max_output_chars, parallel_safe=True,
            plan_mode_safe=True, subagent_inheritable=True)

    def validate(self, args):
        if not isinstance(args, dict):
            raise ValueError("args must be an object")
        if args.get("operation") not in OPERATIONS:
            raise ValueError("operation must be one of %s" % (OPERATIONS,))
        if args["operation"] != "status" and not str(
                args.get("path") or "").strip():
            raise ValueError("path is required for %s" % args["operation"])
        for key in ("line", "column"):
            if key in args and (isinstance(args[key], bool)
                                or not isinstance(args[key], int)
                                or args[key] < 1):
                raise ValueError("%s must be a positive integer" % key)

    def execute(self, args):
        try:
            self.validate(args)
            if args["operation"] == "status":
                return ToolResult(True, {"servers": server_status()})
            target = self.workspace.resolve(args["path"])
            if not os.path.isfile(target):
                return ToolResult(False, {}, "not a file: %s" % args["path"])
            root = getattr(self.workspace, "root", None) or os.getcwd()
            data = query(str(root), target, args["operation"],
                         line=args.get("line", 1),
                         column=args.get("column", 1))
            return ToolResult(True, data)
        except (LspError, ValueError, OSError) as exc:
            return ToolResult(False, {}, str(exc))
        except Exception as exc:  # workspace errors etc, honest surface
            return ToolResult(False, {}, str(exc))
