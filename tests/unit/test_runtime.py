"""Runtime, session, memory, and mock provider tests."""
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


def make_runtime(tmpdir, actions, **overrides):
    config = StyxConfig(
        workspace=os.path.join(tmpdir, "ws"),
        data_dir=os.path.join(tmpdir, "data"),
        max_iterations=overrides.get("max_iterations", 20),
        max_consecutive_failures=overrides.get("max_consecutive_failures", 3),
        max_session_seconds=overrides.get("max_session_seconds", 600.0),
        max_approvals=overrides.get("max_approvals", 10),
    )
    workspace = WorkspaceManager(config.workspace)
    terminal = TerminalTool(workspace, timeout_seconds=5.0, max_output_chars=20000)
    approvals = ApprovalManager(auto_approve_low=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(config.data_dir)
    session = sessions.new_session("test task")
    memory = JsonMemoryStore(os.path.join(config.data_dir, "memory.json"))
    audit = AuditLogger(os.path.join(config.data_dir, "audit.jsonl"))
    provider = MockProvider(actions)
    return AgentRuntime(config, provider, workspace, terminal, policy, sessions, memory, audit, session)


class TestRuntime(unittest.TestCase):
    def test_deterministic_mock_execution(self):
        script = [
            {"type": "terminal", "command": "printf 'hi\\n' > a.txt"},
            {"type": "terminal", "command": "ls -1"},
            {"type": "finish", "summary": "done"},
        ]
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            r1 = make_runtime(tmp1, script).run()
            r2 = make_runtime(tmp2, script).run()
            self.assertEqual(r1["commands_run"], r2["commands_run"])
            self.assertTrue(os.path.exists(os.path.join(tmp1, "ws", "a.txt")))
            self.assertTrue(os.path.exists(os.path.join(tmp2, "ws", "a.txt")))

    def test_max_iteration_enforcement(self):
        script = [{"type": "terminal", "command": "ls -1"}] * 10
        with tempfile.TemporaryDirectory() as tmp:
            result = make_runtime(tmp, script, max_iterations=3).run()
            self.assertEqual(result["iterations"], 3)
            self.assertIn("max_iterations", result["summary"])

    def test_max_failure_enforcement(self):
        script = [{"type": "terminal", "command": "exit 3"}] * 10
        with tempfile.TemporaryDirectory() as tmp:
            result = make_runtime(tmp, script, max_consecutive_failures=2).run()
            self.assertEqual(result["iterations"], 2)
            self.assertIn("max_consecutive_failures", result["summary"])

    def test_session_save_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = SessionManager(os.path.join(tmp, "data"))
            session = sessions.new_session("hello task", session_id="test123")
            session["history"].append({"type": "terminal", "command": "ls"})
            sessions.save(session)
            loaded = sessions.load("test123")
            self.assertEqual(loaded["task"], "hello task")
            self.assertEqual(len(loaded["history"]), 1)
            self.assertEqual(len(sessions.list_sessions()), 1)

    def test_memory_create_inspect_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonMemoryStore(os.path.join(tmp, "memory.json"))
            entry = store.add("preference", "Use plain language", source="test")
            entries = store.list_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].text, "Use plain language")
            self.assertTrue(store.delete(entry.id))
            self.assertEqual(store.list_entries(), [])
            self.assertFalse(store.delete(entry.id))

    def test_memory_refuses_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = JsonMemoryStore(os.path.join(tmp, "memory.json"))
            with self.assertRaises(ValueError):
                store.add("note", "key sk-abcdefgh12345678", source="test")

    def test_invalid_action_counts_as_failure_not_crash(self):
        script = [
            {"type": "unknown_thing", "command": "ls"},
            {"type": "finish", "summary": "recovered"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            result = make_runtime(tmp, script).run()
            self.assertEqual(result["summary"], "recovered")


if __name__ == "__main__":
    unittest.main()
