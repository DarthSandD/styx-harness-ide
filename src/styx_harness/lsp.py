"""LSP client (Stage 18, ranked gap 8: code intelligence).

Clean-room stdlib JSON-RPC-over-stdio client for Language Server
Protocol servers the operator already has installed (pyright,
pylsp, typescript-language-server, gopls, rust-analyzer, clangd).
Styx ships no server and downloads nothing: discovery is PATH plus
explicit env overrides (STYX_LSP_PYTHON="pyright-langserver --stdio"
etc). Read-only operations only: diagnostics, document symbols,
definition, references, hover. No rename/formatting/code actions,
so the agent tool can stay in the read-only approval class.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse

# extension -> (languageId, env var, candidate commands in order)
SERVERS = {
    ".py": ("python", "STYX_LSP_PYTHON",
            [["pyright-langserver", "--stdio"], ["pylsp"],
             ["python", "-m", "pylsp"]]),
    ".ts": ("typescript", "STYX_LSP_TYPESCRIPT",
            [["typescript-language-server", "--stdio"]]),
    ".tsx": ("typescriptreact", "STYX_LSP_TYPESCRIPT",
             [["typescript-language-server", "--stdio"]]),
    ".js": ("javascript", "STYX_LSP_TYPESCRIPT",
            [["typescript-language-server", "--stdio"]]),
    ".jsx": ("javascriptreact", "STYX_LSP_TYPESCRIPT",
             [["typescript-language-server", "--stdio"]]),
    ".go": ("go", "STYX_LSP_GO", [["gopls"]]),
    ".rs": ("rust", "STYX_LSP_RUST", [["rust-analyzer"]]),
    ".c": ("c", "STYX_LSP_C", [["clangd"]]),
    ".cpp": ("cpp", "STYX_LSP_C", [["clangd"]]),
    ".h": ("c", "STYX_LSP_C", [["clangd"]]),
}


def discover(path: str):
    """Return (language_id, argv) or (language_id, None)."""
    ext = os.path.splitext(path)[1].lower()
    entry = SERVERS.get(ext)
    if entry is None:
        return None, None
    language_id, env_var, candidates = entry
    override = os.environ.get(env_var, "").strip()
    if override:
        parts = shlex.split(override, posix=(os.name != "nt"))
        return language_id, [p.strip('"') for p in parts]
    for argv in candidates:
        if shutil.which(argv[0]):
            return language_id, argv
    return language_id, None


def server_status() -> list[dict]:
    seen, out = set(), []
    for ext in sorted(SERVERS):
        language_id, argv = discover("x" + ext)
        if language_id in seen:
            continue
        seen.add(language_id)
        out.append({"language": language_id,
                    "server": " ".join(argv) if argv else None,
                    "available": bool(argv)})
    return out


def _uri(path: str) -> str:
    return "file://" + urllib.parse.quote(os.path.abspath(path))


def _path_from_uri(uri: str) -> str:
    if uri.startswith("file://"):
        return urllib.parse.unquote(urllib.parse.urlsplit(uri).path)
    return uri


class LspError(RuntimeError):
    pass


class LspClient:
    """One short-lived server process per query batch."""

    def __init__(self, argv, root, timeout=20.0):
        self.argv, self.root, self.timeout = argv, root, timeout
        self.proc = None
        self._id = 0
        self._pending = {}
        self._diagnostics = {}
        self._lock = threading.Lock()
        self._reader = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            self.argv, cwd=self.root, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self.request("initialize", {
            "processId": os.getpid(),
            "rootUri": _uri(self.root),
            "capabilities": {"textDocument": {
                "publishDiagnostics": {},
                "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                "definition": {}, "references": {}, "hover": {}}},
            "workspaceFolders": [{"uri": _uri(self.root), "name": "workspace"}],
        })
        self.notify("initialized", {})
        return self

    def __exit__(self, *exc):
        try:
            self.request("shutdown", None, timeout=3)
            self.notify("exit", None)
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                stream.close()
            except Exception:
                pass
        return False

    def _read_loop(self):
        stream = self.proc.stdout
        while True:
            headers = {}
            while True:
                line = stream.readline()
                if not line:
                    return
                line = line.strip()
                if not line:
                    break
                if b":" in line:
                    key, value = line.split(b":", 1)
                    headers[key.strip().lower()] = value.strip()
            length = int(headers.get(b"content-length", b"0"))
            if length <= 0:
                continue
            body = stream.read(length)
            try:
                message = json.loads(body)
            except ValueError:
                continue
            if "id" in message and ("result" in message or "error" in message):
                with self._lock:
                    slot = self._pending.pop(message["id"], None)
                if slot is not None:
                    slot.append(message)
            elif message.get("method") == "textDocument/publishDiagnostics":
                params = message.get("params") or {}
                self._diagnostics[params.get("uri", "")] = \
                    params.get("diagnostics") or []
            elif "id" in message and "method" in message:
                # Server-to-client request: answer null, never block it.
                self._send({"jsonrpc": "2.0", "id": message["id"],
                            "result": None})

    def _send(self, payload):
        body = json.dumps(payload).encode()
        self.proc.stdin.write(
            b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.proc.stdin.flush()

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params, timeout=None):
        with self._lock:
            self._id += 1
            request_id = self._id
            slot = []
            self._pending[request_id] = slot
        self._send({"jsonrpc": "2.0", "id": request_id,
                    "method": method, "params": params})
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            if slot:
                message = slot[0]
                if "error" in message:
                    raise LspError("%s: %s" % (
                        method, (message["error"] or {}).get("message")))
                return message.get("result")
            if self.proc.poll() is not None:
                raise LspError("language server exited during %s" % method)
            time.sleep(0.02)
        raise LspError("language server timed out on %s" % method)

    def open_document(self, path, language_id):
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        uri = _uri(path)
        self.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": language_id,
            "version": 1, "text": text}})
        return uri


def _loc(item, root):
    uri = item.get("uri") or item.get("targetUri") or ""
    rng = item.get("range") or item.get("targetSelectionRange") or {}
    start = rng.get("start") or {}
    path = _path_from_uri(uri)
    try:
        path = os.path.relpath(path, root)
    except ValueError:
        pass
    return {"path": path, "line": (start.get("line") or 0) + 1,
            "column": (start.get("character") or 0) + 1}


def query(root, path, operation, line=1, column=1, timeout=20.0):
    """Run one read-only LSP operation. Returns a plain dict."""
    language_id, argv = discover(path)
    if language_id is None:
        raise LspError("no language server mapping for %s" % path)
    if argv is None:
        raise LspError(
            "no %s language server installed; install one or set %s"
            % (language_id, SERVERS[os.path.splitext(path)[1].lower()][1]))
    position = {"line": max(0, line - 1), "character": max(0, column - 1)}
    with LspClient(argv, root, timeout=timeout) as client:
        uri = client.open_document(path, language_id)
        doc = {"textDocument": {"uri": uri}}
        if operation == "diagnostics":
            deadline = time.time() + min(timeout, 8.0)
            while uri not in client._diagnostics and time.time() < deadline:
                time.sleep(0.05)
            items = client._diagnostics.get(uri, [])
            return {"operation": operation, "server": " ".join(argv),
                    "diagnostics": [{
                        "line": ((d.get("range") or {}).get("start") or {}
                                 ).get("line", 0) + 1,
                        "column": ((d.get("range") or {}).get("start") or {}
                                   ).get("character", 0) + 1,
                        "severity": d.get("severity"),
                        "source": d.get("source"),
                        "message": d.get("message"),
                    } for d in items[:100]]}
        if operation == "symbols":
            result = client.request("textDocument/documentSymbol", doc) or []
            symbols = []

            def walk(items, prefix=""):
                for item in items:
                    name = prefix + str(item.get("name", ""))
                    rng = item.get("range") or \
                        (item.get("location") or {}).get("range") or {}
                    symbols.append({
                        "name": name, "kind": item.get("kind"),
                        "line": ((rng.get("start") or {}).get("line", 0)) + 1})
                    walk(item.get("children") or [], name + ".")
            walk(result)
            return {"operation": operation, "server": " ".join(argv),
                    "symbols": symbols[:200]}
        if operation in ("definition", "references", "hover"):
            method = {"definition": "textDocument/definition",
                      "references": "textDocument/references",
                      "hover": "textDocument/hover"}[operation]
            params = dict(doc, position=position)
            if operation == "references":
                params["context"] = {"includeDeclaration": True}
            result = client.request(method, params)
            if operation == "hover":
                contents = (result or {}).get("contents") or {}
                text = contents.get("value") if isinstance(contents, dict) \
                    else str(contents)
                return {"operation": operation, "server": " ".join(argv),
                        "hover": text or ""}
            items = result if isinstance(result, list) else \
                ([result] if result else [])
            return {"operation": operation, "server": " ".join(argv),
                    "locations": [_loc(i, root) for i in items[:100]]}
    raise LspError("unknown operation: %s" % operation)
