"""Stage 21 surface parity: output styles, notebook reading,
update check, setup report, and an MCP server mode.

Clean-room mechanisms only. Everything here is stdlib-only and
fail-closed: unknown styles error, notebook binary outputs are
placeholders (never base64 dumps), update check is read-only
(it prints the install command, it never installs), setup is
read-only unless the caller explicitly writes, and the MCP
server exposes read-only workspace tools by default.
"""
from __future__ import annotations

import json
import os
import re
import sys

PERMISSION_MODES = ("observe", "ask", "auto", "trusted", "plan",
                    "accept-edits", "dont-ask")
_MODE_ALIASES = {
    "acceptedits": "accept-edits", "accept_edits": "accept-edits",
    "dontask": "dont-ask", "dont_ask": "dont-ask",
    "default": "ask", "manual": "ask",
}


def normalize_permission_mode(mode) -> str:
    text = str(mode or "ask").strip().lower()
    text = _MODE_ALIASES.get(text.replace("-", ""), text)
    text = _MODE_ALIASES.get(text, text)
    return text if text in PERMISSION_MODES else "ask"


OUTPUT_STYLES = {
    "default": "",
    "concise": ("Output style: concise. Lead with the result. "
                "Short sentences, no preamble, no recap unless "
                "asked. Code and exact errors stay verbatim."),
    "detailed": ("Output style: detailed. Explain decisions, "
                 "trade-offs, and verification evidence. Name "
                 "files and commands. Still no filler."),
    "reviewer": ("Output style: reviewer. Findings first, "
                 "ordered by severity, each with file and line "
                 "evidence and a concrete fix. Say plainly when "
                 "nothing is wrong."),
    "teacher": ("Output style: teacher. Deliver first, then "
                "explain the reusable principle behind the "
                "choice in plain language with one example."),
    "operator": ("Output style: operator. Status, evidence, "
                 "next action. Numbers over adjectives; state "
                 "what is blocked and who unblocks it."),
}


def list_output_styles(workspace: str = "", styx_home: str = "") -> list:
    names = sorted(OUTPUT_STYLES)
    for base in (styx_home, os.path.join(workspace, ".styx") if workspace else ""):
        folder = os.path.join(base, "output-styles") if base else ""
        if folder and os.path.isdir(folder):
            for name in sorted(os.listdir(folder)):
                if name.endswith(".md"):
                    stem = name[:-3]
                    if stem not in names:
                        names.append(stem)
    return names


def resolve_output_style(name: str, workspace: str = "",
                         styx_home: str = "") -> str:
    """Return the style instruction text, or raise ValueError."""
    key = str(name or "default").strip().lower()
    if key in OUTPUT_STYLES:
        return OUTPUT_STYLES[key]
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", key):
        raise ValueError("invalid output style name: %s" % name)
    for base in (os.path.join(workspace, ".styx") if workspace else "",
                 styx_home):
        if not base:
            continue
        path = os.path.join(base, "output-styles", key + ".md")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                text = handle.read(8000).strip()
            # Strip simple frontmatter.
            if text.startswith("---"):
                end = text.find("\n---", 3)
                if end != -1:
                    text = text[end + 4:].strip()
            return "Output style (%s):\n%s" % (key, text)
    raise ValueError(
        "unknown output style: %s (known: %s)"
        % (name, ", ".join(list_output_styles(workspace, styx_home))))


def render_notebook(text: str, max_chars: int = 60000) -> str:
    """Render a Jupyter notebook as readable cell text.

    Source and text outputs only; image/binary outputs become
    placeholders so base64 never floods context. Raises
    ValueError on malformed notebooks.
    """
    try:
        data = json.loads(text)
    except Exception as exc:
        raise ValueError("invalid notebook JSON: %s" % exc)
    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, list):
        raise ValueError("notebook has no cells list")
    kernel = ((data.get("metadata") or {}).get("kernelspec") or {})
    lines = ["# Notebook (%d cells%s)" % (
        len(cells),
        ", kernel %s" % kernel.get("name") if kernel.get("name") else "")]
    for index, cell in enumerate(cells, 1):
        if not isinstance(cell, dict):
            continue
        kind = str(cell.get("cell_type") or "raw")
        source = cell.get("source") or ""
        if isinstance(source, list):
            source = "".join(str(part) for part in source)
        lines.append("\n## Cell %d [%s]" % (index, kind))
        lines.append(str(source).rstrip())
        for output in cell.get("outputs") or []:
            if not isinstance(output, dict):
                continue
            otype = str(output.get("output_type") or "")
            if otype == "stream":
                body = output.get("text") or ""
                if isinstance(body, list):
                    body = "".join(str(p) for p in body)
                lines.append("[output:%s]\n%s" % (
                    output.get("name") or "stdout", str(body).rstrip()))
            elif otype in ("execute_result", "display_data"):
                payload = output.get("data") or {}
                if "text/plain" in payload:
                    body = payload["text/plain"]
                    if isinstance(body, list):
                        body = "".join(str(p) for p in body)
                    lines.append("[output]\n%s" % str(body).rstrip())
                else:
                    kinds = ", ".join(sorted(payload)) or "empty"
                    lines.append("[output: %s omitted]" % kinds)
            elif otype == "error":
                lines.append("[error] %s: %s" % (
                    output.get("ename") or "", output.get("evalue") or ""))
    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        rendered = rendered[:max_chars] + "\n[notebook truncated]"
    return rendered


def _version_tuple(text: str) -> tuple:
    parts = []
    for chunk in re.split(r"[.\-+]", str(text or "0")):
        parts.append(int(chunk) if chunk.isdigit() else 0)
        if len(parts) == 3:
            break
    return tuple(parts + [0] * (3 - len(parts)))


def check_update(current: str, fetcher=None) -> dict:
    """Read-only npm registry check. Never installs anything."""
    url = "https://registry.npmjs.org/styx-harness/latest"
    if fetcher is None:
        import urllib.request

        def fetcher(target):
            request = urllib.request.Request(
                target, headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.read().decode("utf-8", "replace")
    try:
        payload = json.loads(fetcher(url))
        latest = str(payload.get("version") or "")
    except Exception as exc:
        return {"ok": False, "current": current, "latest": "",
                "update_available": False,
                "error": "registry check failed: %s" % exc,
                "command": ""}
    available = bool(latest) and \
        _version_tuple(latest) > _version_tuple(current)
    return {"ok": True, "current": current, "latest": latest,
            "update_available": available, "error": "",
            "command": ("npm install -g styx-harness@%s" % latest
                        if available else "")}


_PROVIDER_KEYS = (
    ("anthropic", ("ANTHROPIC_API_KEY",)),
    ("openai_compatible", ("OPENAI_API_KEY", "STYX_API_KEY")),
    ("styx_router", ("STYX_ROUTER_API_KEY", "STYX_API_KEY")),
)


def setup_report(workspace: str, environ=None) -> dict:
    """Read-only first-run diagnosis with a suggested config.

    Reports which provider keys exist by name only; values are
    never read into the report.
    """
    env = os.environ if environ is None else environ
    providers = []
    for name, keys in _PROVIDER_KEYS:
        present = [key for key in keys if env.get(key)]
        providers.append({"provider": name,
                          "key_env_present": present,
                          "ready": bool(present)})
    ready = [row["provider"] for row in providers if row["ready"]]
    checks = [
        {"name": "python", "ok": sys.version_info >= (3, 10),
         "detail": "%d.%d.%d" % sys.version_info[:3]},
        {"name": "workspace", "ok": os.path.isdir(workspace),
         "detail": os.path.abspath(workspace)},
        {"name": "provider_key", "ok": bool(ready),
         "detail": ", ".join(ready) or
         "no provider key env found; set ANTHROPIC_API_KEY or "
         "OPENAI_API_KEY, or use --provider mock offline"},
        {"name": "git", "ok": os.path.isdir(
            os.path.join(workspace, ".git")),
         "detail": "git repo" if os.path.isdir(
             os.path.join(workspace, ".git")) else "not a git repo"},
    ]
    return {"checks": checks,
            "providers": providers,
            "suggested": {
                "provider": ready[0] if ready else "mock",
                "permission_mode": "ask",
                "output_style": "default"},
            "next_steps": [
                "styx doctor --workspace %s" % workspace,
                "styx demo --workspace %s" % workspace,
                "styx repl --workspace %s" % workspace]}


class McpServer:
    """Expose Styx read-only workspace tools over MCP stdio.

    JSON-RPC 2.0, newline-delimited: initialize, ping,
    tools/list, tools/call. Only read tools (read, glob, grep)
    are exposed; mutations and bash are deliberately absent, so
    another agent can inspect a workspace through Styx without
    gaining write access. Notebook reads render as cell text.
    """

    def __init__(self, workspace: str, version: str = ""):
        from styx_harness.workspace.manager import WorkspaceManager
        self.workspace = WorkspaceManager(workspace)
        self.version = version

    def tools(self) -> list:
        return [
            {"name": "styx_read",
             "description": "Read a workspace text file or "
                            "Jupyter notebook (rendered cells).",
             "inputSchema": {"type": "object",
                             "properties": {"path": {"type": "string"}},
                             "required": ["path"]}},
            {"name": "styx_glob",
             "description": "List workspace files matching a glob.",
             "inputSchema": {"type": "object",
                             "properties": {
                                 "pattern": {"type": "string"}},
                             "required": ["pattern"]}},
            {"name": "styx_grep",
             "description": "Search workspace text for a pattern.",
             "inputSchema": {"type": "object",
                             "properties": {
                                 "pattern": {"type": "string"}},
                             "required": ["pattern"]}},
        ]

    def call_tool(self, name: str, args: dict) -> dict:
        from styx_harness.tools.files import (
            GlobTool, GrepTool, ReadFileTool)
        mapping = {"styx_read": ReadFileTool,
                   "styx_glob": GlobTool, "styx_grep": GrepTool}
        tool_class = mapping.get(name)
        if tool_class is None:
            return {"isError": True, "content": [{
                "type": "text",
                "text": "unknown or non-read-only tool: %s" % name}]}
        try:
            tool = tool_class(self.workspace)
            tool.validate(args or {})
            result = tool.execute(args or {})
        except Exception as exc:
            return {"isError": True, "content": [
                {"type": "text", "text": str(exc)}]}
        data = result.data if isinstance(result.data, dict) else {}
        text = str(data.get("content") or
                   json.dumps(data, sort_keys=True, default=str))
        if not result.ok:
            text = str(result.error or text)
        return {"isError": not result.ok,
                "content": [{"type": "text", "text": text[:60000]}]}

    def handle(self, message: dict):
        method = str(message.get("method") or "")
        msg_id = message.get("id")
        if method.startswith("notifications/"):
            return None
        if method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "styx-harness",
                               "version": self.version}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            params = message.get("params") or {}
            result = self.call_tool(str(params.get("name") or ""),
                                    params.get("arguments") or {})
        else:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32601,
                              "message": "method not found: %s" % method}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def serve(self, stdin=None, stdout=None) -> int:
        source = stdin if stdin is not None else sys.stdin
        sink = stdout if stdout is not None else sys.stdout
        for line in source:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except Exception:
                continue
            reply = self.handle(message)
            if reply is not None:
                sink.write(json.dumps(reply) + "\n")
                sink.flush()
        return 0
