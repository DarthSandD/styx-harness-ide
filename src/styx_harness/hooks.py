"""Deterministic lifecycle hooks for the Styx harness.

Hooks are user-configured deterministic code, not model input. They run
because the user configured them in settings (or registered them in
code), and their output is never treated as an instruction from the
model. A PreToolUse hook that denies a tool call has its reason returned
to the model as a tool error, so the model can see why the call was
blocked and adjust.

A hook may also return additionalContext (under hookSpecificOutput,
or top-level) and a top-level systemMessage. Context is sanitized,
capped, accumulated across hooks in order, and injected by the
runtime labelled as hook output; systemMessage is surfaced to the
user and never injected.

On PreToolUse a hook may also return
hookSpecificOutput.updatedInput (an object replacing the tool
input; when several hooks return one the last wins, and later
hooks see the updated input) and
hookSpecificOutput.permissionDecision ("allow", "deny", or
"ask", with optional permissionDecisionReason). Across hooks
the precedence is deny > ask > allow; a top-level
decision "deny"/"block" (or exit 2) also denies and wins over
any permissionDecision. The runtime applies the updated input
before approval, so the human approves exactly what executes,
and a hook "allow" only skips the approval prompt: plan/observe
blocks, deny permission rules, prohibited commands, and
high-risk exact approvals still apply. Hooks come only from
user-configured settings or code: untrusted workspace settings
cannot inject them (see settings.load_settings).
"""

import fnmatch
import json
import re
import subprocess
from dataclasses import dataclass, field

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit",
          "SessionStart", "SessionEnd", "Stop",
          "PreCompact", "PostCompact",
          "SubagentStart", "SubagentStop")

# Caps for hook-supplied text (additionalContext, systemMessage).
# A hook is user-configured code, but its output still lands in the
# model context or the terminal, so it is sanitized and bounded.
MAX_HOOK_TEXT_CHARS = 10000
MAX_HOOK_TEXT_TOTAL_CHARS = 30000
_TRUNCATION_MARKER = "\n[hook text truncated]"
# ANSI CSI sequences first, then remaining control characters.
# Newline and tab survive; carriage return and ESC do not.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass
class HookResult:
    decision: str = "none"
    reason: str = ""
    outputs: list = field(default_factory=list)
    # Sanitized additionalContext strings in hook order, and
    # systemMessage strings likewise. Contexts collected up to and
    # including a denying hook are kept here; the runtime decides
    # whether a denied event may inject them (it may not, except
    # PostToolUse, where the tool already ran).
    additional_context: list = field(default_factory=list)
    system_messages: list = field(default_factory=list)
    # PreToolUse only: "" or "allow"/"ask" here ("deny" is folded
    # into decision/reason above so every existing deny path
    # blocks unchanged), plus the winning updatedInput or None.
    permission_decision: str = ""
    permission_reason: str = ""
    updated_input: object = None


def _clean_hook_text(value, field_name, warnings):
    """Sanitize one hook text field; None when unusable.

    Non-strings and whitespace-only strings are dropped with a
    warning, never an exception. Terminal control characters are
    stripped (newline and tab kept) and the result is capped.
    """
    if not isinstance(value, str):
        warnings.append("%s ignored: not a string" % field_name)
        return None
    text = _CONTROL_RE.sub("", _ANSI_RE.sub("", value))
    if not text.strip():
        warnings.append("%s ignored: empty" % field_name)
        return None
    if len(text) > MAX_HOOK_TEXT_CHARS:
        text = (text[:MAX_HOOK_TEXT_CHARS - len(_TRUNCATION_MARKER)]
                + _TRUNCATION_MARKER)
    return text


def parse_hook_output(event, parsed, output):
    """Parse one hook output dict (command JSON or callable return).

    Returns (decision, reason, contexts, system_messages,
    permission_decision, permission_reason, updated_input).
    The primary context location is
    hookSpecificOutput.additionalContext; a top-level
    additionalContext is also accepted, and both are collected
    (hookSpecificOutput first) when present. A
    hookSpecificOutput whose hookEventName names a different event
    is ignored with a warning, while top-level decision/reason and
    additionalContext still apply.

    permissionDecision ("allow"/"deny"/"ask") and updatedInput
    (an object) are PreToolUse-only: on any other event, or with
    an invalid value, they are ignored with a warning, never an
    exception. A permissionDecision "deny" is folded into the
    returned decision/reason so existing deny paths block it
    unchanged; "allow"/"ask" ride separately for the runtime's
    approval flow. Top-level decision "block" is a deny alias
    and wins over a permissionDecision in the same output.
    """
    warnings = output.setdefault("warnings", [])
    decision, reason = "none", ""
    raw = str(parsed.get("decision", "")).lower()
    if raw in ("deny", "block"):
        decision = "deny"
        reason = str(parsed.get("reason", "") or "")
    elif raw == "allow":
        decision = "allow"
        reason = str(parsed.get("reason", "") or "")
    contexts = []
    permission_decision, permission_reason = "", ""
    updated_input = None
    specific = parsed.get("hookSpecificOutput")
    if specific is not None:
        if not isinstance(specific, dict):
            warnings.append("hookSpecificOutput ignored: not an object")
        else:
            named = specific.get("hookEventName")
            if named is not None and str(named) != event:
                warnings.append(
                    "hookSpecificOutput ignored: hookEventName %r "
                    "does not match %s" % (str(named), event))
            else:
                if "additionalContext" in specific:
                    cleaned = _clean_hook_text(
                        specific.get("additionalContext"),
                        "additionalContext", warnings)
                    if cleaned is not None:
                        contexts.append(cleaned)
                if "permissionDecision" in specific:
                    value = specific.get("permissionDecision")
                    normalized = (value.strip().lower()
                                  if isinstance(value, str) else "")
                    if event != "PreToolUse":
                        warnings.append(
                            "permissionDecision ignored: only "
                            "PreToolUse hooks may set it")
                    elif normalized not in ("allow", "deny", "ask"):
                        warnings.append(
                            "permissionDecision ignored: %r is not "
                            "allow, deny, or ask" % (value,))
                    else:
                        permission_decision = normalized
                        raw_reason = specific.get(
                            "permissionDecisionReason")
                        if raw_reason is not None:
                            if isinstance(raw_reason, str):
                                permission_reason = raw_reason
                            else:
                                warnings.append(
                                    "permissionDecisionReason "
                                    "ignored: not a string")
                if "updatedInput" in specific:
                    value = specific.get("updatedInput")
                    if event != "PreToolUse":
                        warnings.append(
                            "updatedInput ignored: only PreToolUse "
                            "hooks may set it")
                    elif not isinstance(value, dict):
                        warnings.append(
                            "updatedInput ignored: not an object")
                    else:
                        # Copy: the hook's dict must not alias the
                        # arguments the runtime later mutates.
                        updated_input = dict(value)
    if permission_decision == "deny" and decision != "deny":
        decision = "deny"
        reason = permission_reason or reason
    if "additionalContext" in parsed:
        cleaned = _clean_hook_text(parsed.get("additionalContext"),
                                   "additionalContext", warnings)
        if cleaned is not None:
            contexts.append(cleaned)
    system_messages = []
    if "systemMessage" in parsed:
        cleaned = _clean_hook_text(parsed.get("systemMessage"),
                                   "systemMessage", warnings)
        if cleaned is not None:
            system_messages.append(cleaned)
    if not warnings:
        del output["warnings"]
    return (decision, reason, contexts, system_messages,
            permission_decision, permission_reason, updated_input)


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
        # Matcher subject: tool name for tool events, trigger for
        # compaction, profile name for subagents. matcher_value is
        # an internal routing field, not part of the hook payload.
        tool_name = payload.pop("matcher_value", None) \
            or payload.get("tool_name")
        result = HookResult()
        saw_allow = False
        allow_reason = ""
        # permissionDecision precedence across hooks:
        # deny > ask > allow. Deny (top-level, exit 2, or
        # permissionDecision) stops the chain immediately, as
        # before; ask/allow accumulate so a later hook can still
        # raise allow to ask, never the reverse.
        permission_rank = {"allow": 1, "ask": 2}
        for hook in self._hooks.get(event, []):
            if not _matcher_matches(hook["matcher"], tool_name):
                continue
            (decision, reason, output, contexts, system_messages,
             permission, permission_reason,
             updated_input) = self._run_one(event, hook, payload)
            result.outputs.append(output)
            self._accumulate(result.additional_context, contexts,
                             output, "additionalContext")
            self._accumulate(result.system_messages, system_messages,
                             output, "systemMessage")
            if decision == "deny":
                result.decision = "deny"
                result.reason = reason
                # A denied call never executes, so no updated
                # input or permission grant rides along; the
                # per-hook output still records that the hook
                # tried to set them.
                result.permission_decision = (
                    "deny" if permission == "deny" else "")
                result.permission_reason = (
                    permission_reason if permission == "deny" else "")
                result.updated_input = None
                return result
            if updated_input is not None:
                # Last updatedInput wins; later hooks see the
                # updated tool_input, so they judge (and may
                # further replace) what would actually run.
                result.updated_input = updated_input
                payload["tool_input"] = dict(updated_input)
            if permission in permission_rank and permission_rank[
                    permission] > permission_rank.get(
                        result.permission_decision, 0):
                result.permission_decision = permission
                result.permission_reason = permission_reason
            if decision == "allow" and not saw_allow:
                saw_allow = True
                allow_reason = reason
        if saw_allow:
            result.decision = "allow"
            result.reason = allow_reason
        return result

    @staticmethod
    def _accumulate(collected, new_items, output, field_name):
        """Append hook text in order under the total cap.

        The item that crosses the cap is truncated to fit (with a
        marker); anything after it is dropped. Both are recorded as
        warnings on the hook output, never silently.
        """
        total = sum(len(item) for item in collected)
        for item in new_items:
            room = MAX_HOOK_TEXT_TOTAL_CHARS - total
            if room <= 0:
                output.setdefault("warnings", []).append(
                    "%s dropped: total cap of %d chars reached"
                    % (field_name, MAX_HOOK_TEXT_TOTAL_CHARS))
                continue
            if len(item) > room:
                if room > len(_TRUNCATION_MARKER):
                    item = (item[:room - len(_TRUNCATION_MARKER)]
                            + _TRUNCATION_MARKER)
                    collected.append(item)
                    total += len(item)
                output.setdefault("warnings", []).append(
                    "%s truncated: total cap of %d chars reached"
                    % (field_name, MAX_HOOK_TEXT_TOTAL_CHARS))
                continue
            collected.append(item)
            total += len(item)

    def _run_one(self, event, hook, payload):
        if hook["fn"] is not None:
            return self._run_callable(event, hook, payload)
        return self._run_command(event, hook, payload)

    @staticmethod
    def _stamp_decision(output, permission, permission_reason,
                        updated_input):
        """Record decision metadata on a hook output, not payloads.

        The updated input itself is not copied here (command hooks
        already record their stdout); its keys are enough to audit
        that a replacement happened and what shape it took.
        """
        if permission:
            output["permission_decision"] = permission
            if permission_reason:
                output["permission_decision_reason"] = \
                    permission_reason
        if updated_input is not None:
            output["input_updated"] = True
            output["updated_input_keys"] = sorted(
                str(key) for key in updated_input)

    def _run_callable(self, event, hook, payload):
        output = {"event": event, "matcher": hook["matcher"],
                  "kind": "callable"}
        try:
            value = hook["fn"](payload)
        except Exception as exc:  # a broken hook must not crash the run
            output["error"] = "callable hook raised: %s" % exc
            return "none", "", output, [], [], "", "", None
        decision, reason = "none", ""
        contexts, system_messages = [], []
        permission, permission_reason, updated_input = "", "", None
        if isinstance(value, bool):
            decision = "allow" if value else "deny"
            if not value:
                reason = "Denied by hook"
        elif isinstance(value, dict):
            (decision, reason, contexts, system_messages,
             permission, permission_reason,
             updated_input) = parse_hook_output(event, value, output)
        output["decision"] = decision
        if reason:
            output["reason"] = reason
        self._stamp_decision(output, permission, permission_reason,
                             updated_input)
        return (decision, reason, output, contexts, system_messages,
                permission, permission_reason, updated_input)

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
            return "none", "", output, [], [], "", "", None
        except OSError as exc:
            output["error"] = "hook failed to start: %s" % exc
            return "none", "", output, [], [], "", "", None
        output["exit_code"] = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        if stdout.strip():
            output["stdout"] = stdout.strip()
        if stderr.strip():
            output["stderr"] = stderr.strip()
        parsed = None
        text = stdout.strip()
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                parsed = None
        if proc.returncode == 2:
            # Exit 2 denies. A JSON body may still carry a reason
            # and additionalContext; the context is collected on the
            # result even though the runtime does not inject it for
            # a denied prompt/session event.
            contexts, system_messages = [], []
            json_reason = ""
            permission, permission_reason, updated_input = "", "", None
            if parsed is not None:
                (_decision, json_reason, contexts, system_messages,
                 permission, permission_reason,
                 updated_input) = parse_hook_output(
                     event, parsed, output)
            reason = (stderr.strip() or json_reason
                      or ("" if parsed is not None else text)
                      or "Denied by hook")
            output["decision"] = "deny"
            output["reason"] = reason
            self._stamp_decision(output, permission,
                                 permission_reason, updated_input)
            # Exit 2 wins: no grant or input replacement applies.
            return ("deny", reason, output, contexts, system_messages,
                    "", "", None)
        if proc.returncode == 0:
            decision, reason = "none", ""
            contexts, system_messages = [], []
            permission, permission_reason, updated_input = "", "", None
            if parsed is not None:
                (decision, reason, contexts, system_messages,
                 permission, permission_reason,
                 updated_input) = parse_hook_output(
                     event, parsed, output)
            output["decision"] = decision
            if reason:
                output["reason"] = reason
            self._stamp_decision(output, permission,
                                 permission_reason, updated_input)
            return (decision, reason, output, contexts,
                    system_messages, permission, permission_reason,
                    updated_input)
        output["error"] = "hook exited with code %d" % proc.returncode
        return "none", "", output, [], [], "", "", None
