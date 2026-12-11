"""Policy tests: boundary, traversal, approval, invalidation, prohibition."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.policy.approvals import ApprovalManager, ApprovalRequired
from styx_harness.policy.classifier import classify
from styx_harness.policy.engine import PolicyEngine
from styx_harness.workspace.manager import WorkspaceManager, WorkspaceError


class TestPolicy(unittest.TestCase):
    def test_workspace_boundary_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = WorkspaceManager(os.path.join(tmp, "ws"))
            with self.assertRaises(WorkspaceError):
                ws.resolve("../outside.txt")
            with self.assertRaises(WorkspaceError):
                ws.resolve("../../etc/passwd")
            with self.assertRaises(WorkspaceError):
                ws.resolve("/etc/passwd")

    def test_low_classification(self):
        result = classify("ls -1", "/tmp/ws")
        self.assertEqual(result.risk_level, "low")

    def test_medium_classification_and_approval_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws_root = os.path.join(tmp, "ws")
            os.makedirs(ws_root, exist_ok=True)
            approvals = ApprovalManager(auto_approve_low=True, auto_approve_medium=False)
            engine = PolicyEngine(ws_root, approvals)
            decision = engine.evaluate("sed -i 's/a/b/' file.txt", ws_root)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.risk_level, "medium")
            # After explicit approval for this exact command, it passes.
            approvals.approve("sed -i 's/a/b/' file.txt", ws_root, "medium")
            decision2 = engine.evaluate("sed -i 's/a/b/' file.txt", ws_root)
            self.assertTrue(decision2.allowed)

    def test_high_rejection_and_explicit_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws_root = os.path.join(tmp, "ws")
            os.makedirs(ws_root, exist_ok=True)
            approvals = ApprovalManager(auto_approve_low=True, auto_approve_high=False)
            engine = PolicyEngine(ws_root, approvals)
            decision = engine.evaluate("rm temp.txt", ws_root)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.risk_level, "high")
            approvals.approve("rm temp.txt", ws_root, "high")
            decision2 = engine.evaluate("rm temp.txt", ws_root)
            self.assertTrue(decision2.allowed)

    def test_prohibited_always_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws_root = os.path.join(tmp, "ws")
            os.makedirs(ws_root, exist_ok=True)
            approvals = ApprovalManager()
            approvals.approve("rm -rf /", ws_root, "high")
            engine = PolicyEngine(ws_root, approvals)
            decision = engine.evaluate("rm -rf /", ws_root)
            self.assertFalse(decision.allowed)
            self.assertTrue(decision.prohibited)

    def test_approval_invalidation_on_change(self):
        approvals = ApprovalManager()
        approvals.approve("rm file-a.txt", "/tmp/ws", "high")
        self.assertTrue(approvals.is_approved("rm file-a.txt", "/tmp/ws", "high"))
        self.assertFalse(approvals.is_approved("rm file-b.txt", "/tmp/ws", "high"))
        with self.assertRaises(ApprovalRequired):
            approvals.require("rm file-b.txt", "/tmp/ws", "high", ["delete files"])

    def test_chain_inspection(self):
        result = classify("ls -1; rm -rf /tmp/x", "/tmp/ws")
        self.assertEqual(result.risk_level, "high")

    def test_outside_path_is_high(self):
        result = classify("cat /etc/passwd", "/tmp/ws")
        self.assertEqual(result.risk_level, "high")
        self.assertTrue(result.outside_workspace)


if __name__ == "__main__":
    unittest.main()
