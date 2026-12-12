"""Terminal tool tests: success, failure, timeout, capture, truncation."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


def make_tool(tmpdir, **kwargs):
    ws = WorkspaceManager(os.path.join(tmpdir, "ws"))
    return TerminalTool(ws, **kwargs)


class TestTerminal(unittest.TestCase):
    def test_low_risk_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            result = tool.execute("echo hello-styx")
            self.assertEqual(result.exit_code, 0)
            self.assertIn("hello-styx", result.stdout)
            self.assertFalse(result.timed_out)

    def test_failed_command_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            result = tool.execute("exit 3")
            self.assertEqual(result.exit_code, 3)
            self.assertNotEqual(result.exit_code, 0)

    def test_stdout_and_stderr_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            result = tool.execute("echo out-line; echo err-line >&2")
            self.assertIn("out-line", result.stdout)
            self.assertIn("err-line", result.stderr)

    def test_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp, timeout_seconds=0.3)
            result = tool.execute("sleep 5")
            self.assertTrue(result.timed_out)
            self.assertEqual(result.exit_code, 124)

    def test_output_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp, max_output_chars=100)
            result = tool.execute("python3 -c \"print('x' * 5000)\"")
            self.assertTrue(result.truncated)
            self.assertLessEqual(len(result.stdout), 200)

    def test_cd_tracking_and_workspace_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            os.makedirs(os.path.join(tmp, "ws", "sub"), exist_ok=True)
            result = tool.execute("cd sub")
            self.assertEqual(result.exit_code, 0)
            self.assertTrue(tool.current_dir.endswith("sub"))
            result2 = tool.execute("cd ../..")
            self.assertNotEqual(result2.exit_code, 0)
            # cwd must not have escaped the workspace
            self.assertTrue(os.path.realpath(tool.current_dir).startswith(
                os.path.realpath(os.path.join(tmp, "ws"))))

    def test_result_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = make_tool(tmp)
            result = tool.execute("pwd")
            data = result.to_dict()
            for key in ("command", "working_directory", "stdout", "stderr", "exit_code",
                        "duration_ms", "timed_out", "approved", "risk_level"):
                self.assertIn(key, data)


if __name__ == "__main__":
    unittest.main()
