"""Policy engine: classify, check workspace, then approval.

Order matters and is fixed:
  1. Prohibited commands are rejected, always.
  2. Commands outside the workspace are rejected, always.
  3. Low commands pass when auto-approve-low is on, otherwise need approval.
  4. Medium and high commands need an approval bound to the exact command.
No rephrasing, splitting, encoding, or wrapping bypasses this, because
the classifier inspects chains, pipes, subshells, and redirections in
the full command string, and the terminal tool receives the same string
that was classified.
"""
from __future__ import annotations

from dataclasses import dataclass

from styx_harness.policy.approvals import ApprovalDenied, ApprovalManager, ApprovalRequired
from styx_harness.policy.classifier import classify


@dataclass
class PolicyDecision:
    allowed: bool
    risk_level: str
    reasons: list[str]
    prohibited: bool = False
    error: str = ""


class PolicyEngine:
    def __init__(self, workspace_root: str, approvals: ApprovalManager, allow_network: bool = False):
        self.workspace_root = workspace_root
        self.approvals = approvals
        self.allow_network = allow_network

    def evaluate(self, command: str, working_directory: str) -> PolicyDecision:
        classification = classify(command, self.workspace_root, allow_network=self.allow_network)
        if classification.prohibited:
            return PolicyDecision(False, "high", classification.reasons, prohibited=True,
                                  error="prohibited command: %s" % "; ".join(classification.reasons))
        if classification.outside_workspace:
            return PolicyDecision(False, "high", classification.reasons,
                                  error="command references a path outside the workspace")
        try:
            self.approvals.require(command, working_directory, classification.risk_level, classification.reasons)
        except (ApprovalRequired, ApprovalDenied) as exc:
            return PolicyDecision(False, classification.risk_level, classification.reasons, error=str(exc))
        return PolicyDecision(True, classification.risk_level, classification.reasons)
