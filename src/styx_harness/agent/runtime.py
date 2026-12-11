"""Bounded agent runtime.

Loop, in order, every iteration:
  1. Check time, iteration, failure, and approval limits.
  2. Ask the provider for one structured action.
  3. Validate the action schema.
  4. For a terminal action, run the policy engine, then the terminal tool.
  5. Record the observation, redacted, in the session and audit log.
  6. Decide: finish, ask the user, remember, or continue.

The loop never runs forever: max_iterations, max_consecutive_failures,
max_session_seconds, and max_approvals are all enforced, and a
provider error counts as a failure. A command is never reported as
successful unless its exit code is 0 and it did not time out.
"""
from __future__ import annotations

import os
import time

from styx_harness.agent.prompts import FINISH_TEMPLATE
from styx_harness.agent.state import AgentState
from styx_harness.config import StyxConfig
from styx_harness.logging.audit import AuditLogger, redact_text
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.policy.approvals import ApprovalDenied, ApprovalRequired
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.files import ListFilesTool, ReadFileTool, SearchFilesTool, WriteFileTool
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager

VALID_ACTIONS = {
    "terminal": {"command"},
    "read_file": {"path"},
    "write_file": {"path"},
    "list_files": set(),
    "search_files": {"query"},
    "finish": {"summary"},
    "ask_user": {"question"},
    "remember": {"kind", "text"},
}


class AgentRuntime:
    def __init__(self, config: StyxConfig, provider, workspace: WorkspaceManager,
                 terminal: TerminalTool, policy: PolicyEngine, sessions: SessionManager,
                 memory: JsonMemoryStore | None, audit: AuditLogger, session: dict):
        self.config = config
        self.provider = provider
        self.workspace = workspace
        self.terminal = terminal
        self.policy = policy
        self.sessions = sessions
        self.memory = memory
        self.audit = audit
        self.session = session
        self.state = AgentState(task=session.get("task", ""))
        self.file_tools = {
            "read_file": ReadFileTool(workspace),
            "write_file": WriteFileTool(workspace),
            "list_files": ListFilesTool(workspace),
            "search_files": SearchFilesTool(workspace),
        }
        self.event_callback = None
        self.approval_callback = None
        self.cancelled = False

    def _record(self, entry: dict) -> None:
        self.session.setdefault("history", []).append(entry)
        self.sessions.save(self.session)
        self.audit.log(entry.get("type", "history"), session_id=self.session["id"], **entry)
        if self.event_callback is not None:
            try:
                self.event_callback(entry)
            except Exception:
                pass

    def _validate(self, action: dict) -> str:
        if not isinstance(action, dict):
            return "action must be an object"
        action_type = action.get("type")
        if action_type not in VALID_ACTIONS:
            return "unknown action type: %s" % action_type
        for field_name in VALID_ACTIONS[action_type]:
            if field_name not in action or not isinstance(action[field_name], str) or not action[field_name].strip():
                return "action %s needs a non-empty %s" % (action_type, field_name)
        if action_type == "write_file" and not isinstance(action.get("content"), str):
            return "action write_file needs a content string"
        return ""

    def _snapshot(self) -> dict:
        snap = {}
        for dirpath, _dirnames, filenames in os.walk(self.workspace.root):
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.workspace.root)
                try:
                    stat = os.stat(full)
                    snap[rel] = (stat.st_size, int(stat.st_mtime))
                except OSError:
                    pass
        return snap

    def run(self, ask_callback=None) -> dict:
        start = time.monotonic()
        self._initial_files = self._snapshot()
        while True:
            if self.cancelled:
                return self._finish("cancelled by user")
            if self.state.iterations >= self.config.max_iterations:
                return self._finish("stopped: max_iterations reached (%d)" % self.config.max_iterations)
            if self.state.consecutive_failures >= self.config.max_consecutive_failures:
                return self._finish("stopped: max_consecutive_failures reached (%d)" % self.config.max_consecutive_failures)
            if time.monotonic() - start > self.config.max_session_seconds:
                return self._finish("stopped: max_session_seconds reached")
            if self.policy.approvals.request_count > self.config.max_approvals:
                return self._finish("stopped: max_approvals reached (%d)" % self.config.max_approvals)
            self.state.iterations += 1
            try:
                action = self.provider.next_action({
                    "task": self.state.task,
                    "history": self.session.get("history", [])[-10:],
                    "working_directory": self.terminal.current_dir,
                })
            except Exception as exc:
                self.state.consecutive_failures += 1
                self.state.failures.append("provider error: %s" % redact_text(str(exc)))
                self._record({"type": "provider_error", "error": redact_text(str(exc))})
                continue
            error = self._validate(action)
            if error:
                self.state.consecutive_failures += 1
                self.state.failures.append(error)
                self._record({"type": "invalid_action", "action": action, "error": error})
                continue
            action_type = action["type"]
            if action_type == "finish":
                return self._finish(action["summary"])
            if action_type == "ask_user":
                if ask_callback is not None:
                    answer = ask_callback(action["question"])
                    self._record({"type": "ask_user", "question": action["question"], "answer": redact_text(str(answer))})
                    continue
                return self._finish("stopped: provider asked a question and no ask callback was given: %s" % action["question"])
            if action_type == "remember":
                if self.memory is not None:
                    try:
                        entry = self.memory.add(action["kind"], action["text"], source="session:%s" % self.session["id"])
                        self._record({"type": "remember", "entry_id": entry.id, "kind": entry.kind})
                    except ValueError as exc:
                        self._record({"type": "remember_rejected", "error": str(exc)})
                else:
                    self._record({"type": "remember_skipped", "reason": "memory disabled"})
                continue
            if action_type in self.file_tools:
                tool = self.file_tools[action_type]
                try:
                    tool.validate(action)
                except ValueError as exc:
                    self.state.consecutive_failures += 1
                    self._record({"type": "invalid_action", "action": action, "error": str(exc)})
                    continue
                if action_type == "write_file":
                    key = WriteFileTool.approval_key(action["path"], action["content"])
                    try:
                        self.policy.approvals.require(key, self.terminal.current_dir, "medium", ["file write"])
                        allowed_write = True
                    except Exception:
                        allowed_write = False
                    if not allowed_write and self.approval_callback is not None:
                        verdict = self.approval_callback(key, self.terminal.current_dir, "medium", ["file write"])
                        if verdict == "cancel":
                            return self._finish("cancelled by user")
                        if verdict is True:
                            self.policy.approvals.approve(key, self.terminal.current_dir, "medium")
                            allowed_write = True
                        else:
                            self.state.consecutive_failures += 1
                            self._record({"type": "approval_rejected", "command": key, "risk_level": "medium", "reasons": ["file write"]})
                            continue
                    if not allowed_write:
                        self.state.consecutive_failures += 1
                        self._record({"type": "policy_blocked", "command": key, "risk_level": "medium", "reasons": ["file write"], "error": "approval required for file write"})
                        continue
                result = tool.execute(action)
                if result.ok:
                    self.state.consecutive_failures = 0
                else:
                    self.state.consecutive_failures += 1
                    self.state.failures.append("file tool failed: %s" % result.error)
                self._record({"type": "file_tool", "tool": action_type, "args": {k: v for k, v in action.items() if k != "content"}, "result": result.to_dict()})
                continue
            # Terminal action.
            command = action["command"]
            decision = self.policy.evaluate(command, self.terminal.current_dir)
            if not decision.allowed:
                if (self.approval_callback is not None and isinstance(decision.error, str)
                        and "approval required" in decision.error):
                    self.state.approval_requests += 1
                    verdict = self.approval_callback(command, self.terminal.current_dir,
                                                     decision.risk_level, decision.reasons)
                    if verdict == "cancel":
                        return self._finish("cancelled by user")
                    if verdict is True:
                        self.policy.approvals.approve(command, self.terminal.current_dir, decision.risk_level)
                        decision = self.policy.evaluate(command, self.terminal.current_dir)
                    else:
                        self.state.consecutive_failures += 1
                        self.state.failures.append("approval rejected: %s" % command)
                        self._record({"type": "approval_rejected", "command": command,
                                      "risk_level": decision.risk_level, "reasons": decision.reasons})
                        continue
                if not decision.allowed:
                    self.state.consecutive_failures += 1
                    self.state.failures.append("policy blocked: %s" % decision.error)
                    self._record({"type": "policy_blocked", "command": command, "risk_level": decision.risk_level,
                                  "reasons": decision.reasons, "error": decision.error})
                    if isinstance(decision.error, str) and "approval required" in decision.error:
                        self.state.approval_requests += 1
                    continue
            result = self.terminal.execute(command, approved=True, risk_level=decision.risk_level)
            self.state.commands_run.append(command)
            self.session.setdefault("commands_run", []).append(command)
            success = result.exit_code == 0 and not result.timed_out
            if success:
                self.state.consecutive_failures = 0
            else:
                self.state.consecutive_failures += 1
                self.state.failures.append("command failed: %s (exit %s)" % (command, result.exit_code))
            self._record({"type": "terminal", "command": command, "risk_level": decision.risk_level,
                          "result": result.to_dict()})

    def _finish(self, summary: str) -> dict:
        self.state.status = "finished"
        self.state.summary = summary
        self.session["status"] = "finished"
        self.session["summary"] = summary
        self.session["approved_hashes"] = sorted(self.policy.approvals.approved)
        self.sessions.save(self.session)
        report = FINISH_TEMPLATE.format(
            completed=summary,
            files=self._files_changed(),
            commands=", ".join(self.state.commands_run) if self.state.commands_run else "none",
            tests="unit and integration tests are run separately, see README",
            failures="; ".join(self.state.failures) if self.state.failures else "none",
            unresolved="none" if not self.state.failures else "; ".join(self.state.failures),
        )
        self.audit.log("finish", session_id=self.session["id"], summary=summary,
                       iterations=self.state.iterations, commands_run=self.state.commands_run)
        return {
            "status": "finished",
            "summary": summary,
            "iterations": self.state.iterations,
            "commands_run": self.state.commands_run,
            "failures": self.state.failures,
            "report": report,
            "session_id": self.session["id"],
        }

    def _files_changed(self) -> str:
        # Actual filesystem diff between run start and finish, not a guess
        # from command text. Files outside the walk, or files created and
        # deleted inside one run, are not listed, which is a stated limit.
        before = getattr(self, "_initial_files", {})
        after = self._snapshot()
        changed = sorted(set(after) - set(before) | {k for k in after if k in before and after[k] != before[k]})
        deleted = sorted(set(before) - set(after))
        parts = []
        if changed:
            parts.append("changed or created: %s" % ", ".join(changed))
        if deleted:
            parts.append("deleted: %s" % ", ".join(deleted))
        if not parts:
            return "none detected by workspace diff"
        return "; ".join(parts)
