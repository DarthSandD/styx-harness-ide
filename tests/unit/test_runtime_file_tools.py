import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.mock import MockProvider
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


class TestRuntimeFileTools(unittest.TestCase):
    def test_file_tool_loop_creates_and_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = os.path.join(tmp, "ws")
            os.makedirs(ws_dir)
            data = os.path.join(tmp, "data")
            config = StyxConfig(workspace=ws_dir, data_dir=data)
            workspace = WorkspaceManager(ws_dir)
            terminal = TerminalTool(workspace)
            approvals = ApprovalManager(auto_approve_low=True, auto_approve_medium=True, auto_approve_high=False, interactive=False)
            policy = PolicyEngine(workspace.root, approvals)
            sessions = SessionManager(data)
            session = sessions.new_session("Create hello.txt with file tools")
            memory = JsonMemoryStore(os.path.join(data, "memory.json"))
            audit = AuditLogger(os.path.join(data, "audit.jsonl"))
            provider = MockProvider([
                {"type": "list_files"},
                {"type": "write_file", "path": "hello.txt", "content": "Hello from Styx\n"},
                {"type": "read_file", "path": "hello.txt"},
                {"type": "finish", "summary": "Created and verified hello.txt with file tools."},
            ])
            runtime = AgentRuntime(config, provider, workspace, terminal, policy, sessions, memory, audit, session)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            with open(os.path.join(ws_dir, "hello.txt")) as handle:
                self.assertEqual(handle.read(), "Hello from Styx\n")
            types = [e.get("type") for e in session["history"]]
            self.assertIn("file_tool", types)

    def test_write_requires_new_approval_for_new_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws_dir = os.path.join(tmp, "ws")
            os.makedirs(ws_dir)
            data = os.path.join(tmp, "data")
            config = StyxConfig(workspace=ws_dir, data_dir=data)
            workspace = WorkspaceManager(ws_dir)
            terminal = TerminalTool(workspace)
            approvals = ApprovalManager(auto_approve_low=True, auto_approve_medium=False, auto_approve_high=False, interactive=False)
            policy = PolicyEngine(workspace.root, approvals)
            sessions = SessionManager(data)
            session = sessions.new_session("Write approval test")
            memory = JsonMemoryStore(os.path.join(data, "memory.json"))
            audit = AuditLogger(os.path.join(data, "audit.jsonl"))
            # No approval callback: write must be blocked, not executed.
            provider = MockProvider([
                {"type": "write_file", "path": "blocked.txt", "content": "no\n"},
                {"type": "finish", "summary": "done"},
            ])
            runtime = AgentRuntime(config, provider, workspace, terminal, policy, sessions, memory, audit, session)
            runtime.run()
            self.assertFalse(os.path.exists(os.path.join(ws_dir, "blocked.txt")))


if __name__ == "__main__":
    unittest.main()
