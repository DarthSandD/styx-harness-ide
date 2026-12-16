"""File tools, workspace scoped, no shell.

Legacy tools (read_file, write_file, list_files, search_files) keep
their original behaviour and approval-key format for existing
callers. Stage 0 adds native typed tools (read, edit, write, glob,
grep) that share a FileState: edit and write-to-existing require a
prior read of the exact current bytes, so a model cannot blindly
overwrite a file it has not seen or that changed under it.

All native tools resolve paths through the workspace manager, which
realpaths symlinks before the boundary check, and glob/grep skip
symlinks that escape the workspace instead of following them.
Returned text is secret-redacted and capped; hashes always cover
the original bytes on disk.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
import tempfile
import threading

from styx_harness.logging.audit import redact_text
from styx_harness.tools.base import Tool, ToolDefinition, ToolResult
from styx_harness.workspace.manager import WorkspaceError, WorkspaceManager

MAX_READ = 20000
SKIP_DIRS = {".git", "node_modules", "__pycache__"}
# Credential stores are never walked, globbed, or grepped, even
# when the workspace is the home directory (Stage 9 credential
# hiding; the sandbox masks the same paths for bash).
CREDENTIAL_SKIP_DIRS = {".ssh", ".aws", ".gnupg", ".azure", ".kube",
                        ".password-store", ".styx"}
_CREDENTIAL_FILE_NAMES = {
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "id_ecdsa_sk",
    "id_ed25519_sk", ".git-credentials", ".netrc", "vault.json",
    ".credentials.json",
}


def is_credential_relpath(rel: str) -> bool:
    """True for workspace-relative paths the read tools refuse.

    Covers credential-store directories, private-key filenames,
    the vault file, and .env files (but not .env.example and
    friends, which are documentation).
    """
    parts = [part for part in str(rel).replace("\\", "/").split("/")
             if part not in ("", ".")]
    if not parts:
        return False
    if any(part in CREDENTIAL_SKIP_DIRS for part in parts):
        return True
    basename = parts[-1]
    if basename in _CREDENTIAL_FILE_NAMES:
        return True
    if basename == ".env" or (
            basename.startswith(".env.")
            and not basename.endswith((".example", ".sample",
                                       ".template"))):
        return True
    pairs = ((".config", "gcloud"), (".config", "gh"),
             (".hermes", ".env"), (".claude", ".credentials.json"))
    return any(tuple(parts[i:i + 2]) == pair
               for pair in pairs for i in range(len(parts) - 1))
DEFAULT_GLOB_LIMIT = 1000
DEFAULT_GREP_LIMIT = 100


def _check_str(args: dict, field: str) -> str:
    value = args.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s must be a non-empty string" % field)
    return value


def _check_args(args) -> dict:
    if not isinstance(args, dict):
        raise ValueError("args must be an object")
    return args


def _optional_positive_int(args: dict, field: str) -> int | None:
    if field not in args or args[field] is None:
        return None
    value = args[field]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("%s must be a positive integer" % field)
    return value


def _optional_bool(args: dict, field: str, default: bool = False) -> bool:
    if field not in args or args[field] is None:
        return default
    value = args[field]
    if not isinstance(value, bool):
        raise ValueError("%s must be a boolean" % field)
    return value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _definition(name, description, properties, required, tool_class,
                risk_level, timeout_seconds, output_cap, parallel_safe):
    return ToolDefinition(
        name=name,
        description=description,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        tool_class=tool_class,
        risk_level=risk_level,
        timeout_seconds=timeout_seconds,
        output_cap=output_cap,
        parallel_safe=parallel_safe,
        plan_mode_safe=(tool_class == "read"),
        subagent_inheritable=True,
    )


class FileState:
    """Read snapshots keyed by resolved path.

    A snapshot records the SHA-256, size, and mtime_ns of the exact
    bytes a read returned. check_unchanged re-reads the file and
    raises ValueError if it was never read or its content changed.
    Content hash is the authority; a pure touch that leaves bytes
    identical is not a change.
    """

    def __init__(self):
        self._snapshots: dict[str, dict] = {}
        self._lock = threading.Lock()

    def record(self, path: str, content_bytes: bytes) -> dict:
        resolved = os.path.realpath(path)
        try:
            mtime_ns = os.stat(resolved).st_mtime_ns
        except OSError:
            mtime_ns = None
        snapshot = {
            "path": resolved,
            "sha256": _sha256(content_bytes),
            "size": len(content_bytes),
            "mtime_ns": mtime_ns,
        }
        with self._lock:
            self._snapshots[resolved] = dict(snapshot)
        return snapshot

    def snapshot(self, workspace: WorkspaceManager, path: str) -> dict | None:
        resolved = workspace.resolve(path)
        with self._lock:
            snap = self._snapshots.get(resolved)
            return dict(snap) if snap else None

    def has_read(self, workspace: WorkspaceManager, path: str) -> bool:
        return self.snapshot(workspace, path) is not None

    def check_unchanged(self, workspace: WorkspaceManager, path: str) -> dict:
        resolved = workspace.resolve(path)
        with self._lock:
            snap = self._snapshots.get(resolved)
            snap = dict(snap) if snap else None
        rel = workspace.relative(resolved)
        if snap is None:
            raise ValueError("file has not been read: %s" % rel)
        try:
            with open(resolved, "rb") as handle:
                current = handle.read()
        except OSError as exc:
            raise ValueError("file changed on disk: %s (%s)" % (rel, exc)) from exc
        if _sha256(current) != snap["sha256"] or len(current) != snap["size"]:
            raise ValueError("file changed on disk since it was read: %s" % rel)
        return snap

    def forget(self, workspace: WorkspaceManager, path: str) -> None:
        resolved = workspace.resolve(path)
        with self._lock:
            self._snapshots.pop(resolved, None)


def _atomic_write(target: str, data: bytes) -> None:
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    mode = None
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except OSError:
        mode = None
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".styx-write-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _decode_text(data: bytes, rel: str) -> str:
    if b"\x00" in data:
        raise ValueError("binary file cannot be read as text: %s" % rel)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("file is not valid UTF-8 text: %s" % rel) from exc


def _segment_regex(segment: str) -> str:
    # One path segment: * and ? never cross a slash.
    out = []
    i = 0
    while i < len(segment):
        char = segment[i]
        if char == "*":
            out.append(r"[^/]*")
            i += 1
        elif char == "?":
            out.append(r"[^/]")
            i += 1
        elif char == "[":
            j = i + 1
            if j < len(segment) and segment[j] in "!^":
                j += 1
            if j < len(segment) and segment[j] == "]":
                j += 1
            while j < len(segment) and segment[j] != "]":
                j += 1
            if j >= len(segment):
                out.append(r"\[")
                i += 1
            else:
                stuff = segment[i + 1:j].replace("\\", r"\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                out.append("[%s]" % stuff)
                i = j + 1
        else:
            out.append(re.escape(char))
            i += 1
    return "".join(out)


def _glob_regex(pattern: str) -> re.Pattern:
    parts = [p for p in pattern.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError("pattern must be a non-empty string")
    def build(segments):
        if not segments:
            return ""
        head, rest = segments[0], segments[1:]
        if head == "**":
            if not rest:
                return r".*"
            return r"(?:[^/]+/)*" + build(rest)
        segment = _segment_regex(head)
        if not rest:
            return segment
        if rest == ["**"]:
            return segment + r"/.*"
        return segment + "/" + build(rest)

    return re.compile("^" + build(parts) + "$")


def _walk_files(workspace: WorkspaceManager, base: str):
    """Yield (full_path, workspace_relative_posix) sorted, safely.

    Skips SKIP_DIRS, never follows symlinked directories, and skips
    file symlinks whose real path escapes the workspace.
    """
    root = workspace.root
    if os.path.isfile(base):
        yield base, os.path.relpath(base, root).replace(os.sep, "/")
        return
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and d not in CREDENTIAL_SKIP_DIRS
            and not os.path.islink(os.path.join(dirpath, d))
        )
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                resolved = os.path.realpath(full)
                if resolved != root and not resolved.startswith(root + os.sep):
                    continue
                if not os.path.isfile(resolved):
                    continue
            elif not os.path.isfile(full):
                continue
            yield full, os.path.relpath(full, root).replace(os.sep, "/")


# ---------------------------------------------------------------------------
# Legacy tools (behaviour preserved)
# ---------------------------------------------------------------------------

class ReadFileTool(Tool):
    name = "read_file"
    description = "Read a text file inside the workspace."

    def __init__(self, workspace: WorkspaceManager):
        self.workspace = workspace
        self.definition = _definition(
            self.name, self.description,
            {"path": {"type": "string"}},
            ["path"], "read", "low", 10.0, MAX_READ, True,
        )

    def validate(self, args: dict) -> None:
        _check_str(args, "path")

    def execute(self, args: dict) -> ToolResult:
        try:
            target = self.workspace.resolve(args["path"])
            if is_credential_relpath(self.workspace.relative(target)):
                return ToolResult(
                    False, {},
                    "credential file is never readable by the agent")
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read(MAX_READ + 1)
            if target.lower().endswith(".ipynb"):
                from styx_harness.surface import render_notebook
                content = render_notebook(content)
            truncated = len(content) > MAX_READ
            return ToolResult(True, {"path": self.workspace.relative(target), "content": redact_text(content[:MAX_READ]), "truncated": truncated})
        except (WorkspaceError, OSError) as exc:
            return ToolResult(False, {}, str(exc))


class WriteFileTool(Tool):
    name = "write_file"
    description = "Write exact text to a file inside the workspace, creating parent folders."

    def __init__(self, workspace: WorkspaceManager):
        self.workspace = workspace
        self.definition = _definition(
            self.name, self.description,
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"], "write", "medium", 10.0, MAX_READ, False,
        )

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
            with open(target, "w", encoding="utf-8",
                      newline="\n") as handle:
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
        self.definition = _definition(
            self.name, self.description,
            {"subdir": {"type": "string"}},
            [], "read", "low", 10.0, MAX_READ, True,
        )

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
        self.definition = _definition(
            self.name, self.description,
            {"query": {"type": "string"}},
            ["query"], "read", "low", 30.0, MAX_READ, True,
        )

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


# ---------------------------------------------------------------------------
# Native Stage 0 tools
# ---------------------------------------------------------------------------

class _NativeFileTool(Tool):
    def __init__(self, workspace: WorkspaceManager, state: FileState | None = None,
                 max_output_chars: int = 20000):
        if isinstance(max_output_chars, bool) or not isinstance(max_output_chars, int) \
                or max_output_chars < 1:
            raise ValueError("max_output_chars must be a positive integer")
        self.workspace = workspace
        self.state = state if state is not None else FileState()
        self.file_state = self.state
        self.max_output_chars = max_output_chars


class ReadTool(_NativeFileTool):
    name = "read"
    description = "Read a text file in the workspace with line numbers. Records a snapshot so edit and write can verify the file is unchanged."

    def __init__(self, workspace, state=None, max_output_chars=20000):
        super().__init__(workspace, state, max_output_chars)
        self.definition = _definition(
            self.name, self.description,
            {
                "path": {"type": "string"},
                "offset": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1},
            },
            ["path"], "read", "low", 10.0, max_output_chars, True,
        )

    def validate(self, args: dict) -> None:
        _check_args(args)
        _check_str(args, "path")
        _optional_positive_int(args, "offset")
        _optional_positive_int(args, "limit")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
            target = self.workspace.resolve(args["path"])
            rel = self.workspace.relative(target)
            if is_credential_relpath(rel):
                return ToolResult(
                    False, {},
                    "credential file is never readable by the "
                    "agent: %s" % rel)
            if not os.path.isfile(target):
                return ToolResult(False, {}, "not a file: %s" % rel)
            with open(target, "rb") as handle:
                data = handle.read()
            text = _decode_text(data, rel)
            if rel.lower().endswith(".ipynb"):
                from styx_harness.surface import render_notebook
                text = render_notebook(text)
            # Snapshot the full file even when returning only a slice.
            self.state.record(target, data)
            lines = text.splitlines()
            total = len(lines)
            offset = _optional_positive_int(args, "offset") or 1
            limit = _optional_positive_int(args, "limit")
            start = offset
            selected = lines[offset - 1:] if limit is None else lines[offset - 1:offset - 1 + limit]
            end = start + len(selected) - 1 if selected else start - 1
            numbered = "\n".join(
                "%d: %s" % (start + i, line) for i, line in enumerate(selected)
            )
            numbered = redact_text(numbered)
            truncated = end < total
            if len(numbered) > self.max_output_chars:
                numbered = numbered[:self.max_output_chars]
                truncated = True
            return ToolResult(True, {
                "path": rel,
                "content": numbered,
                "start_line": start if selected else min(start, total + 1),
                "end_line": end,
                "total_lines": total,
                "truncated": truncated,
                "sha256": _sha256(data),
                "size": len(data),
            })
        except (WorkspaceError, OSError, ValueError) as exc:
            return ToolResult(False, {}, str(exc))


class EditTool(_NativeFileTool):
    name = "edit"
    description = "Replace exact text in a file that was read first and has not changed on disk. Fails on zero or multiple matches unless replace_all is true."

    def __init__(self, workspace, state=None, max_output_chars=20000):
        super().__init__(workspace, state, max_output_chars)
        self.definition = _definition(
            self.name, self.description,
            {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            ["path", "old_text", "new_text"], "write", "medium", 10.0,
            max_output_chars, False,
        )

    def validate(self, args: dict) -> None:
        _check_args(args)
        _check_str(args, "path")
        if not isinstance(args.get("old_text"), str) or args["old_text"] == "":
            raise ValueError("old_text must be a non-empty string")
        if not isinstance(args.get("new_text"), str):
            raise ValueError("new_text must be a string")
        _optional_bool(args, "replace_all", False)

    @staticmethod
    def approval_key(path: str, old_text: str, new_text: str,
                     replace_all: bool = False) -> str:
        return "edit %s old_sha256:%s new_sha256:%s replace_all:%s" % (
            path,
            _sha256(old_text.encode("utf-8")),
            _sha256(new_text.encode("utf-8")),
            "true" if replace_all else "false",
        )

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
            target = self.workspace.resolve(args["path"])
            rel = self.workspace.relative(target)
            if is_credential_relpath(rel):
                return ToolResult(
                    False, {},
                    "credential file is never readable by the "
                    "agent: %s" % rel)
            if not os.path.isfile(target):
                return ToolResult(False, {}, "not a file: %s" % rel)
            self.state.check_unchanged(self.workspace, args["path"])
            with open(target, "rb") as handle:
                before = handle.read()
            before_text = _decode_text(before, rel)
            old_text = args["old_text"]
            new_text = args["new_text"]
            replace_all = _optional_bool(args, "replace_all", False)
            count = before_text.count(old_text)
            if count == 0:
                return ToolResult(False, {}, "old_text not found in %s" % rel)
            if count > 1 and not replace_all:
                return ToolResult(
                    False, {},
                    "old_text matches %d times in %s; use replace_all or a more specific old_text" % (count, rel),
                )
            after_text = before_text.replace(old_text, new_text) if replace_all \
                else before_text.replace(old_text, new_text, 1)
            after = after_text.encode("utf-8")
            _atomic_write(target, after)
            self.state.record(target, after)
            diff = "".join(difflib.unified_diff(
                before_text.splitlines(keepends=True),
                after_text.splitlines(keepends=True),
                fromfile="a/" + rel,
                tofile="b/" + rel,
            ))
            diff = redact_text(diff)
            diff_truncated = len(diff) > self.max_output_chars
            if diff_truncated:
                diff = diff[:self.max_output_chars]
            replacements = count if replace_all else 1
            return ToolResult(True, {
                "path": rel,
                "replacements": replacements,
                "before_sha256": _sha256(before),
                "after_sha256": _sha256(after),
                "diff": diff,
                "diff_summary": "%d replacement(s) in %s" % (replacements, rel),
                "diff_truncated": diff_truncated,
            })
        except (WorkspaceError, OSError, ValueError) as exc:
            return ToolResult(False, {}, str(exc))


class WriteTool(_NativeFileTool):
    name = "write"
    description = "Write exact text to a file in the workspace. Overwriting an existing file requires a prior read and an unchanged file on disk."

    def __init__(self, workspace, state=None, max_output_chars=20000):
        super().__init__(workspace, state, max_output_chars)
        self.definition = _definition(
            self.name, self.description,
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"], "write", "medium", 10.0,
            max_output_chars, False,
        )

    def validate(self, args: dict) -> None:
        _check_args(args)
        _check_str(args, "path")
        if not isinstance(args.get("content"), str):
            raise ValueError("content must be a string")

    @staticmethod
    def approval_key(path: str, content: str) -> str:
        return WriteFileTool.approval_key(path, content)

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
            target = self.workspace.resolve(args["path"])
            rel = self.workspace.relative(target)
            if os.path.isdir(target):
                return ToolResult(False, {}, "path is a directory: %s" % rel)
            before_sha = None
            if os.path.exists(target):
                self.state.check_unchanged(self.workspace, args["path"])
                with open(target, "rb") as handle:
                    before_sha = _sha256(handle.read())
            parent = os.path.dirname(target)
            if parent:
                # resolve() already realpathed existing symlink parents,
                # so this is a belt-and-braces boundary check.
                if parent != self.workspace.root and not parent.startswith(
                        self.workspace.root + os.sep):
                    return ToolResult(False, {}, "parent outside workspace")
            data = args["content"].encode("utf-8")
            _atomic_write(target, data)
            self.state.record(target, data)
            return ToolResult(True, {
                "path": rel,
                "bytes": len(data),
                "before_sha256": before_sha,
                "after_sha256": _sha256(data),
            })
        except (WorkspaceError, OSError, ValueError) as exc:
            return ToolResult(False, {}, str(exc))


class GlobTool(_NativeFileTool):
    name = "glob"
    description = "Find files in the workspace matching a glob pattern, including ** for recursive matches. Returns sorted workspace-relative paths."

    def __init__(self, workspace, state=None, max_output_chars=20000):
        super().__init__(workspace, state, max_output_chars)
        self.definition = _definition(
            self.name, self.description,
            {
                "pattern": {"type": "string"},
                "path": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1},
            },
            ["pattern"], "read", "low", 30.0, max_output_chars, True,
        )

    def validate(self, args: dict) -> None:
        _check_args(args)
        _check_str(args, "pattern")
        if "path" in args and args["path"] is not None \
                and not isinstance(args["path"], str):
            raise ValueError("path must be a string")
        _optional_positive_int(args, "limit")
        pattern = args["pattern"]
        if os.path.isabs(pattern) or ".." in pattern.replace("\\", "/").split("/"):
            raise ValueError("pattern must stay inside the workspace")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
            base_arg = args.get("path") or "."
            base = self.workspace.resolve(base_arg)
            if not os.path.isdir(base):
                return ToolResult(False, {}, "not a directory: %s" % base_arg)
            limit = _optional_positive_int(args, "limit") or DEFAULT_GLOB_LIMIT
            regex = _glob_regex(args["pattern"])
            base_rel = os.path.relpath(base, self.workspace.root).replace(os.sep, "/")
            matches = []
            truncated = False
            used_chars = 0
            for _full, rel in _walk_files(self.workspace, base):
                rel_to_base = rel if base_rel == "." else rel[len(base_rel) + 1:]
                if not regex.match(rel_to_base):
                    continue
                if len(matches) >= limit or used_chars + len(rel) > self.max_output_chars:
                    truncated = True
                    break
                matches.append(rel)
                used_chars += len(rel) + 1
            matches.sort()
            return ToolResult(True, {
                "pattern": args["pattern"],
                "path": base_rel,
                "paths": matches,
                "files": list(matches),
                "count": len(matches),
                "truncated": truncated,
            })
        except (WorkspaceError, OSError, ValueError) as exc:
            return ToolResult(False, {}, str(exc))


class GrepTool(_NativeFileTool):
    name = "grep"
    description = "Search file contents in the workspace with a regular expression. Binary files and .git, node_modules, and __pycache__ are skipped."

    def __init__(self, workspace, state=None, max_output_chars=20000):
        super().__init__(workspace, state, max_output_chars)
        self.definition = _definition(
            self.name, self.description,
            {
                "pattern": {"type": "string"},
                "path": {"type": "string"},
                "glob": {"type": "string"},
                "output_mode": {
                    "type": "string",
                    "enum": ["content", "files", "count"],
                },
                "case_sensitive": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1},
            },
            ["pattern"], "read", "low", 30.0, max_output_chars, True,
        )

    def validate(self, args: dict) -> None:
        _check_args(args)
        _check_str(args, "pattern")
        for field in ("path", "glob"):
            if field in args and args[field] is not None \
                    and not isinstance(args[field], str):
                raise ValueError("%s must be a string" % field)
        mode = args.get("output_mode") or "content"
        if mode not in ("content", "files", "count"):
            raise ValueError("output_mode must be content, files, or count")
        _optional_bool(args, "case_sensitive", False)
        _optional_positive_int(args, "limit")

    def execute(self, args: dict) -> ToolResult:
        try:
            self.validate(args)
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))
        flags = 0 if _optional_bool(args, "case_sensitive", False) else re.IGNORECASE
        try:
            regex = re.compile(args["pattern"], flags)
        except re.error as exc:
            return ToolResult(
                False,
                {"error_type": "invalid_regex", "pattern": args["pattern"]},
                "invalid regex: %s" % exc,
            )
        try:
            base_arg = args.get("path") or "."
            base = self.workspace.resolve(base_arg)
            if not os.path.exists(base):
                return ToolResult(False, {}, "path does not exist: %s" % base_arg)
            mode = args.get("output_mode") or "content"
            limit = _optional_positive_int(args, "limit") or DEFAULT_GREP_LIMIT
            glob_pattern = args.get("glob") or None
            glob_regex = _glob_regex(glob_pattern) if glob_pattern else None
            base_rel = os.path.relpath(base, self.workspace.root).replace(os.sep, "/")

            content_results = []
            file_results = []
            count_results = []
            total = 0
            truncated = False
            used_chars = 0

            for full, rel in _walk_files(self.workspace, base):
                if is_credential_relpath(rel):
                    continue
                if glob_regex is not None:
                    rel_to_base = rel
                    if base_rel != "." and rel.startswith(base_rel + "/"):
                        rel_to_base = rel[len(base_rel) + 1:]
                    target_name = rel_to_base if "/" in glob_pattern \
                        else rel_to_base.rsplit("/", 1)[-1]
                    if not glob_regex.match(target_name):
                        continue
                try:
                    with open(full, "rb") as handle:
                        raw = handle.read()
                except OSError:
                    continue
                if b"\x00" in raw:
                    continue
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                file_count = 0
                for lineno, line in enumerate(text.splitlines(), 1):
                    if not regex.search(line):
                        continue
                    file_count += 1
                    total += 1
                    if mode == "content":
                        if len(content_results) >= limit:
                            truncated = True
                            continue
                        snippet = redact_text(line.strip())[:500]
                        if used_chars + len(snippet) > self.max_output_chars:
                            truncated = True
                            continue
                        used_chars += len(snippet) + 1
                        content_results.append({
                            "path": rel,
                            "line": lineno,
                            "line_number": lineno,
                            "text": snippet,
                        })
                if file_count:
                    file_results.append(rel)
                    count_results.append({"path": rel, "count": file_count})

            if mode == "files":
                truncated = truncated or len(file_results) > limit
                results = file_results[:limit]
            elif mode == "count":
                truncated = truncated or len(count_results) > limit
                results = count_results[:limit]
            else:
                results = content_results
            return ToolResult(True, {
                "pattern": args["pattern"],
                "path": base_rel,
                "output_mode": mode,
                "results": results,
                "matches": results,
                "files": file_results[:limit] if mode == "files" else file_results,
                "counts": count_results,
                "count": total,
                "total_count": total,
                "truncated": truncated,
            })
        except (WorkspaceError, OSError, ValueError) as exc:
            return ToolResult(False, {}, str(exc))
