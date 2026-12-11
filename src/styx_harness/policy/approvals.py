"""Approval manager.

An approval is bound to one exact command, one working directory, and
one risk level, by a SHA-256 hash of those three values. Any change
to the command, including whitespace that changes the command string,
creates a different hash and needs a new approval. Approvals are
stored in memory for a session; the session manager persists the set
of approved hashes, not a blanket permission.

Interactive approval prints the risk reasons and a dry-run view of
the command before asking. Non-interactive callers must pre-approve
explicitly or use auto-approve flags, which the runtime records.
"""
from __future__ import annotations

import hashlib


class ApprovalRequired(Exception):
    pass


class ApprovalDenied(Exception):
    pass


def approval_key(command: str, working_directory: str, risk_level: str) -> str:
    raw = "%s\n%s\n%s" % (command, working_directory, risk_level)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ApprovalManager:
    def __init__(self, auto_approve_low: bool = True, auto_approve_medium: bool = False,
                 auto_approve_high: bool = False, interactive: bool = False):
        self.auto_approve = {"low": auto_approve_low, "medium": auto_approve_medium, "high": auto_approve_high}
        self.interactive = interactive
        self.approved: set[str] = set()
        self.request_count = 0

    def approve(self, command: str, working_directory: str, risk_level: str) -> str:
        key = approval_key(command, working_directory, risk_level)
        self.approved.add(key)
        return key

    def is_approved(self, command: str, working_directory: str, risk_level: str) -> bool:
        return approval_key(command, working_directory, risk_level) in self.approved

    def require(self, command: str, working_directory: str, risk_level: str, reasons: list[str]) -> bool:
        """Return True if execution may proceed, else raise."""
        if self.is_approved(command, working_directory, risk_level):
            return True
        if self.auto_approve.get(risk_level, False):
            self.approve(command, working_directory, risk_level)
            return True
        self.request_count += 1
        if self.interactive:
            print("\nApproval required (%s risk)." % risk_level)
            print("Command: %s" % command)
            print("Working directory: %s" % working_directory)
            if reasons:
                print("Why: %s" % "; ".join(reasons))
            print("This is a dry-run view. Type 'yes' to approve this exact command only.")
            answer = input("Approve? [yes/no]: ").strip().lower()
            if answer == "yes":
                self.approve(command, working_directory, risk_level)
                return True
            raise ApprovalDenied("user declined approval for: %s" % command)
        raise ApprovalRequired(
            "approval required for %s risk command: %s (reasons: %s)" % (risk_level, command, "; ".join(reasons))
        )
