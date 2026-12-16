"""Stage 21 surface parity tests."""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.sessions.manager import SessionManager
from styx_harness.surface import (
    McpServer, check_update, list_output_styles,
    normalize_permission_mode, render_notebook,
    resolve_output_style, setup_report)
from styx_harness.tools.files import ReadTool
from styx_harness.workspace.manager import WorkspaceManager


class ModesTest(unittest.TestCase):
    def test_aliases(self):
        self.assertEqual(normalize_permission_mode("acceptEdits"),
                         "accept-edits")
        self.assertEqual(normalize_permission_mode("dontAsk"),
                         "dont-ask")
        self.assertEqual(normalize_permission_mode("bogus"), "ask")
        self.assertEqual(normalize_permission_mode("plan"), "plan")


class StyleTest(unittest.TestCase):
    def test_builtin_and_unknown(self):
        self.assertIn("concise", resolve_output_style("concise"))
        self.assertEqual(resolve_output_style("default"), "")
        with self.assertRaises(ValueError):
            resolve_output_style("nope")

    def test_custom_style_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, ".styx", "output-styles")
            os.makedirs(folder)
            with open(os.path.join(folder, "pirate.md"), "w") as fh:
                fh.write("---\nname: pirate\n---\nSpeak like a pirate.")
            self.assertIn("pirate", list_output_styles(tmp))
            text = resolve_output_style("pirate", workspace=tmp)
            self.assertIn("Speak like a pirate", text)
            self.assertNotIn("name: pirate", text)


NOTEBOOK = json.dumps({
    "metadata": {"kernelspec": {"name": "python3"}},
    "cells": [
        {"cell_type": "markdown", "source": ["# Title\n"]},
        {"cell_type": "code", "source": "print(1)",
         "outputs": [
             {"output_type": "stream", "name": "stdout",
              "text": "1\n"},
             {"output_type": "display_data",
              "data": {"image/png": "aGVsbG8="}},
             {"output_type": "error", "ename": "ValueError",
              "evalue": "bad"}]},
    ]})


class NotebookTest(unittest.TestCase):
    def test_render(self):
        text = render_notebook(NOTEBOOK)
        self.assertIn("# Title", text)
        self.assertIn("print(1)", text)
        self.assertIn("[output:stdout]", text)
        self.assertIn("image/png omitted", text)
        self.assertNotIn("aGVsbG8=", text)
        self.assertIn("ValueError: bad", text)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            render_notebook("not json")
        with self.assertRaises(ValueError):
            render_notebook("{}")

    def test_read_tool_renders_notebook(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "nb.ipynb"), "w") as fh:
                fh.write(NOTEBOOK)
            tool = ReadTool(WorkspaceManager(tmp))
            result = tool.execute({"path": "nb.ipynb"})
            self.assertTrue(result.ok)
            self.assertIn("Cell 2 [code]", result.data["content"])


class UpdateSetupTest(unittest.TestCase):
    def test_update_available(self):
        result = check_update(
            "0.15.1", fetcher=lambda url: '{"version": "0.16.0"}')
        self.assertTrue(result["update_available"])
        self.assertIn("styx-harness@0.16.0", result["command"])

    def test_update_current_and_failure(self):
        result = check_update(
            "0.16.0", fetcher=lambda url: '{"version": "0.16.0"}')
        self.assertFalse(result["update_available"])
        result = check_update(
            "0.16.0", fetcher=lambda url: (_ for _ in ()).throw(
                OSError("down")))
        self.assertFalse(result["ok"])

    def test_setup_report_no_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = setup_report(
                tmp, environ={"ANTHROPIC_API_KEY": "secret-value"})
            self.assertEqual(report["suggested"]["provider"],
                             "anthropic")
            self.assertNotIn("secret-value", json.dumps(report))


class ForkTest(unittest.TestCase):
    def test_fork_copies_without_approvals(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(tmp)
            session = manager.new_session("task")
            session["approved_hashes"] = ["abc"]
            session["messages"] = [{"role": "user", "content": "hi"}]
            manager.save(session)
            forked = manager.fork(session["id"])
            self.assertNotEqual(forked["id"], session["id"])
            self.assertEqual(forked["forked_from"], session["id"])
            self.assertEqual(forked["approved_hashes"], [])
            self.assertEqual(forked["messages"][0]["content"], "hi")
            loaded = manager.load(forked["id"])
            self.assertEqual(loaded["status"], "forked")


class McpServerTest(unittest.TestCase):
    def test_protocol_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w") as fh:
                fh.write("hello styx")
            server = McpServer(tmp, version="0.16.0")
            init = server.handle({"jsonrpc": "2.0", "id": 1,
                                  "method": "initialize"})
            self.assertEqual(
                init["result"]["serverInfo"]["name"], "styx-harness")
            tools = server.handle({"id": 2, "method": "tools/list"})
            names = [t["name"] for t in tools["result"]["tools"]]
            self.assertEqual(names, ["styx_read", "styx_glob",
                                     "styx_grep"])
            call = server.handle({
                "id": 3, "method": "tools/call",
                "params": {"name": "styx_read",
                           "arguments": {"path": "a.txt"}}})
            self.assertFalse(call["result"]["isError"])
            self.assertIn("hello styx",
                          call["result"]["content"][0]["text"])
            denied = server.handle({
                "id": 4, "method": "tools/call",
                "params": {"name": "bash",
                           "arguments": {"command": "rm -rf /"}}})
            self.assertTrue(denied["result"]["isError"])
            out = io.StringIO()
            server.serve(stdin=io.StringIO(
                '{"id":1,"method":"ping"}\n'), stdout=out)
            self.assertIn('"result": {}', out.getvalue())


class CliSurfaceTest(unittest.TestCase):
    def test_cli_commands(self):
        from styx_harness.cli import main
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(main(
                ["setup", "--workspace", tmp, "--json"]), 0)
            self.assertEqual(main(
                ["style", "list", "--workspace", tmp]), 0)
            self.assertEqual(main(
                ["style", "show", "concise", "--workspace", tmp]), 0)
            self.assertEqual(main(
                ["style", "show", "nope", "--workspace", tmp]), 2)


if __name__ == "__main__":
    unittest.main()


class RuntimeModesTest(unittest.TestCase):
    def _runtime(self, tmp, mode):
        sys.path.insert(0, os.path.dirname(__file__))
        from test_auto_mode import FakeProvider, make_runtime
        runtime, ws = make_runtime(
            tmp, FakeProvider([]),
            config_overrides={"permission_mode": mode},
            approval_callback=lambda *a, **k: False)
        return runtime, ws

    def test_accept_edits_approves_write_not_bash(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ws = self._runtime(tmp, "accept-edits")
            allowed, outcome = runtime._approve_exact(
                {"id": "1", "name": "write", "arguments": {}}, "write a.txt",
                "medium", ["file write"])
            self.assertTrue(allowed)
            allowed, outcome = runtime._approve_exact(
                {"id": "2", "name": "bash", "arguments": {}}, "rm a.txt",
                "medium", ["bash"])
            self.assertFalse(allowed)

    def test_dont_ask_denies_without_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ws = self._runtime(tmp, "dont-ask")
            allowed, outcome = runtime._approve_exact(
                {"id": "1", "name": "write", "arguments": {}}, "write a.txt",
                "medium", ["file write"])
            self.assertFalse(allowed)
            self.assertEqual(outcome, "blocked")
