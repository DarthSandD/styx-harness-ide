import json
import os
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.lsp import LspError, discover, query, server_status
from styx_harness.tools.lsp_tool import LspTool
from styx_harness.workspace.manager import WorkspaceManager

FAKE_SERVER = textwrap.dedent("""
    import json, sys
    def send(obj):
        body = json.dumps(obj).encode()
        sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
        sys.stdout.buffer.flush()
    while True:
        headers = {}
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                raise SystemExit
            if line.strip() == b"":
                break
            k, v = line.split(b":", 1)
            headers[k.strip().lower()] = v.strip()
        msg = json.loads(sys.stdin.buffer.read(int(headers[b"content-length"])))
        method = msg.get("method")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": msg["id"],
                  "result": {"capabilities": {}}})
        elif method == "textDocument/didOpen":
            uri = msg["params"]["textDocument"]["uri"]
            send({"jsonrpc": "2.0",
                  "method": "textDocument/publishDiagnostics",
                  "params": {"uri": uri, "diagnostics": [{
                      "range": {"start": {"line": 0, "character": 4},
                                "end": {"line": 0, "character": 5}},
                      "severity": 1, "source": "fake",
                      "message": "undefined name x"}]}})
        elif method == "textDocument/documentSymbol":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": [{
                "name": "main", "kind": 12,
                "range": {"start": {"line": 2, "character": 0},
                          "end": {"line": 3, "character": 0}},
                "children": [{"name": "inner", "kind": 12,
                              "range": {"start": {"line": 3, "character": 4},
                                        "end": {"line": 3, "character": 9}}}]}]})
        elif method in ("textDocument/definition", "textDocument/references"):
            uri = msg["params"]["textDocument"]["uri"]
            send({"jsonrpc": "2.0", "id": msg["id"], "result": [{
                "uri": uri,
                "range": {"start": {"line": 2, "character": 4},
                          "end": {"line": 2, "character": 8}}}]})
        elif method == "textDocument/hover":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "contents": {"kind": "markdown", "value": "def main()"}}})
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
        elif method == "exit":
            raise SystemExit
""")


class LspTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.path = os.path.join(self.root, "app.py")
        with open(self.path, "w") as handle:
            handle.write("print(x)\n\ndef main():\n    pass\n")
        self.server = os.path.join(self.root, "fake_lsp.py")
        with open(self.server, "w") as handle:
            handle.write(FAKE_SERVER)
        self.old = os.environ.get("STYX_LSP_PYTHON")
        os.environ["STYX_LSP_PYTHON"] = "%s %s" % (sys.executable, self.server)

    def tearDown(self):
        if self.old is None:
            os.environ.pop("STYX_LSP_PYTHON", None)
        else:
            os.environ["STYX_LSP_PYTHON"] = self.old
        self.tmp.cleanup()

    def test_discover_override_and_status(self):
        language, argv = discover("app.py")
        self.assertEqual(language, "python")
        self.assertIn("fake_lsp.py", argv[-1])
        status = {s["language"]: s for s in server_status()}
        self.assertTrue(status["python"]["available"])

    def test_unknown_extension(self):
        self.assertEqual(discover("notes.txt"), (None, None))
        with self.assertRaises(LspError):
            query(self.root, os.path.join(self.root, "n.txt"), "symbols")

    def test_diagnostics_symbols_definition_hover(self):
        diag = query(self.root, self.path, "diagnostics")
        self.assertEqual(diag["diagnostics"][0]["message"],
                         "undefined name x")
        self.assertEqual(diag["diagnostics"][0]["line"], 1)
        symbols = query(self.root, self.path, "symbols")
        self.assertEqual([s["name"] for s in symbols["symbols"]],
                         ["main", "main.inner"])
        definition = query(self.root, self.path, "definition",
                           line=1, column=1)
        self.assertEqual(definition["locations"][0]["line"], 3)
        hover = query(self.root, self.path, "hover", line=3, column=5)
        self.assertEqual(hover["hover"], "def main()")

    def test_tool_status_and_query_and_validation(self):
        tool = LspTool(WorkspaceManager(self.root))
        self.assertTrue(tool.definition.plan_mode_safe)
        self.assertTrue(tool.execute({"operation": "status"}).ok)
        result = tool.execute({"operation": "symbols", "path": "app.py"})
        self.assertTrue(result.ok, result.error)
        self.assertFalse(tool.execute({"operation": "rename"}).ok)
        self.assertFalse(tool.execute({"operation": "symbols"}).ok)


if __name__ == "__main__":
    unittest.main()
