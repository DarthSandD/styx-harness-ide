"""File tools, workspace scoped, no shell.

Read, list, and search are low risk and read only. Write is medium
risk and goes through the same approval manager as a terminal
command, with an approval key that includes the file path and the
SHA-256 of the exact content, so approving one content does not
approve a different content to the same path.
"""
from __future__ import annotations

import hashlib
import os

from styx_harness.logging.audit import redact_text
from styx_harness.tools.base import Tool, ToolResult
from styx_harness.workspace.manager import WorkspaceError, WorkspaceManager

MAX_READ = 20000


def _check_str(args: dict, field: str) -> str:
    value = args.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s must be a non-empty string" % field)
    return value


class ReadFileTool(Tool):
    name = "read_file"
    description = "Read a text file inside the workspace."

    def __init__(self, workspace: WorkspaceManager):
        self.workspace = workspace

    def validate(self, args: dict) -> None:
        _check_str(args, "path")

    def execute(self, args: dict) -> ToolResult:
        try:
            target = self.workspace.resolve(args["path"])
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read(MAX_READ + 1)
            truncated = len(content) > MAX_READ
            return ToolResult(True, {"path": self.workspace.relative(target), "content": redact_text(content[:MAX_READ]), "truncated": truncated})
        except (WorkspaceError, OSError) as exc:
            return ToolResult(False, {}, str(exc))


class WriteFileTool(Tool):
    name = "write_file"
    description = "Write exact text to a file inside the workspace, creating parent folders."

    def __init__(self, workspace: WorkspaceManager):
        self.workspace = workspace

    def validate(self, args: dict) -> None:
        _check_str(args, "path")
        if not isinstance(args.get("content"), str):
            raise ValueError("content must be a string")

    def execute(self, args: dict) -> ToolResult:
        try:
            target = self.workspace.resolve(args["path"])
            parent = os.path.dirname(target)
            if parent and not parent.startswith(self.workspace.root):
                return ToolResult(False, {}, "parent outside workspace")
            os.makedirs(parent, exist_ok=True)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(args["content"])
            return ToolResult(True, {"path": self.workspace.relative(target), "bytes": len(args["content"].encode("utf-8"))})
        except (WorkspaceError, OSError) as exc:
            return ToolResult(False, {}, str(exc))

    @staticmethod
    def approval_key(path: str, content: str) -> str:
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return "write_file %s sha256:%s" % (path, digest)


class ListFilesTool(Tool):
    name = "list_files"
    description = "List files in a workspace directory, one level only."

    def __init__(self, workspace: WorkspaceManager):
        self.workspace = workspace

    def validate(self, args: dict) -> None:
        if "subdir" in args and not isinstance(args["subdir"], str):
            raise ValueError("subdir must be a string")

    def execute(self, args: dict) -> ToolResult:
        try:
            names = self.workspace.list_files(args.get("subdir") or ".")
            return ToolResult(True, {"files": names})
        except (WorkspaceError, OSError) as exc:
            return ToolResult(False, {}, str(exc))


class SearchFilesTool(Tool):
    name = "search_files"
    description = "Search file names and text content inside the workspace, read only."

    def __init__(self, workspace: WorkspaceManager):
        self.workspace = workspace

    def validate(self, args: dict) -> None:
        _check_str(args, "query")

    def execute(self, args: dict) -> ToolResult:
        query = args["query"].lower()
        results = []
        for dirpath, _dirnames, filenames in os.walk(self.workspace.root):
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.workspace.root)
                if query in rel.lower():
                    results.append({"path": rel, "line": 0, "text": rel})
                else:
                    try:
                        with open(full, "r", encoding="utf-8", errors="ignore") as handle:
                            for i, line in enumerate(handle, 1):
                                if query in line.lower():
                                    results.append({"path": rel, "line": i, "text": line.strip()[:200]})
                                    break
                    except OSError:
                        pass
                if len(results) >= 100:
                    return ToolResult(True, {"results": results})
        return ToolResult(True, {"results": results})
