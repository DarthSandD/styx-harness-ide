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
- cron: proactive scheduling proposals (Stage 66). The model
  proposes recurring jobs, the human approves the exact canonical
  schedule and prompt, and only then is anything stored.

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


# -- cron (proactive scheduling proposals) ----------------------------------
#
# Stage 66: the model can finally see and propose scheduled work.
# The cron engine (cronjobs.py) and the operator CLI existed since
# Stage 5, but the model had no surface: a gateway user asking for a
# recurring check could only be told to run `styx cron add` by hand.
# This tool is propose-and-approve, never silent scheduling: list,
# show, and history are reads; create, enable, disable, and remove
# are forced exact approvals at high risk (runtime._execute_stack),
# so auto-approve settings, allow rules, the auto reviewer, and
# PreToolUse hook allows can never wave persistent unattended work
# through. The approval card shows the canonical schedule, the next
# fire, and the verbatim prompt, because the stored prompt is a
# future unattended instruction and the human is approving exactly
# that. A schedule grants no authority, and neither does a
# suggestion.
#
# Model-settable fields are minimal (id, schedule, prompt, optional
# jitter). Everything authority-bearing is pinned here, never model
# input: profile and workspace are the current session's, the
# unattended tool policy pre-authorizes nothing (permission_mode
# ask, no allow rules, no allowed-tools list), delivery is file
# only (no gateway target, so no exfiltration channel), prompt jobs
# only (no recipe or skill), and a per-fire budget cap is always
# present so a model-created job never inherits the operator CLI's
# uncapped default. The operator can still change any of this with
# `styx cron` by hand; the model cannot.

CRON_TOOL_MAX_PROMPT_CHARS = 3000

CRON_TOOL_BUDGET = {
    "max_iterations": 20,
    "max_total_tokens": 200000,
    "max_cost_usd": 0,
    "max_session_seconds": 600,
}

_CRON_ACTIONS = ("list", "show", "history", "create", "enable",
                 "disable", "remove")
_CRON_ARG_KEYS = {
    "list": {"action"},
    "show": {"action", "id"},
    "history": {"action", "id", "limit"},
    "create": {"action", "id", "schedule", "prompt",
               "jitter_seconds"},
    "enable": {"action", "id"},
    "disable": {"action", "id"},
    "remove": {"action", "id"},
}


def cron_job_from_args(args: dict, profile: str,
                       workspace: str) -> dict:
    """Canonical job dict for a model-proposed create.

    Shared by the tool and the runtime approval gate so the job the
    human approves (hash-bound key, card detail) is byte-for-byte
    the job that gets stored. Raises ValueError on anything
    invalid; validate_job canonicalizes the schedule and keeps the
    natural-language words in schedule_text.
    """
    from styx_harness.cronjobs import validate_job

    jitter = args.get("jitter_seconds", 0)
    if isinstance(jitter, bool) or not isinstance(jitter, int):
        raise ValueError("jitter_seconds must be an integer")
    for field in ("id", "schedule", "prompt"):
        if not isinstance(args.get(field), str) \
                or not args[field].strip():
            raise ValueError("cron create needs a %s string"
                             % field)
    # The approval card must show the whole prompt verbatim; a
    # prompt too long for the card is a prompt the human cannot
    # consent to. Operator CLI jobs keep no cap.
    if len(args["prompt"]) > CRON_TOOL_MAX_PROMPT_CHARS:
        raise ValueError(
            "cron prompt is %d chars; model-proposed jobs cap at "
            "%d so the approval card shows it whole"
            % (len(args["prompt"]), CRON_TOOL_MAX_PROMPT_CHARS))
    return validate_job({
        "id": args["id"],
        "schedule": args["schedule"],
        "prompt": args["prompt"],
        "profile": str(profile or "default"),
        "workspace": str(workspace or ""),
        "tool_policy": {
            "allow_rules": [],
            "deny_rules": [],
            "allowed_tools": [],
            "permission_mode": "ask",
        },
        "budget": dict(CRON_TOOL_BUDGET),
        "delivery": "file",
        "delivery_target": "",
        "overlap": "skip",
        "missed": "skip",
        "jitter_seconds": jitter,
        "enabled": True,
        "params": {},
    })


def _cron_job_view(job: dict) -> dict:
    """Model-facing summary of one job.

    Reads are free (plan/observe, any gateway principal, a cron
    run itself), so the view carries what the model needs to
    reason about scheduling and nothing authority-bearing: no
    tool_policy allow rules, no delivery target (chat ids, email
    addresses), no params, no budget. The human approval card is
    built from the full stored job in the runtime, not from this.
    """
    from datetime import datetime

    from styx_harness.cronjobs import CronSchedule

    view = {
        "id": job.get("id", ""),
        "schedule": job.get("schedule", ""),
        "enabled": bool(job.get("enabled", True)),
        "profile": job.get("profile", "default"),
        "workspace": job.get("workspace", ""),
        "jitter_seconds": job.get("jitter_seconds", 0),
    }
    if job.get("schedule_text"):
        view["schedule_text"] = job["schedule_text"]
    for kind in ("prompt", "recipe", "skill"):
        if job.get(kind):
            view[kind] = job[kind]
    try:
        view["next_fire"] = CronSchedule(
            job["schedule"]).next_fire(
                datetime.now().astimezone()).isoformat()
    except Exception:
        view["next_fire"] = ""
    return view


def cron_card_text(action: str, job: dict) -> str:
    """Full human approval card for one cron mutation.

    The card is the consent, on every surface (CLI, TUI, desktop,
    gateway, ACP, voice): canonical schedule with its source
    words, next fire, fire frequency, jitter, profile, workspace,
    delivery and target, the whole unattended tool policy, budget,
    and the verbatim prompt/recipe/skill. Enable resurrects
    whatever authority an operator stored on the job, so its card
    must show that authority, not a thinner summary than create.
    Control characters are stripped so a stored prompt cannot
    repaint the terminal card; a prompt too long for the card is
    truncated with an explicit marker and hash, never silently.
    """
    import hashlib
    from datetime import datetime, timedelta

    from styx_harness.cronjobs import CronSchedule

    schedule = CronSchedule(job["schedule"])
    now = datetime.now().astimezone()
    next_fire = schedule.next_fire(now).isoformat()
    fires_week = len(schedule.fires_between(
        now, now + timedelta(days=7)))
    policy = job.get("tool_policy") or {}
    budget = job.get("budget") or {}
    lines = [
        "cron %s %s" % (action, job["id"]),
        "schedule: %s%s" % (
            job["schedule"],
            " (from \"%s\")" % job["schedule_text"]
            if job.get("schedule_text") else ""),
        "next fire: %s (local time)%s" % (
            next_fire,
            ", plus deterministic jitter 0-%ds"
            % job["jitter_seconds"]
            if job.get("jitter_seconds") else ""),
        "fires about %d times in the next 7 days" % fires_week,
        "profile: %s  workspace: %s" % (
            job.get("profile", "default"),
            job.get("workspace") or "(default)"),
        "currently: %s" % ("enabled" if job.get("enabled", True)
                            else "disabled"),
        "delivery: %s%s" % (
            job.get("delivery", "file"),
            " -> %s" % job["delivery_target"]
            if job.get("delivery_target") else ""),
        "runs unattended; exact approvals deny and are recorded",
        "unattended policy: permission_mode %s, allow_rules %s, "
        "deny_rules %s, allowed_tools %s" % (
            policy.get("permission_mode", "ask"),
            policy.get("allow_rules") or "[]",
            policy.get("deny_rules") or "[]",
            policy.get("allowed_tools") or "[] (all)"),
        "budget per fire: %s iterations, %s tokens, %s cost, "
        "%ss (0 = uncapped)" % (
            budget.get("max_iterations", 0),
            budget.get("max_total_tokens", 0),
            budget.get("max_cost_usd", 0),
            budget.get("max_session_seconds", 0)),
    ]
    if job.get("params"):
        lines.append("params: %s" % json.dumps(
            job["params"], sort_keys=True, default=str)[:500])
    for kind in ("prompt", "recipe", "skill"):
        if job.get(kind):
            body = str(job[kind])
            lines.append("%s:" % kind)
            if len(body) > CRON_TOOL_MAX_PROMPT_CHARS:
                digest = hashlib.sha256(
                    body.encode()).hexdigest()[:12]
                lines.append(body[:CRON_TOOL_MAX_PROMPT_CHARS])
                lines.append(
                    "[truncated for display: %d chars total, "
                    "sha256 %s; approval binds the full stored "
                    "text]" % (len(body), digest))
            else:
                lines.append(body)
    text = "\n".join(lines)
    return "".join(
        ch for ch in text
        if ch in "\n\t" or ord(ch) >= 32 and ord(ch) != 127)


def _cron_history_view(entry: dict) -> dict:
    """Run history without summaries, session ids, or delivery."""
    return {
        "job_id": entry.get("job_id", ""),
        "status": entry.get("status", ""),
        "trigger": entry.get("trigger", ""),
        "scheduled_for": entry.get("scheduled_for", ""),
        "started_at": entry.get("started_at", ""),
        "finished_at": entry.get("finished_at", ""),
        "error": str(entry.get("error", "") or "")[:300],
    }


class CronTool(Tool):
    name = "cron"
    description = (
        "Scheduled recurring jobs for this profile. When work "
        "recurs, or the user asks to be reminded or checked on "
        "regularly, propose a job with action create: the user "
        "approves the exact schedule and prompt before anything "
        "is stored, and approved jobs run unattended with exact "
        "approvals denied. list, show, and history read existing "
        "jobs; enable, disable, and remove also need the user's "
        "approval. Schedule is five-field cron or plain words "
        "like 'every weekday at 9am' (local time).")

    def __init__(self, cron_dir: str, profile: str = "default",
                 workspace: str = ""):
        from styx_harness.cronjobs import CronStore

        self.store = CronStore(cron_dir)
        self.profile = str(profile or "default")
        self.workspace = str(workspace or "")
        self.definition = ToolDefinition(
            name=self.name, description=self.description,
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": list(_CRON_ACTIONS)},
                    "id": {"type": "string"},
                    "schedule": {"type": "string"},
                    "prompt": {"type": "string"},
                    "jitter_seconds": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["action"],
                "additionalProperties": False},
            tool_class="local", risk_level="high",
            parallel_safe=False, plan_mode_safe=False,
            # Only the root session proposes persistent work; a
            # subagent (or a cron run itself, which has no
            # approval callback) can never create jobs.
            subagent_inheritable=False)

    def validate(self, args):
        action = args.get("action")
        if action not in _CRON_ACTIONS:
            raise ValueError(
                "action must be one of: %s"
                % ", ".join(_CRON_ACTIONS))
        extra = set(args) - _CRON_ARG_KEYS[action]
        if extra:
            raise ValueError(
                "cron %s does not accept: %s"
                % (action, ", ".join(sorted(extra))))
        if action == "create":
            # Full canonical validation now, so an invalid job
            # fails before the approval card, never after it.
            cron_job_from_args(args, self.profile, self.workspace)
        elif action in ("show", "enable", "disable", "remove"):
            if not isinstance(args.get("id"), str) \
                    or not args["id"].strip():
                raise ValueError("cron %s needs id" % action)

    def execute(self, args):
        try:
            self.validate(args)
            action = args["action"]
            if action == "list":
                return ToolResult(True, {"jobs": [
                    _cron_job_view(job)
                    for job in self.store.load_jobs()]})
            if action == "show":
                job = self.store.get_job(args["id"].strip())
                if job is None:
                    return ToolResult(
                        False, {},
                        "unknown cron job %r" % args["id"])
                return ToolResult(
                    True, {"job": _cron_job_view(job)})
            if action == "history":
                limit = args.get("limit", 20)
                if isinstance(limit, bool) \
                        or not isinstance(limit, int) \
                        or not 1 <= limit <= 100:
                    return ToolResult(
                        False, {},
                        "limit must be an integer 1-100")
                return ToolResult(True, {"history": [
                    _cron_history_view(entry)
                    for entry in self.store.history(
                        str(args.get("id") or "").strip(), limit)]})
            if action == "create":
                job = self.store.add_job(cron_job_from_args(
                    args, self.profile, self.workspace))
                return ToolResult(
                    True, {"job": _cron_job_view(job)})
            if action in ("enable", "disable"):
                job = self.store.set_enabled(
                    args["id"].strip(), action == "enable")
                return ToolResult(
                    True, {"job": _cron_job_view(job)})
            if not self.store.remove_job(args["id"].strip()):
                return ToolResult(
                    False, {},
                    "unknown cron job %r" % args["id"])
            return ToolResult(True, {"removed": args["id"].strip()})
        except ValueError as exc:
            return ToolResult(False, {}, str(exc))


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
                      session_id: str = "", cron_dir: str = "",
                      profile: str = "default") -> list:
    from styx_harness.teams import TeamTool

    if not cron_dir:
        cron_dir = os.path.join(
            os.path.abspath(styx_home) if styx_home
            else os.environ.get("STYX_HOME", "")
            or os.path.expanduser("~/.styx"), "cron")
    return [
        TodoTool(data_dir, session_id),
        GoalTool(data_dir),
        ArtifactTool(workspace),
        NotifyTool(data_dir),
        ConnectorTool(styx_home),
        TeamTool(data_dir, session_id),
        CronTool(cron_dir, profile, str(workspace or "")),
    ]


STACK_TOOLS = {"todo", "goal", "artifact", "notify", "connector",
               "team", "cron"}
# Actions that only read local stack state. team inbox marks the
# caller's own messages read, local bookkeeping like todo.
STACK_READ_ACTIONS = {
    ("todo", "list"), ("goal", "list"), ("goal", "show"),
    ("artifact", "list"), ("artifact", "show"),
    ("connector", "search"),
    ("team", "list"), ("team", "inbox"), ("team", "task_list"),
    ("cron", "list"), ("cron", "show"), ("cron", "history"),
}
