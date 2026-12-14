"""Tool-RPC code execution (Hermes parity row).

The `code` tool runs one Python script in a subprocess. Inside the
script, a `tools` object calls a restricted set of harness tools
(read, grep, glob, edit, write, bash) over stdin/stdout JSON lines
to the harness-side server in this module. Every RPC call goes
through the runtime's normal permission, rule, hook, and exact
approval gates, exactly as if the model had called the tool
directly. Intermediate data stays in the script; only its printed
stdout and an optional JSON-serializable `result` variable enter
the model context.

Honest limits: the script itself is arbitrary Python running as
the user, like an approved bash command. That is why the code tool
needs exact approval bound to the script hash (unless a permission
rule allows it), is blocked in plan and observe modes, and runs
under the sandbox dial when one is configured. Direct file access
from the script bypasses tool gates when the sandbox is off; the
approval prompt is the control, same as bash.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

RPC_TOOLS = ("read", "grep", "glob", "edit", "write", "bash")
MAX_SCRIPT_CHARS = 50000
MAX_RPC_CALLS = 200

CODE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "code",
        "description": (
            "Run a Python script that can call harness tools via "
            "RPC: tools.read(path=...), tools.grep(pattern=...), "
            "tools.glob(pattern=...), tools.edit(...), "
            "tools.write(...), tools.bash(command=...). Each call "
            "passes the same permission and approval gates as a "
            "direct tool call and returns a dict with ok, data, "
            "error. Intermediate data stays out of context; only "
            "printed stdout and an optional JSON-serializable "
            "`result` variable return. Needs exact approval."),
        "parameters": {
            "type": "object",
            "properties": {
                "script": {"type": "string"},
                "timeout_seconds": {"type": "number"},
            },
            "required": ["script"],
            "additionalProperties": False,
        },
    },
}

# Bootstrap executed in the child. The real stdout fd is duplicated
# for RPC; script prints are captured and returned at the end, so
# they cannot corrupt the JSON-lines protocol. Script stdin is the
# RPC response channel and is not available to the script.
_BOOTSTRAP = r"""
import io, json, os, sys, traceback

_rpc_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
_rpc_in = sys.stdin
_captured = io.StringIO()
sys.stdout = _captured
_counter = [0]

class _Tools:
    def _call(self, name, kwargs):
        _counter[0] += 1
        request = {"type": "call", "id": _counter[0],
                   "tool": name, "args": kwargs}
        _rpc_out.write(json.dumps(request) + "\n")
        _rpc_out.flush()
        line = _rpc_in.readline()
        if not line:
            return {"ok": False, "data": {},
                    "error": "RPC channel closed by harness"}
        try:
            response = json.loads(line)
        except ValueError:
            return {"ok": False, "data": {},
                    "error": "invalid RPC response from harness"}
        return response.get("result") or {
            "ok": False, "data": {}, "error": "empty RPC result"}

    def read(self, **kwargs):
        return self._call("read", kwargs)

    def grep(self, **kwargs):
        return self._call("grep", kwargs)

    def glob(self, **kwargs):
        return self._call("glob", kwargs)

    def edit(self, **kwargs):
        return self._call("edit", kwargs)

    def write(self, **kwargs):
        return self._call("write", kwargs)

    def bash(self, **kwargs):
        return self._call("bash", kwargs)

_namespace = {"tools": _Tools(), "__name__": "__main__"}
_error = ""
try:
    exec(compile(os.environ.get("STYX_RPC_SCRIPT", ""),
                 "<styx-code>", "exec"), _namespace)
except BaseException:
    _error = traceback.format_exc(limit=8)
_result = _namespace.get("result")
try:
    json.dumps(_result)
except (TypeError, ValueError):
    _result = repr(_result)
_final = {"type": "final", "stdout": _captured.getvalue(),
          "result": _result, "error": _error,
          "rpc_calls": _counter[0]}
_rpc_out.write(json.dumps(_final) + "\n")
_rpc_out.flush()
"""


def run_code_script(script: str, execute_tool, cwd: str,
                    timeout_seconds: float = 30.0,
                    sandbox=None, max_output_chars: int = 20000) -> dict:
    """Run script; execute_tool(name, args) -> normalized result dict.

    Returns {ok, data: {stdout, result, rpc_calls}, error}.
    """
    if len(script) > MAX_SCRIPT_CHARS:
        return {"ok": False, "data": {},
                "error": "script exceeds %d chars" % MAX_SCRIPT_CHARS}
    argv = [sys.executable, "-c", _BOOTSTRAP]
    if sandbox is not None and getattr(sandbox, "mode", "off") != "off":
        import shlex

        try:
            argv = sandbox.wrap(shlex.join(argv), cwd=cwd)
        except Exception as exc:
            return {"ok": False, "data": {},
                    "error": "sandbox unavailable for code tool: %s" % exc}
    # Do not hand secrets to arbitrary script code: the same
    # scrubbed environment sandboxed bash gets, HOME included.
    # STYX_RPC_SCRIPT is added after scrubbing; it is the script
    # itself, not a credential.
    from styx_harness.sandbox import scrubbed_env

    env = scrubbed_env(home=os.environ.get("HOME", "/tmp"))
    env["STYX_RPC_SCRIPT"] = script
    try:
        process = subprocess.Popen(
            argv, cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        return {"ok": False, "data": {},
                "error": "code subprocess failed to start: %s" % exc}

    stderr_chunks: list = []

    def drain_stderr():
        try:
            for line in process.stderr:
                if sum(len(c) for c in stderr_chunks) < 20000:
                    stderr_chunks.append(line)
        except Exception:
            pass

    thread = threading.Thread(target=drain_stderr, daemon=True)
    thread.start()
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    rpc_calls = 0
    final = None
    timed_out = False
    try:
        while True:
            if time.monotonic() > deadline:
                timed_out = True
                process.kill()
                break
            line = process.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("type") == "final":
                final = message
                break
            if message.get("type") != "call":
                continue
            rpc_calls += 1
            tool_name = str(message.get("tool") or "")
            args = message.get("args") or {}
            if rpc_calls > MAX_RPC_CALLS:
                result = {"ok": False, "data": {},
                          "error": "RPC call cap exceeded (%d)"
                                   % MAX_RPC_CALLS}
            elif tool_name not in RPC_TOOLS:
                result = {"ok": False, "data": {},
                          "error": "tool %r is not available over RPC; "
                                   "allowed: %s"
                                   % (tool_name, ", ".join(RPC_TOOLS))}
            elif not isinstance(args, dict):
                result = {"ok": False, "data": {},
                          "error": "RPC args must be an object"}
            else:
                try:
                    result = execute_tool(tool_name, args)
                except Exception as exc:
                    result = {"ok": False, "data": {},
                              "error": "RPC tool failed: %s" % exc}
            try:
                process.stdin.write(json.dumps(
                    {"id": message.get("id"), "result": result}) + "\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                break
    finally:
        try:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdout, process.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except OSError:
                pass
    if timed_out:
        return {"ok": False, "data": {"rpc_calls": rpc_calls},
                "error": "code script timed out after %.1f seconds"
                         % timeout_seconds}
    if final is None:
        stderr_text = "".join(stderr_chunks).strip()
        return {"ok": False, "data": {"rpc_calls": rpc_calls},
                "error": "code script exited without a result%s"
                         % (": " + stderr_text[-2000:] if stderr_text
                            else "")}
    stdout = str(final.get("stdout") or "")
    if len(stdout) > max_output_chars:
        stdout = stdout[:max_output_chars] + "\n[stdout truncated]"
    error = str(final.get("error") or "")
    if error and len(error) > 4000:
        error = error[-4000:]
    return {
        "ok": not error,
        "data": {
            "stdout": stdout,
            "result": final.get("result"),
            "rpc_calls": int(final.get("rpc_calls") or rpc_calls),
        },
        "error": error,
    }
