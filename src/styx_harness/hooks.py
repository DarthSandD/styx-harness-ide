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
import os
import re
import signal
import subprocess
import threading
import uuid
from dataclasses import dataclass, field

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit",
          "SessionStart", "SessionEnd", "Stop",
          "PreCompact", "PostCompact",
          "SubagentStart", "SubagentStop")

# Async (wake) hooks: a command hook may set "async": true on a
# non-blocking event. It is started at the event and not awaited;
# when it exits 0 with a JSON "wake" text, the host wake callback
# starts a new turn in the (by then idle) session with that text,
# labelled as hook output. Blocking events never run async: a
# deny must not be silently lost. Wakes chain at most
# MAX_WAKE_DEPTH times from one user-initiated run, mirroring the
# SubagentStop continuation bound, so a hook that always wakes
# cannot spend unboundedly.
ASYNC_EVENTS = ("PostToolUse", "Stop", "SessionEnd",
                "SessionStart", "PostCompact", "SubagentStop")
MAX_WAKE_DEPTH = 2
MAX_ASYNC_HOOKS = 8
MAX_ASYNC_TIMEOUT_SECONDS = 86400.0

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
    # Async-hook wake request text ("" when none). Only an async
    # hook completion may act on it; a synchronous hook's wake is
    # ignored with a warning by HookRunner.run.
    wake_text: str = ""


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
    permission_decision, permission_reason, updated_input,
    wake_text). "wake" (top-level or hookSpecificOutput, the
    latter first) is the async-hook wake request text, sanitized
    and capped like additionalContext.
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
    wake_text = ""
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
                if "wake" in specific:
                    cleaned = _clean_hook_text(
                        specific.get("wake"), "wake", warnings)
                    if cleaned is not None:
                        wake_text = cleaned
    if permission_decision == "deny" and decision != "deny":
        decision = "deny"
        reason = permission_reason or reason
    if "additionalContext" in parsed:
        cleaned = _clean_hook_text(parsed.get("additionalContext"),
                                   "additionalContext", warnings)
        if cleaned is not None:
            contexts.append(cleaned)
    if not wake_text and "wake" in parsed:
        cleaned = _clean_hook_text(parsed.get("wake"), "wake",
                                   warnings)
        if cleaned is not None:
            wake_text = cleaned
    system_messages = []
    if "systemMessage" in parsed:
        cleaned = _clean_hook_text(parsed.get("systemMessage"),
                                   "systemMessage", warnings)
        if cleaned is not None:
            system_messages.append(cleaned)
    if not warnings:
        del output["warnings"]
    return (decision, reason, contexts, system_messages,
            permission_decision, permission_reason, updated_input,
            wake_text)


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
    def __init__(self, hooks=None, cwd=".", timeout_seconds=10.0,
                 wake_callback=None, wake_depth=0):
        self.cwd = cwd
        self.timeout_seconds = timeout_seconds
        # Host callback for async-hook wakes:
        # wake_callback(event, wake_text, contexts,
        # system_messages, wake_id). None (one-shot run, cron,
        # REPL) means async hooks run synchronously as before,
        # with a recorded warning: no orphaned watchers and no
        # silently dropped wakes.
        self.wake_callback = wake_callback
        self.wake_depth = max(0, int(wake_depth or 0))
        self._async_lock = threading.Lock()
        self._async_threads = []
        self._async_procs = []
        self._closed = False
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
        timeout = entry.get("timeout")
        try:
            timeout = float(timeout) if timeout is not None else None
        except (TypeError, ValueError):
            timeout = None
        if timeout is not None:
            timeout = min(max(timeout, 1.0),
                          MAX_ASYNC_TIMEOUT_SECONDS)
        return {"matcher": entry.get("matcher", "") or "",
                "command": command, "scope": scope, "fn": None,
                "async": entry.get("async") is True,
                "timeout": timeout}

    def add_callable(self, event, matcher, fn):
        self._hooks.setdefault(event, []).append(
            {"matcher": matcher or "", "command": None,
             "scope": None, "fn": fn, "async": False,
             "timeout": None})

    def has_hooks(self, event):
        return bool(self._hooks.get(event))

    def _async_fallback_reason(self, event):
        if event not in ASYNC_EVENTS:
            return ("async ignored: %s is a blocking event, hook "
                    "ran synchronously" % event)
        if self.wake_callback is None:
            return ("async ignored: this host cannot wake idle "
                    "sessions, hook ran synchronously")
        if self.wake_depth >= MAX_WAKE_DEPTH:
            return ("async wake refused: wake chain cap of %d "
                    "reached, hook ran synchronously"
                    % MAX_WAKE_DEPTH)
        return ("async hook not started: concurrency cap of %d "
                "reached, hook ran synchronously" % MAX_ASYNC_HOOKS)

    def _maybe_start_async(self, event, hook, payload):
        """Start an async hook; output record or None to fall back."""
        if event not in ASYNC_EVENTS or self.wake_callback is None \
                or self.wake_depth >= MAX_WAKE_DEPTH:
            return None
        with self._async_lock:
            if self._closed:
                return None
            alive = [t for t in self._async_threads if t.is_alive()]
            self._async_threads = alive
            if len(alive) >= MAX_ASYNC_HOOKS:
                return None
            wake_id = uuid.uuid4().hex[:16]
            thread = threading.Thread(
                target=self._async_main,
                args=(event, hook, dict(payload), wake_id),
                daemon=True, name="styx-async-hook")
            self._async_threads.append(thread)
        thread.start()
        return {"event": event, "matcher": hook["matcher"],
                "kind": "command", "command": hook["command"],
                "async": True, "status": "started",
                "wake_id": wake_id, "decision": "none"}

    def _async_main(self, event, hook, payload, wake_id):
        timeout = hook.get("timeout") or self.timeout_seconds
        try:
            proc = subprocess.Popen(
                ["sh", "-c", hook["command"]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, cwd=self.cwd,
                start_new_session=True)
        except OSError:
            return
        with self._async_lock:
            self._async_procs.append(proc)
        try:
            stdout, _stderr = proc.communicate(
                input=json.dumps(payload), timeout=timeout)
        except subprocess.TimeoutExpired:
            self._kill_group(proc)
            return
        except Exception:
            self._kill_group(proc)
            return
        finally:
            with self._async_lock:
                if proc in self._async_procs:
                    self._async_procs.remove(proc)
        if proc.returncode != 0:
            return  # exit 2 / failure never wakes
        text = (stdout or "").strip()[:262144]
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            return  # plain stdout never wakes; wake must be explicit
        output = {"event": event}
        (_decision, _reason, contexts, system_messages,
         _permission, _permission_reason, _updated,
         wake_text) = parse_hook_output(event, parsed, output)
        if not wake_text:
            return
        try:
            self.wake_callback(event, wake_text, contexts,
                               system_messages, wake_id)
        except Exception:
            pass  # a broken host callback must not crash the host

    @staticmethod
    def _kill_group(proc):
        # POSIX: kill the watcher's whole process group so
        # grandchildren of `sh -c` die with it. Windows has no
        # killpg; killing the shell is the available equivalent.
        if hasattr(os, "killpg"):
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                return
            except (OSError, ProcessLookupError):
                pass
        elif os.name == "nt":
            # Killing only the shell leaves its children holding
            # the stdout pipe, so communicate() would block until
            # they exit on their own. Kill the tree.
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, timeout=10)
                return
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            proc.kill()
        except OSError:
            pass

    def pending_async(self):
        with self._async_lock:
            return sum(1 for t in self._async_threads
                       if t.is_alive())

    def close(self):
        """Terminate outstanding async hooks (host shutdown)."""
        with self._async_lock:
            self._closed = True
            procs = list(self._async_procs)
            threads = list(self._async_threads)
        # A thread may not have registered its process yet when
        # close() runs; keep killing newly registered processes
        # until every thread has actually finished.
        for _ in range(50):
            with self._async_lock:
                procs = list(self._async_procs)
            for proc in procs:
                if proc.poll() is None:
                    self._kill_group(proc)
            alive = [t for t in threads if t.is_alive()]
            if not alive:
                break
            for thread in alive:
                thread.join(timeout=0.1)

    def run(self, event, payload):
        payload = dict(payload or {})
        payload.setdefault("event", event)
        # Matcher subject: tool name for tool events, trigger for
        # compaction, profile name for subagents. matcher_value is
        # an internal routing field, not part of the hook payload.
        tool_name = payload.pop("matcher_value", None) \
            or payload.get("tool_name")
        payload.setdefault("wake_depth", self.wake_depth)
        payload.setdefault("hook_wake_active", self.wake_depth > 0)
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
            if hook.get("async"):
                started = self._maybe_start_async(
                    event, hook, payload)
                if started is not None:
                    result.outputs.append(started)
                    continue
                # Not started (blocking event, no wake host, chain
                # cap, or concurrency cap): fall through and run
                # synchronously, with the reason recorded below.
            (decision, reason, output, contexts, system_messages,
             permission, permission_reason,
             updated_input, wake_text) = self._run_one(
                 event, hook, payload)
            if hook.get("async"):
                output.setdefault("warnings", []).append(
                    self._async_fallback_reason(event))
            if wake_text:
                output.setdefault("warnings", []).append(
                    "wake ignored: only an async hook completion "
                    "may wake a session")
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
            return "none", "", output, [], [], "", "", None, ""
        decision, reason = "none", ""
        contexts, system_messages = [], []
        permission, permission_reason, updated_input = "", "", None
        wake_text = ""
        if isinstance(value, bool):
            decision = "allow" if value else "deny"
            if not value:
                reason = "Denied by hook"
        elif isinstance(value, dict):
            (decision, reason, contexts, system_messages,
             permission, permission_reason, updated_input,
             wake_text) = parse_hook_output(event, value, output)
        output["decision"] = decision
        if reason:
            output["reason"] = reason
        self._stamp_decision(output, permission, permission_reason,
                             updated_input)
        return (decision, reason, output, contexts, system_messages,
                permission, permission_reason, updated_input,
                wake_text)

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
            return "none", "", output, [], [], "", "", None, ""
        except OSError as exc:
            output["error"] = "hook failed to start: %s" % exc
            return "none", "", output, [], [], "", "", None, ""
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
                 permission, permission_reason, updated_input,
                 _wake) = parse_hook_output(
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
                    "", "", None, "")
        if proc.returncode == 0:
            decision, reason = "none", ""
            contexts, system_messages = [], []
            permission, permission_reason, updated_input = "", "", None
            wake_text = ""
            if parsed is not None:
                (decision, reason, contexts, system_messages,
                 permission, permission_reason, updated_input,
                 wake_text) = parse_hook_output(
                     event, parsed, output)
            output["decision"] = decision
            if reason:
                output["reason"] = reason
            self._stamp_decision(output, permission,
                                 permission_reason, updated_input)
            return (decision, reason, output, contexts,
                    system_messages, permission, permission_reason,
                    updated_input, wake_text)
        output["error"] = "hook exited with code %d" % proc.returncode
        return "none", "", output, [], [], "", "", None, ""
