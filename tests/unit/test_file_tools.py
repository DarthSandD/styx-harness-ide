import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.tools.files import ListFilesTool, ReadFileTool, SearchFilesTool, WriteFileTool
from styx_harness.workspace.manager import WorkspaceManager


class TestFileTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = WorkspaceManager(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_read_list_search(self):
        w = WriteFileTool(self.ws)
        r = w.execute({"path": "a.txt", "content": "hello styx\n"})
        self.assertTrue(r.ok)
        self.assertEqual(r.data["path"], "a.txt")
        rd = ReadFileTool(self.ws).execute({"path": "a.txt"})
        self.assertTrue(rd.ok)
        self.assertIn("hello styx", rd.data["content"])
        lst = ListFilesTool(self.ws).execute({})
        self.assertIn("a.txt", lst.data["files"])
        srch = SearchFilesTool(self.ws).execute({"query": "styx"})
        self.assertTrue(any(x["path"] == "a.txt" for x in srch.data["results"]))

    def test_outside_workspace_blocked(self):
        r = ReadFileTool(self.ws).execute({"path": "../outside.txt"})
        self.assertFalse(r.ok)
        w = WriteFileTool(self.ws).execute({"path": "../outside.txt", "content": "x"})
        self.assertFalse(w.ok)

    def test_write_approval_key_changes_with_content(self):
        a = WriteFileTool.approval_key("a.txt", "one")
        b = WriteFileTool.approval_key("a.txt", "two")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("write_file a.txt sha256:"))


if __name__ == "__main__":
    unittest.main()
