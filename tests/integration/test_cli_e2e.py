"""End-to-end CLI test: ./styx demo in a temporary workspace."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
CLI = [sys.executable, "-m", "styx_harness.cli"]
ENV = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"))


class TestCliE2E(unittest.TestCase):
    def test_demo_creates_file_and_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            data = os.path.join(tmp, "data")
            result = subprocess.run(
                CLI + ["demo", "--workspace", ws, "--data-dir", data],
                capture_output=True, text=True, timeout=60, cwd=ROOT, env=ENV,
            )
            self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
            self.assertTrue(os.path.exists(os.path.join(ws, "hello.txt")))
            with open(os.path.join(ws, "hello.txt"), "r", encoding="utf-8") as handle:
                self.assertIn("Hello from Styx", handle.read())
            self.assertIn("hello.txt", result.stdout)
            sessions_dir = os.path.join(data, "sessions")
            self.assertTrue(os.path.isdir(sessions_dir))
            files = [f for f in os.listdir(sessions_dir) if f.endswith(".json")]
            self.assertEqual(len(files), 1)
            with open(os.path.join(sessions_dir, files[0]), "r", encoding="utf-8") as handle:
                session = json.load(handle)
            self.assertEqual(session["status"], "finished")
            self.assertTrue(os.path.exists(os.path.join(data, "audit.jsonl")))

    def test_failed_run_exits_nonzero(self):
        # A stopped session (here: unreachable provider) must not exit 0,
        # or headless callers and CI cannot tell failure from success.
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                CLI + ["run",
                 "--workspace", os.path.join(tmp, "ws"),
                 "--data-dir", os.path.join(tmp, "data"),
                 "--provider", "openai_compatible",
                 "--base-url", "http://127.0.0.1:9/v1",
                 "--model", "unreachable",
                 "--task", "Say hello."],
                capture_output=True, text=True, timeout=120, cwd=ROOT, env=ENV,
            )
            self.assertNotEqual(result.returncode, 0,
                                msg=result.stdout + result.stderr)
            self.assertIn("stopped", result.stdout)

    def test_cli_version(self):
        result = subprocess.run(
            CLI + ["--version"],
            capture_output=True, text=True, timeout=30, cwd=ROOT, env=ENV,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("styx 0.45.0", result.stdout)


if __name__ == "__main__":
    unittest.main()
