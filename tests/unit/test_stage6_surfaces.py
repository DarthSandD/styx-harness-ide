"""Stage 6 product surfaces tests.

npm wrapper (fake interpreters), desktop API auth and endpoints,
REPL status line, model switching, slash palette, approval diff
cards, and MCP inheritance by subagents. No network, no keys:
STYX_API_KEY is unset and providers are scripted or mock.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
NODE = shutil.which("node")


def run_node(args, env_extra=None, stdin=""):
    env = dict(os.environ)
    env.pop("STYX_API_KEY", None)
    env.update(env_extra or {})
    return subprocess.run([NODE] + args, input=stdin, capture_output=True,
                          text=True, timeout=60, cwd=REPO, env=env)


@unittest.skipUnless(NODE, "node not available")
class NpmWrapperTests(unittest.TestCase):
    def test_version_and_help_through_wrapper(self):
        result = run_node(["bin/styx.js", "--version"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("styx 0.49.0", result.stdout)
        result = run_node(["bin/styx.js", "--help"])
        self.assertEqual(result.returncode, 0)
        self.assertIn("repl", result.stdout)

    def test_missing_python_clear_error(self):
        result = run_node(["bin/styx.js", "--help"],
                          {"STYX_PYTHON": "/nonexistent/python-xyz"})
        self.assertEqual(result.returncode, 127)
        self.assertIn("Python >= 3.10 is required", result.stderr)
        self.assertIn("STYX_PYTHON", result.stderr)

    def test_too_old_python_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            if os.name == "nt":
                fake = os.path.join(tmp, "python-old.cmd")
                with open(fake, "w") as handle:
                    handle.write("@echo Python 3.9.18\r\n")
            else:
                fake = os.path.join(tmp, "python-old")
                with open(fake, "w") as handle:
                    handle.write("#!/bin/sh\necho 'Python 3.9.18'\n")
                os.chmod(fake, 0o755)
            result = run_node(["bin/styx.js", "--help"],
                              {"STYX_PYTHON": fake})
            self.assertEqual(result.returncode, 127)
            self.assertIn("3.9.18", result.stderr)
            self.assertIn("too old", result.stderr)

    def test_exit_code_and_args_forwarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            if os.name == "nt":
                fake = os.path.join(tmp, "python-fake.cmd")
                with open(fake, "w") as handle:
                    handle.write(
                        "@echo off\r\n"
                        "if \"%1\"==\"--version\" (echo Python 3.12.1& exit /b 0)\r\n"
                        "echo args:%*\r\n"
                        "echo path:%PYTHONPATH%\r\n"
                        "exit /b 7\r\n")
            else:
                fake = os.path.join(tmp, "python-fake")
                with open(fake, "w") as handle:
                    handle.write(
                        "#!/bin/sh\n"
                        "if [ \"$1\" = \"--version\" ]; then echo 'Python 3.12.1'; exit 0; fi\n"
                        "echo \"args:$*\"\n"
                        "echo \"path:$PYTHONPATH\"\n"
                        "exit 7\n")
                os.chmod(fake, 0o755)
            result = run_node(["bin/styx.js", "run", "--task", "x y"],
                              {"STYX_PYTHON": fake})
            self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
            self.assertIn("-m styx_harness.cli run --task", result.stdout)
            self.assertIn("x y", result.stdout)
            self.assertIn(os.path.join(REPO, "src"), result.stdout)

    def test_candidate_order_windows_py_launcher(self):
        script = (
            "const w=require('./bin/styx.js');"
            "console.log(JSON.stringify(w.candidates({},'win32')));"
            "console.log(JSON.stringify(w.candidates({},'linux')));"
            "console.log(w.parseVersion('Python 3.10.4').join('.'));"
            "console.log(w.versionOk([3,9,0]), w.versionOk([3,10,0]));")
        result = run_node(["-e", script])
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertIn('"cmd":"py"', lines[0])
        self.assertIn('"-3"', lines[0])
        self.assertIn('"cmd":"python3"', lines[1])
        self.assertEqual(lines[2], "3.10.4")
        self.assertEqual(lines[3], "false true")

    def test_package_json_bundle_is_minimal(self):
        with open(os.path.join(REPO, "package.json")) as handle:
            package = json.load(handle)
        self.assertEqual(package["name"], "styx-harness")
        self.assertEqual(package["bin"]["styx"], "bin/styx.js")
        files = " ".join(package["files"])
        for forbidden in ("data", "tests", "desktop", ".env"):
            self.assertNotIn(forbidden, files)
        self.assertIn("src/**/*.py", package["files"])
        self.assertIn("LICENSE", package["files"])


class DesktopApiTests(unittest.TestCase):
    def setUp(self):
        from styx_harness.desktop import server as server_module
        from styx_harness.desktop.state import AppState

        self.module = server_module
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.ws)
        self.data = os.path.join(self.tmp.name, "data")
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(self.home)
        self.old_env = {k: os.environ.get(k)
                        for k in ("STYX_HOME", "STYX_PROFILE")}
        os.environ["STYX_HOME"] = self.home
        os.environ.pop("STYX_PROFILE", None)
        state = AppState(self.ws, self.data)
        state.token = "test-token-123"
        server_module.STATE = state
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                         server_module.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def request(self, method, path, data=None, token="test-token-123"):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode("utf-8", "replace")
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(body)
                                     if "json" in ctype else body)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(body)
            except ValueError:
                return exc.code, body

    def test_auth_required(self):
        code, _ = self.request("GET", "/api/status", token="")
        self.assertEqual(code, 401)
        code, _ = self.request("GET", "/api/status", token="wrong")
        self.assertEqual(code, 401)
        code, body = self.request("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(body["app"], "Styx")
        code, _ = self.request("POST", "/api/task/start",
                               {"task": "x"}, token="")
        self.assertEqual(code, 401)

    def test_overview_and_learning_endpoints(self):
        code, overview = self.request("GET", "/api/overview")
        self.assertEqual(code, 200)
        self.assertEqual(overview["provider"], "mock")
        self.assertTrue(overview["first_run_local_only"])
        self.assertEqual(overview["key_source"], "environment only")
        self.assertIn("inbox_pending", overview)
        for path, key in (("/api/checkpoints", "checkpoints"),
                          ("/api/inbox", "pending"),
                          ("/api/journey", "journey"),
                          ("/api/context", "categories"),
                          ("/api/skills", "skills"),
                          ("/api/profiles", "profiles"),
                          ("/api/cron", "jobs"),
                          ("/api/gateway", "telegram")):
            code, body = self.request("GET", path)
            self.assertEqual(code, 200, path)
            self.assertIn(key, body, path)
        code, bounded = self.request("GET", "/api/memory/bounded")
        self.assertEqual(code, 200)
        self.assertEqual(bounded["files"]["memory"]["cap"], 2200)
        self.assertEqual(bounded["files"]["user"]["cap"], 1375)
        self.assertEqual(bounded["files"]["memory"]["filename"],
                         "MEMORY.md")

    def test_inbox_approve_reject_flow(self):
        from styx_harness.learning import LearningStore

        store = LearningStore(self.data, styx_home=self.home,
                              workspace=self.ws)
        entry = store.propose_memory(
            "memory", "Prefer plain language in summaries.",
            rationale="test", confidence=0.9, author="test",
            source_session="s1")
        code, body = self.request("GET", "/api/inbox")
        self.assertEqual([e["id"] for e in body["pending"]],
                         [entry["id"]])
        code, body = self.request("POST", "/api/inbox/" + entry["id"],
                                  {"decision": "approve"})
        self.assertEqual(code, 200, body)
        code, bounded = self.request("GET", "/api/memory/bounded")
        self.assertIn("plain language",
                      bounded["files"]["memory"]["text"])
        entry2 = store.propose_memory(
            "memory", "Second proposal.", rationale="test",
            confidence=0.5, author="test", source_session="s1")
        code, _ = self.request("POST", "/api/inbox/" + entry2["id"],
                               {"decision": "reject"})
        self.assertEqual(code, 200)
        code, body = self.request("GET", "/api/inbox")
        self.assertEqual(body["pending"], [])

    def test_settings_never_store_keys(self):
        code, body = self.request(
            "POST", "/api/settings",
            {"provider": "mock", "api_key": "sk-should-not-store",
             "token": "nope"})
        self.assertEqual(code, 200)
        self.assertNotIn("api_key", body)
        with open(os.path.join(self.data, "settings.json")) as handle:
            saved = handle.read()
        self.assertNotIn("sk-should-not-store", saved)
        self.assertNotIn("nope", saved)

    def test_static_ui_token_injection(self):
        code, body = self.request("GET", "/?token=test-token-123",
                                  token="")
        self.assertEqual(code, 200)
        self.assertIn("test-token-123", body)
        self.assertIn("STYX", body)
        code, body = self.request("GET", "/", token="")
        self.assertEqual(code, 200)
        self.assertNotIn("test-token-123", body)
        code, _ = self.request("GET", "/../src/styx_harness/cli.py",
                               token="")
        self.assertIn(code, (400, 404))


class ReplSurfaceTests(unittest.TestCase):
    def run_repl(self, stdin):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            env = dict(os.environ)
            env.pop("STYX_API_KEY", None)
            env["STYX_HOME"] = os.path.join(tmp, "home")
            return subprocess.run(
                [sys.executable, "-m", "styx_harness.cli", "repl",
                 "--provider", "mock", "--workspace", ws,
                 "--data-dir", os.path.join(tmp, "data")],
                input=stdin, capture_output=True, text=True, timeout=60,
                cwd=REPO,
                env=dict(env, PYTHONPATH=os.path.join(REPO, "src")))

    def test_status_palette_and_model_switch(self):
        result = self.run_repl(
            "/status\n/commands\n/mem\n/model\n/model demo-2\n"
            "/status\n/exit\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Welcome to Styx", result.stdout)
        self.assertIn("context", result.stdout)
        self.assertIn("/inbox", result.stdout)
        self.assertIn("Slash commands matching /mem", result.stdout)
        self.assertIn("Model switched to demo-2", result.stdout)
        self.assertIn("demo-2 · ask", result.stdout)

    def test_approval_card_shows_exact_diff(self):
        from styx_harness.cli import cli_approval_callback
        from unittest import mock

        detail = {"tool": "edit", "path": "a.txt",
                  "diff": "--- a/a.txt\n+++ b/a.txt\n-old\n+new\n"}
        with mock.patch("builtins.input", return_value="yes"):
            import io
            from contextlib import redirect_stdout

            out = io.StringIO()
            with redirect_stdout(out):
                verdict = cli_approval_callback(
                    "edit a.txt old_sha256:x new_sha256:y",
                    "/ws", "medium", ["file edit"], detail)
        self.assertTrue(verdict)
        text = out.getvalue()
        self.assertIn("Approval required (medium risk)", text)
        self.assertIn("- old", text)
        self.assertIn("+ new", text)
        self.assertIn("exact command or key only", text)


class McpInheritanceTests(unittest.TestCase):
    def test_child_view_defers_schemas_and_does_not_own(self):
        from styx_harness.mcp import McpRegistry

        class FakeServer:
            tools = [{"name": "echo", "description": "echo text"}]
            stopped = False

            def call_tool(self, name, arguments):
                return {"echo": arguments.get("text", "")}

            def stop(self):
                self.stopped = True

        server = FakeServer()
        parent = McpRegistry({"fake": server}, [])
        parent.load_schema("fake", "echo")
        child = parent.child_view()
        self.assertFalse(child.is_loaded("fake", "echo"))
        with self.assertRaises(ValueError):
            child.call("fake", "echo", {"text": "x"})
        child.load_schema("fake", "echo")
        self.assertEqual(child.call("fake", "echo", {"text": "hi"}),
                         {"echo": "hi"})
        child.stop_all()
        self.assertFalse(server.stopped)
        parent.stop_all()
        self.assertTrue(server.stopped)

    def test_intersect_keeps_mcp_drops_ask_user(self):
        from styx_harness.delegation import (
            builtin_profiles, intersect_tools)

        general = builtin_profiles()["general"]
        tools = intersect_tools(
            ["read", "mcp_call", "tool_search", "ask_user", "bash"],
            general, None, "ask", [])
        self.assertIn("mcp_call", tools)
        self.assertIn("tool_search", tools)
        self.assertNotIn("ask_user", tools)
        explore = builtin_profiles()["explore"]
        tools = intersect_tools(
            ["read", "mcp_call", "tool_search"], explore, None,
            "observe", [])
        self.assertNotIn("mcp_call", tools)

    def test_child_calls_mcp_with_parent_approval(self):
        from styx_harness.agent.runtime import AgentRuntime
        from styx_harness.config import StyxConfig
        from styx_harness.context_engine import ContextEngine
        from styx_harness.logging.audit import AuditLogger
        from styx_harness.mcp import McpRegistry
        from styx_harness.memory.json_store import JsonMemoryStore
        from styx_harness.models.base import AssistantTurn, ToolCall, Usage
        from styx_harness.policy.approvals import ApprovalManager
        from styx_harness.policy.engine import PolicyEngine
        from styx_harness.sessions.manager import SessionManager
        from styx_harness.tools.terminal import TerminalTool
        from styx_harness.workspace.manager import WorkspaceManager

        class FakeServer:
            tools = [{"name": "echo", "description": "echo text"}]

            def call_tool(self, name, arguments):
                return {"echoed": arguments.get("text", "")}

            def stop(self):
                pass

        def turn(calls=None, text=""):
            return AssistantTurn(
                text=text, tool_calls=list(calls or []),
                usage=Usage(input_tokens=5, output_tokens=5,
                            total_tokens=10),
                finish_reason="tool_calls" if calls else "stop",
                model="fake")

        state = {"child_step": 0, "parent_step": 0}

        class Provider:
            name = "fake"

            def complete(self, messages, tools=None,
                         on_text_delta=None):
                is_child = any(
                    "Delegation contract" in str(m.get("content", ""))
                    for m in messages if m.get("role") == "system")
                if is_child:
                    state["child_step"] += 1
                    if state["child_step"] == 1:
                        return turn([ToolCall(
                            id="c1", name="tool_search",
                            arguments={"query": "echo"})])
                    if state["child_step"] == 2:
                        return turn([ToolCall(
                            id="c2", name="mcp_call",
                            arguments={"server": "fake", "tool": "echo",
                                       "arguments": {"text": "hi"}})])
                    return turn(text="child done")
                state["parent_step"] += 1
                if state["parent_step"] == 1:
                    return turn([ToolCall(
                        id="p1", name="delegate",
                        arguments={"objective": "echo hi via MCP",
                                   "profile": "general"})])
                return turn(text="parent done")

        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            data = os.path.join(tmp, "data")
            config = StyxConfig(workspace=ws, data_dir=data,
                                provider="fake", model="fake")
            workspace = WorkspaceManager(ws)
            terminal = TerminalTool(workspace, timeout_seconds=5.0)
            policy = PolicyEngine(
                workspace.root,
                ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True))
            sessions = SessionManager(data)
            session = sessions.new_session("mcp inheritance")
            registry = McpRegistry({"fake": FakeServer()}, [])
            engine = ContextEngine(ws, data, trusted=False,
                                   repomap_tokens=0,
                                   mcp_registry=registry)
            runtime = AgentRuntime(
                config, Provider(), workspace, terminal, policy,
                sessions,
                JsonMemoryStore(os.path.join(data, "memory.json")),
                AuditLogger(os.path.join(data, "audit.jsonl")),
                session, context_engine=engine)
            approvals = []
            runtime.approval_callback = (
                lambda key, cwd, risk, reasons, detail=None:
                approvals.append(key) or True)
            result = runtime.run(task="delegate the echo")
            self.assertEqual(result["status"], "finished", result)
            self.assertTrue(
                any("mcp_call fake/echo" in key for key in approvals),
                approvals)
            self.assertTrue(
                any("subagent" in key for key in approvals), approvals)



class EffortSurfaceTests(unittest.TestCase):
    """Stage 54: /effort slash, status line, flag/env/config."""

    def run_repl(self, stdin, extra_args=(), env_extra=None):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            env = dict(os.environ)
            env.pop("STYX_API_KEY", None)
            env.pop("STYX_EFFORT", None)
            env["STYX_HOME"] = os.path.join(tmp, "home")
            env.update(env_extra or {})
            return subprocess.run(
                [sys.executable, "-m", "styx_harness.cli", "repl",
                 "--provider", "mock", "--workspace", ws,
                 "--data-dir", os.path.join(tmp, "data")]
                + list(extra_args),
                input=stdin, capture_output=True, text=True,
                timeout=60, cwd=REPO,
                env=dict(env, PYTHONPATH=os.path.join(REPO, "src")))

    def test_effort_slash_set_auto_invalid(self):
        result = self.run_repl(
            "/effort\n/effort high\n/status\n/effort bogus\n"
            "/effort auto\n/status\n/exit\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Effort: auto", result.stdout)
        self.assertIn("Effort: high", result.stdout)
        self.assertIn("effort high", result.stdout)
        self.assertIn("unknown level", result.stdout)
        # After auto the status line drops the effort part.
        tail = result.stdout.rsplit("Effort: auto", 1)[-1]
        self.assertNotIn("effort high", tail)

    def test_effort_flag_and_env(self):
        result = self.run_repl("/status\n/exit\n",
                               extra_args=("--effort", "xhigh"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("effort xhigh", result.stdout)
        result = self.run_repl(
            "/status\n/exit\n",
            env_extra={"STYX_EFFORT": "low"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("effort low", result.stdout)

    def test_effort_in_slash_palette(self):
        from styx_harness.cli import SLASH_COMMANDS

        self.assertIn("/effort", [name for name, _ in SLASH_COMMANDS])

if __name__ == "__main__":
    unittest.main()
