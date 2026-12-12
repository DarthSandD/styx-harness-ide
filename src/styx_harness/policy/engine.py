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

    def evaluate(self, command: str, working_directory: str,
                 rule_decision: str | None = None) -> PolicyDecision:
        """Evaluate one bash command.

        rule_decision comes from permission rules (deny, ask, allow,
        or None). Rules never override the hard floor: prohibited
        commands (including git push) and outside-workspace paths
        are blocked even when a rule allows the command. An allow
        rule skips the approval prompt. An ask rule forces approval
        even when auto-approve would have passed it.
        """
        classification = classify(command, self.workspace_root, allow_network=self.allow_network)
        if classification.prohibited:
            return PolicyDecision(False, "high", classification.reasons, prohibited=True,
                                  error="prohibited command: %s" % "; ".join(classification.reasons))
        if classification.outside_workspace:
            return PolicyDecision(False, "high", classification.reasons,
                                  error="command references a path outside the workspace")
        if rule_decision == "deny":
            return PolicyDecision(False, classification.risk_level,
                                  classification.reasons + ["permission rule deny"],
                                  error="permission rule denied this command")
        if rule_decision == "allow":
            return PolicyDecision(True, classification.risk_level,
                                  classification.reasons + ["permission rule allow"])
        if rule_decision == "ask" and not self.approvals.is_approved(
                command, working_directory, classification.risk_level):
            self.approvals.request_count += 1
            return PolicyDecision(
                False, classification.risk_level,
                classification.reasons + ["permission rule ask"],
                error="approval required for %s risk command: %s "
                      "(permission rule ask)" % (classification.risk_level, command))
        try:
            self.approvals.require(command, working_directory, classification.risk_level, classification.reasons)
        except (ApprovalRequired, ApprovalDenied) as exc:
            return PolicyDecision(False, classification.risk_level, classification.reasons, error=str(exc))
        return PolicyDecision(True, classification.risk_level, classification.reasons)
