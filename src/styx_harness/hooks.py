"""Deterministic lifecycle hooks for the Styx harness.

Hooks are user-configured deterministic code, not model input. They run
because the user configured them in settings (or registered them in
code), and their output is never treated as an instruction from the
model. A PreToolUse hook that denies a tool call has its reason returned
to the model as a tool error, so the model can see why the call was
blocked and adjust.
"""

import fnmatch
import json
import subprocess
from dataclasses import dataclass, field

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit",
          "SessionStart", "SessionEnd", "Stop")


@dataclass
class HookResult:
    decision: str = "none"
    reason: str = ""
    outputs: list = field(default_factory=list)


def _matcher_matches(matcher, tool_name):
    if matcher is None:
        matcher = ""
    matcher = str(matcher).strip()
    if matcher == "" or matcher == "*":
        return True
    if not tool_name:
        return False
    tool_name = str(tool_name)
    for alternative in matcher.split("|"):
        alternative = alternative.strip()
        if alternative == "" or alternative == "*":
            return True
        if fnmatch.fnmatchcase(tool_name.lower(), alternative.lower()):
            return True
    return False


class HookRunner:
    def __init__(self, hooks=None, cwd=".", timeout_seconds=10.0):
        self.cwd = cwd
        self.timeout_seconds = timeout_seconds
        self._hooks = {}
        if hooks:
            for event, entries in hooks.items():
                for entry in entries or []:
                    hook = self._normalize(entry)
                    if hook is not None:
                        self._hooks.setdefault(event, []).append(hook)

    @staticmethod
    def _normalize(entry):
        # Accept a bare hook dict or a (hook_dict, scope) tuple as
        # produced by settings.load_settings.
        scope = None
        if isinstance(entry, (tuple, list)) and len(entry) == 2 \
                and isinstance(entry[0], dict):
            entry, scope = entry
        if not isinstance(entry, dict):
            return None
        command = entry.get("command")
        if not isinstance(command, str) or not command:
            return None
        return {"matcher": entry.get("matcher", "") or "",
                "command": command, "scope": scope, "fn": None}

    def add_callable(self, event, matcher, fn):
        self._hooks.setdefault(event, []).append(
            {"matcher": matcher or "", "command": None,
             "scope": None, "fn": fn})

    def has_hooks(self, event):
        return bool(self._hooks.get(event))

    def run(self, event, payload):
        payload = dict(payload or {})
        payload.setdefault("event", event)
        tool_name = payload.get("tool_name")
        result = HookResult()
        saw_allow = False
        allow_reason = ""
        for hook in self._hooks.get(event, []):
            if not _matcher_matches(hook["matcher"], tool_name):
                continue
            decision, reason, output = self._run_one(event, hook, payload)
            result.outputs.append(output)
            if decision == "deny":
                result.decision = "deny"
                result.reason = reason
                return result
            if decision == "allow" and not saw_allow:
                saw_allow = True
                allow_reason = reason
        if saw_allow:
            result.decision = "allow"
            result.reason = allow_reason
        return result

    def _run_one(self, event, hook, payload):
        if hook["fn"] is not None:
            return self._run_callable(event, hook, payload)
        return self._run_command(event, hook, payload)

    def _run_callable(self, event, hook, payload):
        output = {"event": event, "matcher": hook["matcher"],
                  "kind": "callable"}
        try:
            value = hook["fn"](payload)
        except Exception as exc:  # a broken hook must not crash the run
            output["error"] = "callable hook raised: %s" % exc
            return "none", "", output
        decision, reason = "none", ""
        if isinstance(value, bool):
            decision = "allow" if value else "deny"
            if not value:
                reason = "Denied by hook"
        elif isinstance(value, dict):
            raw = str(value.get("decision", "")).lower()
            if raw in ("deny", "allow"):
                decision = raw
                reason = str(value.get("reason", "") or "")
        output["decision"] = decision
        if reason:
            output["reason"] = reason
        return decision, reason, output

    def _run_command(self, event, hook, payload):
        output = {"event": event, "matcher": hook["matcher"],
                  "kind": "command", "command": hook["command"]}
        if hook.get("scope"):
            output["scope"] = hook["scope"]
        try:
            proc = subprocess.run(
                ["sh", "-c", hook["command"]],
                input=json.dumps(payload),
                capture_output=True, text=True,
                cwd=self.cwd, timeout=self.timeout_seconds)
        except subprocess.TimeoutExpired:
            output["error"] = ("hook timed out after %s seconds"
                               % self.timeout_seconds)
            return "none", "", output
        except OSError as exc:
            output["error"] = "hook failed to start: %s" % exc
            return "none", "", output
        output["exit_code"] = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        if stdout.strip():
            output["stdout"] = stdout.strip()
        if stderr.strip():
            output["stderr"] = stderr.strip()
        if proc.returncode == 2:
            reason = stderr.strip() or stdout.strip() or "Denied by hook"
            output["decision"] = "deny"
            output["reason"] = reason
            return "deny", reason, output
        if proc.returncode == 0:
            decision, reason = "none", ""
            text = stdout.strip()
            if text:
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    raw = str(parsed.get("decision", "")).lower()
                    if raw in ("deny", "allow"):
                        decision = raw
                        reason = str(parsed.get("reason", "") or "")
            output["decision"] = decision
            if reason:
                output["reason"] = reason
            return decision, reason, output
        output["error"] = "hook exited with code %d" % proc.returncode
        return "none", "", output
