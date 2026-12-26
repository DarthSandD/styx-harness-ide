"""Stage 3 delegation: agent profiles and the delegate envelope.

A profile is a Markdown file with frontmatter (name, description,
model, tools allowlist, permission mode, skills, isolation) and a
body that becomes the child system prompt addition. Profiles load
from the user directory (~/.styx/agents) and, only when the
workspace is trusted, from the project directory
(<workspace>/.styx/agents). An untrusted repository cannot define
agents, exactly as it cannot define skills or hooks.

Built-in profiles: explore (read-only), plan (read-only plus a plan
file), and general (inherits the parent tool set). Hidden system
agents (compaction, title, reflection) are defined here with
deny-all or narrow tool policies for harness-internal use; they are
never listed to the model as delegatable and the delegate tool
refuses them by name.

Permission inheritance is intersection, never union: the child mode
is the stricter of parent mode and profile mode, and the child tool
set is parent tools intersect profile allowlist intersect envelope
allowlist intersect subagent-inheritable tools. Learning never
grants authority: a profile body is prompt text, not permission.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field

PERMISSION_MODES = ("observe", "ask", "auto", "trusted", "plan")
# Higher is stricter. observe outranks plan: both are read-only, and
# observe additionally blocks read-only shell inspection patterns the
# plan mode allows, so the intersection of the two is observe.
# auto sits between trusted and ask: the classifier can
# approve medium actions the human would be asked about in
# ask mode, but high risk and force-approval actions still
# reach the human, unlike trusted risk-class auto-approve.
_MODE_RANK = {"trusted": 0, "auto": 1, "ask": 2, "plan": 3,
              "observe": 4}

READ_ONLY_TOOLS = ["read", "glob", "grep", "lsp"]
# Tools a child may never receive, whatever a profile asks for.
# ask_user stays parent-only: a child question would bypass the
# delegate envelope. advisor is root-only too: second opinions
# are for the session that owns the task, and the per-session
# call cap lives on the root runtime. workflow is root-only too:
# orchestration scripts belong to the session that owns the task,
# and a child spawning workflows would nest spend past the caps.
# MCP tools are inherited
# when the parent has servers configured (child view, schemas
# deferred again, exact approval routed to the parent human);
# the runtime drops them when the parent has no MCP servers.
NEVER_INHERITED = {"ask_user", "goal", "notify", "advisor",
                   "workflow", "cron"}
# Mutating tools removed when the effective child mode is read-only.
READ_ONLY_MODE_REMOVED = {"edit", "write", "memory_propose",
                          "skill_propose", "code", "mcp_call"}

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


@dataclass
class AgentProfile:
    name: str
    description: str = ""
    model: str = ""
    tools: list | None = None  # None means inherit parent tools
    permission_mode: str = ""  # empty means inherit parent mode
    skills: list = field(default_factory=list)
    isolation: str = ""  # empty, "none", or "worktree"
    hidden: bool = False
    source: str = "builtin"  # builtin, user, project, system
    path: str = ""
    body: str = ""

    @property
    def delegatable(self) -> bool:
        return not self.hidden


def builtin_profiles() -> dict:
    profiles = [
        AgentProfile(
            name="explore",
            description="Read-only exploration: search and read the "
                        "workspace, return a summary. Cannot edit, "
                        "run commands, or use the network.",
            tools=list(READ_ONLY_TOOLS),
            permission_mode="observe",
            source="builtin",
            body="You are an exploration subagent. Inspect only; do "
                 "not attempt edits or commands. Return a compact "
                 "summary with file paths and the evidence you "
                 "found. Your summary is the only thing the parent "
                 "sees, so include the facts it needs and nothing "
                 "else.",
        ),
        AgentProfile(
            name="plan",
            description="Read-only planning: inspect the workspace "
                        "and return a step-by-step plan, also saved "
                        "to a plan file. Cannot edit.",
            tools=list(READ_ONLY_TOOLS),
            permission_mode="plan",
            source="builtin",
            body="You are a planning subagent. Inspect the workspace "
                 "read-only and finish with a concrete step-by-step "
                 "plan: files to touch, order, risks, and how each "
                 "step is verified. Do not make changes.",
        ),
        AgentProfile(
            name="general",
            description="General subagent with the parent tool set, "
                        "still bounded by parent permissions, "
                        "approvals, and the delegate envelope.",
            tools=None,
            permission_mode="",
            source="builtin",
            body="You are a general subagent working on one bounded "
                 "objective. Stay inside the objective, the allowed "
                 "paths, and the budget. Verify your result with "
                 "evidence and return a compact summary; your "
                 "transcript is not shared with the parent.",
        ),
        # Hidden system agents. Defined with deny-all or narrow tool
        # policies for harness-internal jobs (Stage 4 reflection and
        # title generation build on these). Not delegatable.
        AgentProfile(
            name="compaction",
            description="Internal: summarize conversation context.",
            tools=[],
            permission_mode="observe",
            hidden=True,
            source="system",
            body="Summarize the given context faithfully and "
                 "compactly. Use no tools.",
        ),
        AgentProfile(
            name="title",
            description="Internal: generate a short session title.",
            tools=[],
            permission_mode="observe",
            hidden=True,
            source="system",
            body="Return one short title for the session. Use no "
                 "tools.",
        ),
        AgentProfile(
            name="reflection",
            description="Internal: propose memory or skill updates "
                        "into the approval inbox.",
            tools=["memory_propose", "skill_propose"],
            permission_mode="ask",
            hidden=True,
            source="system",
            body="Propose curated memory and skill updates only "
                 "through memory_propose and skill_propose. "
                 "Proposals are staged for human approval and "
                 "never take effect on their own.",
        ),
    ]
    return {profile.name: profile for profile in profiles}


def _parse_list_value(value: str) -> list:
    text = (value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return [item.strip().strip("\"'") for item in text.split(",")
            if item.strip()]


def parse_profile_text(text: str, source: str, path: str = "",
                       fallback_name: str = "") -> AgentProfile:
    """Parse one profile Markdown file. Raises ValueError if invalid."""
    match = _FRONTMATTER_RE.match(text or "")
    fields: dict = {}
    body = text or ""
    if match:
        body = text[match.end():]
        current_key = None
        for line in match.group(1).splitlines():
            stripped = line.strip()
            if stripped.startswith("- ") and current_key:
                if not isinstance(fields.get(current_key), list):
                    fields[current_key] = []
                fields[current_key].append(
                    stripped[2:].strip().strip("\"'"))
                continue
            pair = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
            if pair:
                current_key = pair.group(1).lower().replace("-", "_")
                value = pair.group(2).strip()
                fields[current_key] = value
            elif line[:1] in (" ", "\t") and current_key \
                    and isinstance(fields.get(current_key), str):
                fields[current_key] = (
                    fields[current_key] + " " + stripped).strip()
    name = str(fields.get("name") or fallback_name or "").strip()
    if not name or not _NAME_RE.match(name):
        raise ValueError("agent profile at %s has no valid name" % (path or "?"))
    mode = str(fields.get("permission_mode")
               or fields.get("permissionmode") or "").strip().lower()
    if mode and mode not in PERMISSION_MODES:
        raise ValueError(
            "agent profile %s: permission_mode must be one of %s"
            % (name, ", ".join(PERMISSION_MODES)))
    isolation = str(fields.get("isolation") or "").strip().lower()
    if isolation and isolation not in ("none", "worktree"):
        raise ValueError(
            "agent profile %s: isolation must be none or worktree" % name)
    raw_tools = fields.get("tools")
    if raw_tools is None:
        tools = None
    elif isinstance(raw_tools, list):
        tools = [str(item).strip() for item in raw_tools if str(item).strip()]
    else:
        tools = _parse_list_value(str(raw_tools))
    raw_skills = fields.get("skills")
    if isinstance(raw_skills, list):
        skills = [str(item).strip() for item in raw_skills if str(item).strip()]
    elif raw_skills:
        skills = _parse_list_value(str(raw_skills))
    else:
        skills = []
    hidden_raw = str(fields.get("hidden") or "").strip().lower()
    return AgentProfile(
        name=name,
        description=str(fields.get("description") or "").strip(),
        model=str(fields.get("model") or "").strip(),
        tools=tools,
        permission_mode=mode,
        skills=skills,
        isolation=isolation,
        hidden=hidden_raw in ("true", "yes", "1"),
        source=source,
        path=path,
        body=body.strip(),
    )


def _discover_in(root: str, source: str, into: dict, warnings: list) -> None:
    if not root or not os.path.isdir(root):
        return
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return
    for entry in entries:
        if not entry.endswith(".md"):
            continue
        path = os.path.join(root, entry)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8",
                      errors="replace") as handle:
                text = handle.read(65536)
            profile = parse_profile_text(
                text, source=source, path=path,
                fallback_name=entry[:-3])
        except (OSError, ValueError) as exc:
            warnings.append("Skipped agent profile %s: %s" % (path, exc))
            continue
        existing = into.get(profile.name)
        if existing is not None and existing.hidden \
                and existing.source == "system":
            warnings.append(
                "Agent profile %r from %s cannot override the hidden "
                "system agent of the same name" % (profile.name, source))
            continue
        if existing is not None and existing.source != source:
            warnings.append(
                "Agent profile %r from %s overrides the %s copy"
                % (profile.name, source, existing.source))
        into[profile.name] = profile


class ProfileLibrary:
    def __init__(self, profiles: dict, warnings: list):
        self.profiles = profiles
        self.warnings = warnings

    @classmethod
    def discover(cls, workspace, trusted: bool, user_home=None,
                 styx_home=None):
        from styx_harness.settings import styx_home_dir

        workspace = os.path.abspath(os.path.expanduser(str(workspace)))
        profiles = builtin_profiles()
        warnings: list = []
        _discover_in(os.path.join(
            styx_home_dir(user_home, styx_home), "agents"), "user",
                     profiles, warnings)
        project_dir = os.path.join(workspace, ".styx", "agents")
        if os.path.isdir(project_dir):
            if trusted:
                _discover_in(project_dir, "project", profiles, warnings)
            else:
                warnings.append(
                    "Skipped project agent profiles at %s: workspace "
                    "is not trusted." % project_dir)
        return cls(profiles, warnings)

    def get(self, name: str):
        return self.profiles.get((name or "").strip())

    def delegatable(self) -> list:
        return [self.profiles[name] for name in sorted(self.profiles)
                if self.profiles[name].delegatable]

    def render_index(self) -> str:
        """Name plus description only, for the parent prompt.

        Hidden system agents are never listed. Profile bodies and
        tool allowlists stay out of the parent context.
        """
        lines = ["Delegatable subagent profiles (delegate tool). "
                 "Each child runs with fresh context and returns "
                 "only a summary plus metadata; child permissions "
                 "are the intersection of yours and the profile, "
                 "never wider:"]
        for profile in self.delegatable():
            description = profile.description[:200]
            lines.append("- %s: %s" % (profile.name, description))
        return "\n".join(lines)


def intersect_mode(parent_mode: str, profile_mode: str) -> str:
    """The stricter of the two modes; a child never exceeds parent."""
    parent = parent_mode if parent_mode in _MODE_RANK else "ask"
    if not profile_mode:
        return parent
    profile = profile_mode if profile_mode in _MODE_RANK else "ask"
    return parent if _MODE_RANK[parent] >= _MODE_RANK[profile] else profile


def intersect_tools(parent_tools, profile: AgentProfile,
                    envelope_tools, effective_mode: str,
                    allowed_paths) -> list:
    """Parent tools, narrowed by profile, envelope, and mode.

    allowed_paths additionally removes bash and code: a shell or a
    script can read any workspace path, so keeping them would make
    the path restriction decorative.
    """
    tools = set(parent_tools)
    if profile.tools is not None:
        tools &= set(profile.tools)
    if envelope_tools is not None:
        tools &= set(envelope_tools)
    tools -= NEVER_INHERITED
    if effective_mode in ("observe", "plan"):
        tools -= READ_ONLY_MODE_REMOVED
    if allowed_paths:
        tools -= {"bash", "code"}
    return sorted(tools)


class FanoutBudget:
    """Stage 65 aggregate spend ceiling across a whole fan-out.

    Per-child caps alone let N parallel children each spend up to
    the parent cap, so the aggregate could reach N times the cap.
    This ledger is shared by every descendant of one root runtime.
    Each child gets a reservation entry: an explicit envelope ask
    reserves that headroom before the child starts so parallel
    siblings see it, while a child with no ask reserves nothing
    and cannot starve siblings. Every descendant debits its own
    turns live against the ledger and against every ancestor
    reservation, drawing reserved headroom down as it is spent,
    so spent plus reserved never double-counts. A nested child
    draws its grant from its parent's reserved headroom first.
    A descendant stops when aggregate spend, or any ancestor
    reservation's subtree spend, crosses its cap; overshoot is
    bounded by the turns already in flight when it crosses. A
    ceiling of 0 means no aggregate limit on that axis. Cost only
    accumulates when the provider (or the local price table)
    actually reported it, the same honesty rule as the session
    cost budget: unknown cost is never invented, so a cost
    ceiling cannot bind a route that reports no cost, and a
    mixed known/unknown total is a lower bound.
    """

    def __init__(self, max_tokens: int = 0, max_cost_usd: float = 0.0):
        self.max_tokens = max(0, int(max_tokens or 0))
        self.max_cost_usd = max(0.0, float(max_cost_usd or 0.0))
        self.spent_tokens = 0
        self.spent_cost_usd = 0.0
        self.cost_known = False
        self._entries: dict = {}
        self._next_id = 0
        self._lock = threading.Lock()

    def _reserved(self, axis: str) -> float:
        return sum(entry[axis] for entry in self._entries.values())

    def reserve(self, want_tokens: int, want_cost_usd: float,
                limit_tokens: int = 0, limit_cost_usd: float = 0.0,
                parent_id=None) -> dict:
        """Grant a child's cap against the aggregate ceiling.

        want_* is the envelope's explicit ask (0 = none, reserves
        nothing); limit_* is an outside cap such as the parent's
        remaining budget (0 = none); parent_id is the spawning
        runtime's reservation, whose reserved headroom the child
        may draw from. Returns {id, tokens, cost_usd, reason}; a
        granted cap of 0 on an axis means unlimited on that axis.
        When the available headroom is exhausted, reason names it
        and the child must not start.
        """
        want_tokens = max(0, int(want_tokens or 0))
        want_cost_usd = max(0.0, float(want_cost_usd or 0.0))
        with self._lock:
            parent = self._entries.get(parent_id) or {}
            caps = [v for v in (want_tokens, int(limit_tokens or 0))
                    if v]
            granted_tokens = min(caps) if caps else 0
            reserved_tokens = 0
            if self.max_tokens:
                available = (self.max_tokens - self.spent_tokens
                             - self._reserved("reserved_tokens")
                             + parent.get("reserved_tokens", 0))
                if available <= 0:
                    return {"id": None, "tokens": 0, "cost_usd": 0.0,
                            "reason": (
                                "fan-out aggregate token ceiling "
                                "exhausted (%d spent or reserved of "
                                "%d); child not started"
                                % (self.spent_tokens
                                   + self._reserved("reserved_tokens"),
                                   self.max_tokens))}
                granted_tokens = (available if not granted_tokens
                                  else min(granted_tokens, available))
                reserved_tokens = granted_tokens if want_tokens else 0
            elif want_tokens:
                reserved_tokens = granted_tokens
            cost_caps = [v for v in (want_cost_usd,
                                     float(limit_cost_usd or 0.0)) if v]
            granted_cost = min(cost_caps) if cost_caps else 0.0
            reserved_cost = 0.0
            if self.max_cost_usd:
                available_cost = (
                    self.max_cost_usd - self.spent_cost_usd
                    - self._reserved("reserved_cost_usd")
                    + parent.get("reserved_cost_usd", 0.0))
                if available_cost <= 0:
                    return {"id": None, "tokens": 0, "cost_usd": 0.0,
                            "reason": (
                                "fan-out aggregate cost ceiling "
                                "exhausted (%.6f spent or reserved "
                                "of %.6f USD); child not started"
                                % (self.spent_cost_usd
                                   + self._reserved(
                                       "reserved_cost_usd"),
                                   self.max_cost_usd))}
                granted_cost = (available_cost if not granted_cost
                                else min(granted_cost, available_cost))
                reserved_cost = granted_cost if want_cost_usd else 0.0
            elif want_cost_usd:
                reserved_cost = granted_cost
            # No transfer bookkeeping: the parent's reserved
            # headroom stays on its entry and every descendant
            # debit draws it down, so the availability formula
            # above (ceiling - spent - reserved + parent
            # reserved) is what lets a nested child draw from
            # its parent's ask without double-committing.
            self._next_id += 1
            entry_id = self._next_id
            self._entries[entry_id] = {
                "cap_tokens": granted_tokens,
                "cap_cost_usd": granted_cost,
                "reserved_tokens": reserved_tokens,
                "reserved_cost_usd": reserved_cost,
                "spent_tokens": 0,
                "spent_cost_usd": 0.0,
                "cost_known": False,
            }
            return {"id": entry_id, "tokens": granted_tokens,
                    "cost_usd": granted_cost, "reason": ""}

    def debit(self, chain, tokens: int, cost_usd,
              cost_known: bool) -> None:
        """Record one descendant turn's actual spend, live.

        Draws down reserved headroom on every ancestor entry in
        chain, so spent plus reserved stays the committed total.
        """
        tokens = max(0, int(tokens or 0))
        with self._lock:
            self.spent_tokens += tokens
            if cost_known and cost_usd is not None:
                self.spent_cost_usd += max(0.0, float(cost_usd))
                self.cost_known = True
            for entry_id in chain or ():
                entry = self._entries.get(entry_id)
                if entry is None:
                    continue
                entry["spent_tokens"] += tokens
                entry["reserved_tokens"] = max(
                    0, entry["reserved_tokens"] - tokens)
                if cost_known and cost_usd is not None:
                    entry["spent_cost_usd"] += max(0.0, float(cost_usd))
                    entry["cost_known"] = True
                    entry["reserved_cost_usd"] = max(
                        0.0, entry["reserved_cost_usd"]
                        - float(cost_usd))

    def settle(self, entry_id) -> None:
        """Release a child's reservation when it finishes.

        Actual spend was already debited live per turn, so
        settling only frees the remaining reserved headroom.
        Identity-based: settling twice, or after a deferred
        timeout settle, cannot steal a sibling's reservation.
        """
        with self._lock:
            self._entries.pop(entry_id, None)

    def exceeded(self, chain=()) -> str:
        """Stop reason when aggregate or subtree spend crossed."""
        with self._lock:
            if self.max_tokens and self.spent_tokens > self.max_tokens:
                return ("stopped: fan-out aggregate token ceiling "
                        "exceeded (%d > %d)"
                        % (self.spent_tokens, self.max_tokens))
            if (self.max_cost_usd and self.cost_known
                    and self.spent_cost_usd > self.max_cost_usd):
                return ("stopped: fan-out aggregate cost ceiling "
                        "exceeded (%.6f > %.6f USD)"
                        % (self.spent_cost_usd, self.max_cost_usd))
            for entry_id in chain or ():
                entry = self._entries.get(entry_id)
                if entry is None:
                    continue
                if (entry["cap_tokens"]
                        and entry["spent_tokens"]
                        > entry["cap_tokens"]):
                    return ("stopped: subagent budget exceeded "
                            "(%d > %d tokens in this subtree)"
                            % (entry["spent_tokens"],
                               entry["cap_tokens"]))
                if (entry["cap_cost_usd"] and entry["cost_known"]
                        and entry["spent_cost_usd"]
                        > entry["cap_cost_usd"]):
                    return ("stopped: subagent budget exceeded "
                            "(%.6f > %.6f USD in this subtree)"
                            % (entry["spent_cost_usd"],
                               entry["cap_cost_usd"]))
            return ""

    def snapshot(self) -> dict:
        with self._lock:
            reserved_tokens = self._reserved("reserved_tokens")
            reserved_cost = self._reserved("reserved_cost_usd")
            return {
                "max_tokens": self.max_tokens,
                "max_cost_usd": self.max_cost_usd,
                "spent_tokens": self.spent_tokens,
                "spent_cost_usd": (self.spent_cost_usd
                                   if self.cost_known else None),
                "cost_known": self.cost_known,
                "reserved_tokens": reserved_tokens,
                "reserved_cost_usd": reserved_cost,
                "remaining_tokens": (
                    max(0, self.max_tokens - self.spent_tokens
                        - reserved_tokens)
                    if self.max_tokens else None),
                "remaining_cost_usd": (
                    max(0.0, self.max_cost_usd - self.spent_cost_usd
                        - reserved_cost)
                    if self.max_cost_usd else None),
            }


def normalize_envelope(args) -> dict:
    """Validate delegate arguments into a structured envelope.

    Raises ValueError with a model-readable message on bad input.
    """
    if not isinstance(args, dict):
        raise ValueError("delegate arguments must be an object")
    objective = str(args.get("objective") or args.get("task")
                    or "").strip()
    resume_session_id = str(
        args.get("resume_session_id") or "").strip()
    if not objective and not resume_session_id:
        raise ValueError("delegate needs a non-empty objective")
    if resume_session_id and not all(
            c.isalnum() or c in "-_" for c in resume_session_id):
        raise ValueError("resume_session_id is not a session id")
    profile_name = str(args.get("profile") or args.get("agent")
                       or "general").strip() or "general"
    budget_raw = args.get("budget") or {}
    if not isinstance(budget_raw, dict):
        raise ValueError("delegate budget must be an object")

    def budget_int(key, flat_key=None):
        value = budget_raw.get(key, args.get(flat_key or key))
        if value is None:
            return 0
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or value < 0:
            raise ValueError("delegate budget %s must be a "
                             "non-negative number" % key)
        return int(value)

    def budget_float(key):
        value = budget_raw.get(key, args.get(key))
        if value is None:
            return 0.0
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or value < 0:
            raise ValueError("delegate budget %s must be a "
                             "non-negative number" % key)
        return float(value)

    allowed_tools = args.get("allowed_tools")
    if allowed_tools is not None:
        if not isinstance(allowed_tools, list) or not all(
                isinstance(item, str) for item in allowed_tools):
            raise ValueError("allowed_tools must be a list of tool names")
        allowed_tools = [item.strip() for item in allowed_tools
                         if item.strip()]
    allowed_paths = args.get("allowed_paths") or []
    if not isinstance(allowed_paths, list) or not all(
            isinstance(item, str) for item in allowed_paths):
        raise ValueError("allowed_paths must be a list of paths")
    allowed_paths = [item.strip().strip("/") for item in allowed_paths
                     if item.strip() and item.strip() not in (".", "./")]
    for path in allowed_paths:
        if os.path.isabs(path) or path == ".." \
                or path.startswith("../") or "/../" in path:
            raise ValueError(
                "allowed_paths must stay inside the workspace: %s" % path)
    isolation = str(args.get("isolation") or "").strip().lower()
    if isolation and isolation not in ("none", "worktree"):
        raise ValueError("isolation must be none or worktree")
    output_schema = args.get("output_schema")
    if output_schema is not None and not isinstance(output_schema, dict):
        raise ValueError("output_schema must be a JSON Schema object")
    verification = args.get("verification", "")
    if isinstance(verification, bool):
        verification = "required" if verification else ""
    depth = args.get("depth")
    if depth is not None and (isinstance(depth, bool)
                              or not isinstance(depth, int) or depth < 0):
        raise ValueError("depth must be a non-negative integer")
    return {
        "objective": objective,
        "resume_session_id": resume_session_id,
        "context": str(args.get("context") or "").strip(),
        "profile": profile_name,
        "allowed_tools": allowed_tools,
        "allowed_paths": allowed_paths,
        "budget": {
            "iterations": budget_int("iterations", "max_iterations"),
            "tokens": budget_int("tokens", "max_tokens"),
            "time_seconds": budget_float("time_seconds"),
            "cost_usd": budget_float("cost_usd"),
        },
        "depth": depth,
        "isolation": isolation,
        "output_schema": output_schema,
        "verification": str(verification or "").strip(),
        "keep_worktree": bool(args.get("keep_worktree", False)),
    }


DELEGATE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "delegate",
        "description": (
            "Delegate one bounded objective to a subagent profile. "
            "The child runs with fresh context, permissions "
            "intersected with yours (never wider), and returns only "
            "a summary plus metadata, not its transcript. Batch "
            "several delegate calls in one turn to run children in "
            "parallel. Use explore for read-only investigation, "
            "plan for a plan, general for bounded work. To "
            "continue an interrupted child of this session, pass "
            "resume_session_id with its child_session_id; the "
            "stored envelope, tools, and conversation are "
            "restored, never widened."),
        "parameters": {
            "type": "object",
            "properties": {
                "objective": {"type": "string"},
                "context": {"type": "string"},
                "profile": {"type": "string"},
                "allowed_tools": {"type": "array",
                                  "items": {"type": "string"}},
                "allowed_paths": {"type": "array",
                                  "items": {"type": "string"}},
                "budget": {
                    "type": "object",
                    "properties": {
                        "iterations": {"type": "integer"},
                        "tokens": {"type": "integer"},
                        "time_seconds": {"type": "number"},
                        "cost_usd": {"type": "number"},
                    },
                    "additionalProperties": False,
                },
                "depth": {"type": "integer"},
                "isolation": {"type": "string",
                              "enum": ["none", "worktree"]},
                "output_schema": {"type": "object"},
                "verification": {"type": "string"},
                "keep_worktree": {"type": "boolean"},
                "resume_session_id": {"type": "string"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}
