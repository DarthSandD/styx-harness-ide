"""Native Stage 0 tool tests plus the git push hard block."""
import hashlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.policy.classifier import classify
from styx_harness.tools.files import (
    EditTool,
    FileState,
    GlobTool,
    GrepTool,
    ReadTool,
    WriteTool,
)
from styx_harness.tools.registry import BashTool, build_native_registry
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


class TestNativeTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = WorkspaceManager(os.path.join(self.tmp.name, "ws"))
        self.state = FileState()
        self.read = ReadTool(self.ws, self.state)
        self.edit = EditTool(self.ws, self.state)
        self.write = WriteTool(self.ws, self.state)
        self.glob = GlobTool(self.ws, self.state)
        self.grep = GrepTool(self.ws, self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self, rel, content):
        full = os.path.join(self.ws.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        return full

    def test_definitions_and_schemas(self):
        for tool, tool_class, risk, parallel in (
            (self.read, "read", "low", True),
            (self.glob, "read", "low", True),
            (self.grep, "read", "low", True),
            (self.edit, "write", "medium", False),
            (self.write, "write", "medium", False),
        ):
            self.assertEqual(tool.definition.tool_class, tool_class)
            self.assertEqual(tool.definition.risk_level, risk)
            self.assertEqual(tool.definition.parallel_safe, parallel)
            schema = tool.schema()
            self.assertEqual(schema["type"], "function")
            self.assertEqual(schema["function"]["name"], tool.name)
            self.assertIn("properties", schema["function"]["parameters"])

    def test_read_slice_records_full_snapshot_and_redacts(self):
        secret = "sk-" + "b" * 20
        content = "one\nkey %s\nthree\nfour\n" % secret
        self._seed("a.txt", content)
        result = self.read.execute({"path": "a.txt", "offset": 2, "limit": 2})
        self.assertTrue(result.ok, result.error)
        self.assertIn("2:", result.data["content"])
        self.assertNotIn(secret, result.data["content"])
        self.assertEqual(result.data["start_line"], 2)
        self.assertEqual(result.data["end_line"], 3)
        self.assertEqual(result.data["total_lines"], 4)
        self.assertTrue(result.data["truncated"])
        self.assertEqual(
            result.data["sha256"],
            hashlib.sha256(content.encode("utf-8")).hexdigest(),
        )
        # The slice read still authorises an edit of the whole file.
        edited = self.edit.execute(
            {"path": "a.txt", "old_text": "four", "new_text": "4"})
        self.assertTrue(edited.ok, edited.error)

    def test_read_rejects_binary_and_outside(self):
        full = os.path.join(self.ws.root, "bin.dat")
        with open(full, "wb") as handle:
            handle.write(b"\x00\x01\x02")
        self.assertFalse(self.read.execute({"path": "bin.dat"}).ok)
        self.assertFalse(self.read.execute({"path": "../outside.txt"}).ok)

    def test_edit_requires_prior_read(self):
        self._seed("a.txt", "hello\n")
        result = self.edit.execute(
            {"path": "a.txt", "old_text": "hello", "new_text": "hi"})
        self.assertFalse(result.ok)
        self.assertIn("not been read", result.error)

    def test_edit_changed_on_disk(self):
        full = self._seed("a.txt", "hello\n")
        self.assertTrue(self.read.execute({"path": "a.txt"}).ok)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write("changed\n")
        result = self.edit.execute(
            {"path": "a.txt", "old_text": "changed", "new_text": "hi"})
        self.assertFalse(result.ok)
        self.assertIn("changed on disk", result.error)

    def test_edit_exact_unique_and_replace_all(self):
        self._seed("a.txt", "x x x\n")
        self.read.execute({"path": "a.txt"})
        ambiguous = self.edit.execute(
            {"path": "a.txt", "old_text": "x", "new_text": "y"})
        self.assertFalse(ambiguous.ok)
        self.assertIn("matches 3 times", ambiguous.error)
        missing = self.edit.execute(
            {"path": "a.txt", "old_text": "zzz", "new_text": "y"})
        self.assertFalse(missing.ok)
        done = self.edit.execute(
            {"path": "a.txt", "old_text": "x", "new_text": "y",
             "replace_all": True})
        self.assertTrue(done.ok, done.error)
        self.assertEqual(done.data["replacements"], 3)
        self.assertNotEqual(done.data["before_sha256"],
                            done.data["after_sha256"])
        self.assertIn("y y y", done.data["diff"])
        with open(os.path.join(self.ws.root, "a.txt")) as handle:
            self.assertEqual(handle.read(), "y y y\n")

    def test_edit_approval_key_binds_exact_texts(self):
        a = EditTool.approval_key("a.txt", "old", "new")
        b = EditTool.approval_key("a.txt", "old", "other")
        c = EditTool.approval_key("a.txt", "old", "new", replace_all=True)
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertIn(hashlib.sha256(b"old").hexdigest(), a)
        self.assertIn(hashlib.sha256(b"new").hexdigest(), a)

    def test_write_new_and_existing_requires_read(self):
        created = self.write.execute(
            {"path": "sub/new.txt", "content": "fresh\n"})
        self.assertTrue(created.ok, created.error)
        self.assertIsNone(created.data["before_sha256"])
        self.assertEqual(created.data["bytes"], 6)
        self._seed("old.txt", "old\n")
        blocked = self.write.execute({"path": "old.txt", "content": "new\n"})
        self.assertFalse(blocked.ok)
        self.assertIn("not been read", blocked.error)
        self.read.execute({"path": "old.txt"})
        allowed = self.write.execute({"path": "old.txt", "content": "new\n"})
        self.assertTrue(allowed.ok, allowed.error)
        self.assertEqual(
            allowed.data["before_sha256"],
            hashlib.sha256(b"old\n").hexdigest(),
        )
        self.assertTrue(
            WriteTool.approval_key("a.txt", "x").startswith(
                "write_file a.txt sha256:"))

    def test_glob_recursive_sorted_skips_and_caps(self):
        self._seed("a.py", "")
        self._seed("pkg/b.py", "")
        self._seed("pkg/deep/c.py", "")
        self._seed("pkg/readme.md", "")
        self._seed("node_modules/dep.py", "")
        self._seed(".git/hook.py", "")
        result = self.glob.execute({"pattern": "**/*.py"})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.data["paths"],
                         ["a.py", "pkg/b.py", "pkg/deep/c.py"])
        self.assertFalse(result.data["truncated"])
        top = self.glob.execute({"pattern": "*.py"})
        self.assertEqual(top.data["paths"], ["a.py"])
        capped = self.glob.execute({"pattern": "**/*.py", "limit": 2})
        self.assertEqual(len(capped.data["paths"]), 2)
        self.assertTrue(capped.data["truncated"])
        self.assertFalse(self.glob.execute({"pattern": "../*.py"}).ok)
        self.assertFalse(
            self.glob.execute({"pattern": "*.py", "path": "../"}).ok)

    def test_glob_and_grep_skip_symlink_escape(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("needle outside\n")
        self._seed("inside.txt", "needle inside\n")
        try:
            os.symlink(outside, os.path.join(self.ws.root, "escape.txt"))
        except OSError:
            self.skipTest("symlinks unavailable")
        globbed = self.glob.execute({"pattern": "**/*.txt"})
        self.assertEqual(globbed.data["paths"], ["inside.txt"])
        grepped = self.grep.execute({"pattern": "needle"})
        self.assertEqual([r["path"] for r in grepped.data["results"]],
                         ["inside.txt"])
        self.assertFalse(self.read.execute({"path": "escape.txt"}).ok)

    def test_grep_modes_case_glob_and_invalid_regex(self):
        self._seed("a.py", "Needle one\nplain\nneedle two\n")
        self._seed("b.md", "needle three\n")
        content = self.grep.execute({"pattern": "needle", "glob": "*.py"})
        self.assertTrue(content.ok, content.error)
        self.assertEqual(len(content.data["results"]), 2)
        self.assertEqual(content.data["results"][0]["line"], 1)
        sensitive = self.grep.execute(
            {"pattern": "needle", "glob": "*.py", "case_sensitive": True})
        self.assertEqual(len(sensitive.data["results"]), 1)
        files = self.grep.execute(
            {"pattern": "needle", "output_mode": "files"})
        self.assertEqual(files.data["results"], ["a.py", "b.md"])
        counts = self.grep.execute(
            {"pattern": "needle", "output_mode": "count"})
        self.assertEqual(counts.data["total_count"], 3)
        capped = self.grep.execute({"pattern": "needle", "limit": 1})
        self.assertEqual(len(capped.data["results"]), 1)
        self.assertTrue(capped.data["truncated"])
        invalid = self.grep.execute({"pattern": "([unclosed"})
        self.assertFalse(invalid.ok)
        self.assertEqual(invalid.data["error_type"], "invalid_regex")

    def test_registry_and_bash_definition(self):
        terminal = TerminalTool(self.ws)
        registry = build_native_registry(self.ws, terminal)
        self.assertEqual(registry.names(),
                         ["bash", "edit", "glob", "grep", "lsp", "process",
                          "read", "web_fetch", "web_search", "write"])
        self.assertIsNotNone(registry.file_state)
        self.assertIs(registry.get("read").state, registry.file_state)
        self.assertIs(registry.get("edit").state, registry.file_state)
        self.assertEqual(len(registry.definitions()), 10)
        schemas = registry.openai_schemas()
        self.assertEqual([s["function"]["name"] for s in schemas],
                         registry.names())
        bash = registry.get("bash")
        self.assertIsInstance(bash, BashTool)
        self.assertEqual(bash.definition.tool_class, "external")
        self.assertEqual(bash.definition.risk_level, "medium")
        self.assertFalse(bash.definition.parallel_safe)
        ran = bash.execute({"command": "printf hello"})
        self.assertTrue(ran.ok, ran.error)
        self.assertEqual(ran.data["stdout"], "hello")
        self.assertEqual(ran.data["exit_code"], 0)


class TestGitPushHardBlock(unittest.TestCase):
    def test_git_push_prohibited_in_all_forms(self):
        for command in (
            "git push",
            "git push origin main",
            "ls -1 && git push origin main",
            "git status; git push",
            "git -C /tmp/ws push origin main",
            "git --git-dir=/tmp/ws/.git push",
            "git --git-dir /tmp/ws/.git --work-tree /tmp/ws push",
            "FOO=1 git -c core.sshCommand=ssh push",
            "bash -c 'git push origin main'",
            "echo $(git push)",
        ):
            result = classify(command, "/tmp/ws")
            self.assertTrue(result.prohibited, command)
            self.assertEqual(result.risk_level, "high", command)

    def test_git_commit_is_medium_not_prohibited(self):
        for command in ("git commit -m fix", "git -C sub commit -m fix"):
            result = classify(command, "/tmp/ws")
            self.assertFalse(result.prohibited, command)
            self.assertEqual(result.risk_level, "medium", command)

    def test_git_push_mention_is_not_an_invocation(self):
        result = classify('echo "git push"', "/tmp/ws")
        self.assertFalse(result.prohibited)


if __name__ == "__main__":
    unittest.main()
