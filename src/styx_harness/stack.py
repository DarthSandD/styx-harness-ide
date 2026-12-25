"""Stage 8: the Muse-style wrapper stack, as open equivalents.

Muse wraps its model in a stack of surfaces: goals and tracking,
artifacts and spaces, structured choices, notifications,
connectors with deferred tools, todos, memory, skills, subagents,
schedules, and a browser. Styx already had memory, skills,
subagents, cron, gateway, MCP, and (Stage 7) browser and process
tools. This module adds the missing stack layer on the same
runtime, so every surface (CLI, REPL, desktop, gateway, cron)
gets it with the same approvals:

- todo: the visible working checklist for the task in hand.
- goal: durable goals and tracked commitments with an activity
  log, persisted across sessions.
- artifact: durable HTML/Markdown deliverables (spaces and
  documents) in the workspace, listable and openable in the
  browser tool.
- notify: a notification queue the desktop and gateway surfaces
  drain; nothing is sent anywhere the operator did not configure.
- connector: operator-defined API connectors from manifests in
  the Styx home, searched by name, called with exact approval,
  secrets from the environment only. This is the open equivalent
  of a connector catalog: no bundled accounts, no hidden OAuth.

STACK.md maps every Muse wrapper capability to its Styx status,
including the ones that are honestly not replicated (hosted
phone calls, wallet payments, the editorial feed) and what the
open equivalent is.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from styx_harness.jsonfile import atomic_write_json, load_json
from styx_harness.logging.audit import redact_text
from styx_harness.tools.base import Tool, ToolDefinition, ToolResult

_LOCK = threading.Lock()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _atomic_write_json(path: str, data) -> None:
    atomic_write_json(path, data)


def _read_json(path: str, default, check=None):
    if check is None:
        # Artifact meta / connector manifests: read-only views
        # where a corrupt file just reads as absent.
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return default
    # Goals/todos: missing is empty, corrupt is quarantined with
    # a loud warning instead of loading as empty and being wiped
    # by the next save (jsonfile).
    return load_json(path, default, check=check)


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return slug[:64] or "item"


# -- todo ----------------------------------------------------------------

class TodoStore:
    """One checklist per session, persisted in the data dir."""

    def __init__(self, data_dir: str, session_id: str = ""):
        name = "todo-%s.json" % (_slug(session_id) if session_id
                                 else "current")
        self.path = os.path.join(os.path.abspath(data_dir), name)

    def load(self) -> list:
        data = _read_json(
            self.path, {"items": []},
            check=lambda data: isinstance(data, dict)
            and isinstance(data.get("items", []), list))
        return list(data.get("items") or [])

    def save(self, items: list) -> list:
        with _LOCK:
            _atomic_write_json(self.path, {"items": items,
                                           "updated": _now()})
        return items


class TodoTool(Tool):
    name = "todo"
    description = (
        "The visible working checklist for this task. set replaces "
        "the list, update marks one item pending/in_progress/done, "
        "list reads it. Keep exactly one item in progress.")

    def __init__(self, data_dir: str, session_id: str = ""):
        self.store = TodoStore(data_dir, session_id)
        self.definition = ToolDefinition(
            name=self.name, description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["set", "update", "list"]},
                    "items": {"type": "array", "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "status": {"type": "string", "enum": [
                                "pending", "in_progress", "done"]}},
                        "required": ["text"]}},
                    "index": {"type": "integer"},
                    "status": {"type": "string", "enum": [
                        "pending", "in_progress", "done"]},
                },
                "required": ["action"], "additionalProperties": False},
            tool_class="local", risk_level="low", parallel_safe=False,
            plan_mode_safe=True)

    def validate(self, args):
        if args.get("action") not in ("set", "update", "list"):
            raise ValueError("action must be set, update, or list")
        if args["action"] == "set" and not isinstance(
                args.get("items"), list):
            raise ValueError("set needs items")
        if args["action"] == "update" and (
                not isinstance(args.get("index"), int)
                or args.get("status") not in (
                    "pending", "in_progress", "done")):
            raise ValueError("update needs index and status")

    def execute(self, args):
        try:
            self.validate(args)
            if args["action"] == "list":
                return ToolResult(True, {"items": self.store.load()})
            if args["action"] == "set":
                items = [{"text": str(i.get("text", ""))[:300],
                          "status": i.get("status", "pending")}
                         for i in args["items"] if i.get("text")]
                return ToolResult(True, {"items": self.store.save(items)})
            items = self.store.load()
            index = args["index"]
            if not 0 <= index < len(items):
                return ToolResult(False, {}, "todo index out of range")
            items[index]["status"] = args["status"]
            return ToolResult(True, {"items": self.store.save(items)})
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))


# -- goals -----------------------------------------------------------------

class GoalStore:
    """Durable goals and tracked commitments, one JSON file."""

    def __init__(self, data_dir: str):
        self.path = os.path.join(os.path.abspath(data_dir), "goals.json")

    def load(self) -> list:
        data = _read_json(
            self.path, {"goals": []},
            check=lambda data: isinstance(data, dict)
            and isinstance(data.get("goals", []), list))
        return list(data.get("goals") or [])

    def save(self, goals: list) -> None:
        with _LOCK:
            _atomic_write_json(self.path, {"goals": goals})

    def create(self, title: str, description: str = "",
               kind: str = "goal") -> dict:
        goals = self.load()
        goal = {
            "id": "goal-" + uuid.uuid4().hex[:8],
            "kind": kind if kind in ("goal", "tracked") else "goal",
            "title": str(title)[:200],
            "description": str(description)[:2000],
            "status": "active",
            "created": _now(), "updated": _now(),
            "activity": [{"at": _now(), "text": "created"}],
        }
        goals.append(goal)
        self.save(goals)
        return goal

    def get(self, goal_id: str) -> dict | None:
        for goal in self.load():
            if goal["id"] == goal_id or goal["title"] == goal_id:
                return goal
        return None

    def update(self, goal_id: str, text: str = "",
               status: str = "") -> dict:
        goals = self.load()
        for goal in goals:
            if goal["id"] == goal_id or goal["title"] == goal_id:
                if status:
                    goal["status"] = status
                if text:
                    goal["activity"].append(
                        {"at": _now(), "text": str(text)[:1000]})
                goal["updated"] = _now()
                self.save(goals)
                return goal
        raise ValueError("unknown goal: %s" % goal_id)


class GoalTool(Tool):
    name = "goal"
    description = (
        "Durable goals and tracked commitments across sessions: "
        "create, list, show, log progress, complete, reopen. Log "
        "real progress and outcomes, not routine steps.")

    def __init__(self, data_dir: str):
        self.store = GoalStore(data_dir)
        self.definition = ToolDefinition(
            name=self.name, description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": [
                        "create", "list", "show", "log", "complete",
                        "reopen"]},
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "kind": {"type": "string",
                             "enum": ["goal", "tracked"]},
                    "text": {"type": "string"},
                },
                "required": ["action"], "additionalProperties": False},
            tool_class="local", risk_level="low", parallel_safe=False,
            plan_mode_safe=True)

    def validate(self, args):
        if args.get("action") not in ("create", "list", "show", "log",
                                      "complete", "reopen"):
            raise ValueError("unknown goal action")
        if args["action"] == "create" and not args.get("title"):
            raise ValueError("create needs title")
        if args["action"] in ("show", "log", "complete", "reopen") \
                and not args.get("id"):
            raise ValueError("%s needs id" % args["action"])

    def execute(self, args):
        try:
            self.validate(args)
            action = args["action"]
            if action == "create":
                return ToolResult(True, {"goal": self.store.create(
                    args["title"], args.get("description", ""),
                    args.get("kind", "goal"))})
            if action == "list":
                goals = [{k: g[k] for k in
                          ("id", "kind", "title", "status", "updated")}
                         for g in self.store.load()]
                return ToolResult(True, {"goals": goals})
            if action == "show":
                goal = self.store.get(args["id"])
                if goal is None:
                    return ToolResult(False, {},
                                      "unknown goal: %s" % args["id"])
                return ToolResult(True, {"goal": goal})
            status = {"complete": "completed",
                      "reopen": "active"}.get(action, "")
            goal = self.store.update(args["id"], args.get("text", ""),
                                     status)
            return ToolResult(True, {"goal": goal})
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))


# -- artifacts ---------------------------------------------------------------

class ArtifactStore:
    """Durable deliverables under <workspace>/.styx/artifacts/."""

    def __init__(self, workspace: str):
        self.workspace = os.path.abspath(workspace)
        self.root = os.path.join(self.workspace, ".styx", "artifacts")

    def create(self, title: str, content: str,
               kind: str = "html") -> dict:
        slug = _slug(title)
        directory = os.path.join(self.root, slug)
        os.makedirs(directory, exist_ok=True)
        filename = "index.html" if kind == "html" else "index.md"
        path = os.path.join(directory, filename)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        meta = {"slug": slug, "title": str(title)[:200], "kind": kind,
                "path": os.path.relpath(path, self.workspace),
                "bytes": len(content.encode("utf-8")),
                "updated": _now()}
        _atomic_write_json(os.path.join(directory, "meta.json"), meta)
        return meta

    def list(self) -> list:
        out = []
        if os.path.isdir(self.root):
            for slug in sorted(os.listdir(self.root)):
                meta = _read_json(
                    os.path.join(self.root, slug, "meta.json"), None)
                if meta:
                    out.append(meta)
        return out

    def get(self, slug: str) -> dict | None:
        return _read_json(
            os.path.join(self.root, _slug(slug), "meta.json"), None)

    def delete(self, slug: str) -> dict:
        import shutil
        directory = os.path.join(self.root, _slug(slug))
        if not os.path.isdir(directory):
            raise ValueError("unknown artifact: %s" % slug)
        shutil.rmtree(directory)
        return {"deleted": _slug(slug)}


class ArtifactTool(Tool):
    name = "artifact"
    description = (
        "Durable deliverables: create an HTML space or Markdown "
        "document in the workspace, list and show artifacts, "
        "delete one. Open an HTML artifact with the browser tool "
        "on its file path to verify it renders.")

    def __init__(self, workspace: str):
        self.store = ArtifactStore(workspace)
        self.definition = ToolDefinition(
            name=self.name, description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": [
                        "create", "list", "show", "delete"]},
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "kind": {"type": "string", "enum": ["html", "md"]},
                    "slug": {"type": "string"},
                },
                "required": ["action"], "additionalProperties": False},
            tool_class="local", risk_level="medium",
            parallel_safe=False, plan_mode_safe=False)

    def validate(self, args):
        if args.get("action") not in ("create", "list", "show", "delete"):
            raise ValueError("unknown artifact action")
        if args["action"] == "create" and not (
                args.get("title") and args.get("content")):
            raise ValueError("create needs title and content")
        if args["action"] in ("show", "delete") and not args.get("slug"):
            raise ValueError("%s needs slug" % args["action"])

    def execute(self, args):
        try:
            self.validate(args)
            action = args["action"]
            if action == "create":
                return ToolResult(True, {"artifact": self.store.create(
                    args["title"], args["content"],
                    args.get("kind", "html"))})
            if action == "list":
                return ToolResult(True,
                                  {"artifacts": self.store.list()})
            if action == "show":
                meta = self.store.get(args["slug"])
                if meta is None:
                    return ToolResult(False, {},
                                      "unknown artifact: %s" % args["slug"])
                return ToolResult(True, {"artifact": meta})
            return ToolResult(True, self.store.delete(args["slug"]))
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))


# -- notifications -----------------------------------------------------------

class NotifyTool(Tool):
    name = "notify"
    description = (
        "Queue a notification for the user. The desktop and gateway "
        "surfaces drain the queue; nothing leaves the machine "
        "unless the operator configured a gateway.")

    def __init__(self, data_dir: str):
        self.path = os.path.join(os.path.abspath(data_dir),
                                 "notifications.jsonl")
        self.definition = ToolDefinition(
            name=self.name, description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "urgency": {"type": "string", "enum": [
                        "low", "normal", "high"]},
                },
                "required": ["title"], "additionalProperties": False},
            tool_class="local", risk_level="low", parallel_safe=False,
            plan_mode_safe=True)

    def validate(self, args):
        if not str(args.get("title") or "").strip():
            raise ValueError("notify needs title")

    def execute(self, args):
        try:
            self.validate(args)
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))
        entry = {"at": _now(),
                 "title": redact_text(str(args["title"]))[:200],
                 "body": redact_text(str(args.get("body") or ""))[:2000],
                 "urgency": args.get("urgency", "normal")}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with _LOCK:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
        return ToolResult(True, {"queued": entry})


def read_notifications(data_dir: str, limit: int = 50) -> list:
    path = os.path.join(os.path.abspath(data_dir), "notifications.jsonl")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# -- connectors ----------------------------------------------------------------

class ConnectorRegistry:
    """Operator-defined API connectors from <styx_home>/connectors/*.json.

    Manifest: {name, description, base_url, auth_env (optional env
    var name holding a bearer token), operations: {op: {method,
    path (may contain {param}), description}}}. Secrets come from
    the environment only and are never returned.
    """

    def __init__(self, styx_home: str):
        self.directory = os.path.join(
            os.path.abspath(styx_home) if styx_home
            else os.path.expanduser("~/.styx"), "connectors")

    def manifests(self) -> list:
        out = []
        if os.path.isdir(self.directory):
            for filename in sorted(os.listdir(self.directory)):
                if filename.endswith(".json"):
                    manifest = _read_json(
                        os.path.join(self.directory, filename), None)
                    if isinstance(manifest, dict) \
                            and manifest.get("name"):
                        out.append(manifest)
        return out

    def search(self, query: str) -> list:
        query = str(query or "").lower()
        out = []
        for manifest in self.manifests():
            haystack = (manifest.get("name", "") + " "
                        + manifest.get("description", "")).lower()
            if not query or query in haystack:
                out.append({
                    "name": manifest["name"],
                    "description": manifest.get("description", ""),
                    "operations": sorted(
                        (manifest.get("operations") or {}).keys()),
                })
        return out

    def call(self, name: str, operation: str, params: dict) -> dict:
        manifest = next((m for m in self.manifests()
                         if m["name"] == name), None)
        if manifest is None:
            raise ValueError(
                "unknown connector %r; search first, or add a "
                "manifest under %s" % (name, self.directory))
        operations = manifest.get("operations") or {}
        spec = operations.get(operation)
        if spec is None:
            raise ValueError("connector %s has no operation %r (has: %s)"
                             % (name, operation,
                                ", ".join(sorted(operations))))
        params = dict(params or {})
        path = str(spec.get("path") or "/")
        for key in re.findall(r"\{(\w+)\}", path):
            if key not in params:
                raise ValueError("missing path param: %s" % key)
            path = path.replace(
                "{%s}" % key,
                urllib.parse.quote(str(params.pop(key)), safe=""))
        url = str(manifest.get("base_url") or "").rstrip("/") + path
        method = str(spec.get("method") or "GET").upper()
        headers = {"Accept": "application/json",
                   "User-Agent": "styx-harness"}
        auth_env = str(manifest.get("auth_env") or "")
        if auth_env:
            token = os.environ.get(auth_env, "")
            if not token:
                raise ValueError(
                    "connector %s needs %s set in the environment"
                    % (name, auth_env))
            headers["Authorization"] = "Bearer " + token
        body = None
        if method in ("GET", "DELETE") and params:
            url += "?" + urllib.parse.urlencode(params)
        elif params:
            body = json.dumps(params).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, method=method,
                                         headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read(200000).decode("utf-8", "replace")
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read(200000).decode("utf-8", "replace")
            status = exc.code
        except Exception as exc:
            raise ValueError("connector call failed: %s" % exc)
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"text": raw[:20000]}
        return {"connector": name, "operation": operation,
                "status": status, "data": data}


class ConnectorTool(Tool):
    name = "connector"
    description = (
        "Operator-defined API connectors: search the catalog, list "
        "operations, call one with exact approval. Secrets come "
        "from the environment only.")

    def __init__(self, styx_home: str):
        self.registry = ConnectorRegistry(styx_home)
        self.definition = ToolDefinition(
            name=self.name, description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["search", "call"]},
                    "query": {"type": "string"},
                    "name": {"type": "string"},
                    "operation": {"type": "string"},
                    "params": {"type": "object"},
                },
                "required": ["action"], "additionalProperties": False},
            tool_class="external", risk_level="medium",
            parallel_safe=False, plan_mode_safe=False)

    def validate(self, args):
        if args.get("action") not in ("search", "call"):
            raise ValueError("action must be search or call")
        if args["action"] == "call" and not (
                args.get("name") and args.get("operation")):
            raise ValueError("call needs name and operation")

    def execute(self, args):
        try:
            self.validate(args)
            if args["action"] == "search":
                return ToolResult(True, {"connectors":
                                         self.registry.search(
                                             args.get("query", ""))})
            return ToolResult(True, self.registry.call(
                args["name"], args["operation"], args.get("params") or {}))
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))


def build_stack_tools(workspace: str, data_dir: str, styx_home: str,
                      session_id: str = "") -> list:
    from styx_harness.teams import TeamTool

    return [
        TodoTool(data_dir, session_id),
        GoalTool(data_dir),
        ArtifactTool(workspace),
        NotifyTool(data_dir),
        ConnectorTool(styx_home),
        TeamTool(data_dir, session_id),
    ]


STACK_TOOLS = {"todo", "goal", "artifact", "notify", "connector",
               "team"}
# Actions that only read local stack state. team inbox marks the
# caller's own messages read, local bookkeeping like todo.
STACK_READ_ACTIONS = {
    ("todo", "list"), ("goal", "list"), ("goal", "show"),
    ("artifact", "list"), ("artifact", "show"),
    ("connector", "search"),
    ("team", "list"), ("team", "inbox"), ("team", "task_list"),
}
