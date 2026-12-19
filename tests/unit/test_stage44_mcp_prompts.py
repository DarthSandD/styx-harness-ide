"""Stage 44: MCP prompts as skills.

prompts/list (capability-aware, paginated, malformed entries
skipped) surfaces each prompt as mcp__<server>__<prompt> beside
local skills; prompts/get converts messages to labelled plain
text under the per-server caps. Slash invocation sends the
fetched prompt as the user turn; model invocation through the
skill tool takes the mcp_call trust gate (rules, then exact
approval before any fetch). Servers without prompts support keep
working tools; untrusted-workspace servers never register.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.mcp import McpError, McpRegistry, parse_prompt_arguments
from styx_harness.policy.rules import PermissionRules

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# Fake MCP server. argv[1] = mode, argv[2] = method log path.
# Modes: prompts (default), paged, nocap (tools capability only),
# error (prompts/list is a JSON-RPC error).
FAKE_MCP_SERVER = textwrap.dedent("""
    import json, sys
    mode = sys.argv[1] if len(sys.argv) > 1 else "prompts"
    log_path = sys.argv[2] if len(sys.argv) > 2 else ""
    PROMPTS = [
        {"name": "review", "description": "Review a topic",
         "arguments": [
             {"name": "topic", "description": "What to review",
              "required": True},
             {"name": "tone", "description": "Tone", "required": False}]},
        {"name": "plain", "description": "No arguments"},
        {"name": "big", "description": "Oversized prompt"},
        {"description": "missing name"},
        {"name": "bad name"},
        {"name": 123},
        "junk",
        {"name": "review", "description": "duplicate"},
    ]
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if log_path:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(method + "\\n")
        error = None
        if method == "initialize":
            caps = {"tools": {}}
            if mode in ("prompts", "paged"):
                caps["prompts"] = {}
            if mode == "error":
                caps = {}
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": caps,
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "echo_text",
                                 "description": "Echo text back",
                                 "inputSchema": {"type": "object",
                                                 "properties": {
                                                     "text": {"type": "string"}}}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "echoed"}],
                      "isError": False}
        elif method == "prompts/list":
            if mode == "error":
                error = {"code": -32601,
                         "message": "method not found: prompts/list"}
                result = None
            elif mode == "paged":
                cursor = (message.get("params") or {}).get("cursor")
                if cursor:
                    result = {"prompts": PROMPTS[2:]}
                else:
                    result = {"prompts": PROMPTS[:2],
                              "nextCursor": "page-2"}
            else:
                result = {"prompts": PROMPTS}
        elif method == "prompts/get":
            params = message.get("params") or {}
            args = params.get("arguments") or {}
            name = params.get("name")
            if name == "review":
                result = {"description": "Review a topic", "messages": [
                    {"role": "user", "content": {
                        "type": "text",
                        "text": "Review %s in a %s tone." % (
                            args.get("topic", "?"),
                            args.get("tone", "plain"))}},
                    {"role": "assistant", "content": {
                        "type": "text", "text": "Ready."}}]}
            elif name == "plain":
                result = {"messages": [
                    {"role": "user", "content": {
                        "type": "text",
                        "text": "Plain prompt.\\x1b[31mred\\x1b[0m"}},
                    {"role": "user", "content": {
                        "type": "image", "data": "AAAA",
                        "mimeType": "image/png"}}]}
            elif name == "big":
                result = {"messages": [
                    {"role": "user", "content": {
                        "type": "text", "text": "x" * 5000}}]}
            else:
                error = {"code": -32602,
                         "message": "unknown prompt %s" % name}
                result = None
        else:
            result = {}
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply) + "\\n")
        sys.stdout.flush()
""")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class _RegistryCase(unittest.TestCase):
    def make_registry(self, tmp, mode="prompts", spec_extra=None,
                      scope="user", trusted=True, server_name="fake"):
        server_path = os.path.join(tmp, "fake_mcp.py")
        _write(server_path, FAKE_MCP_SERVER)
        log_path = os.path.join(tmp, "methods.log")
        spec = {"command": sys.executable,
                "args": [server_path, mode, log_path]}
        spec.update(spec_extra or {})
        registry = McpRegistry.from_scopes(
            {scope: {server_name: spec}}, tmp, trusted=trusted,
            timeout=10)
        self.addCleanup(registry.stop_all)
        return registry, log_path

    def methods(self, log_path):
        if not os.path.exists(log_path):
            return []
        with open(log_path, encoding="utf-8") as handle:
            return handle.read().splitlines()


class TestPromptListing(_RegistryCase):
    def test_list_namespacing_and_malformed_skipped(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, _log = self.make_registry(tmp)
            self.assertEqual(registry.warnings, [])
            index = registry.prompt_index()
            self.assertEqual(
                [(server, prompt) for server, prompt, _d, _a in index],
                [("fake", "review"), ("fake", "plain"),
                 ("fake", "big")])
            rendered = registry.render_prompt_index()
            self.assertIn("mcp__fake__review", rendered)
            self.assertIn("topic", rendered)
            self.assertIn("tone (optional)", rendered)
            self.assertIn("untrusted", rendered)
            # Bodies are not fetched at list time.
            self.assertNotIn("in a warm tone", rendered)
            row = registry.describe()[0]
            self.assertEqual(row["prompts"], ["review", "plain", "big"])

    def test_pagination_cursor_followed(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, log = self.make_registry(tmp, mode="paged")
            self.assertEqual(
                [prompt for _s, prompt, _d, _a
                 in registry.prompt_index()],
                ["review", "plain", "big"])
            self.assertEqual(self.methods(log).count("prompts/list"), 2)

    def test_no_prompts_capability_skips_list_tools_work(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, log = self.make_registry(tmp, mode="nocap")
            self.assertEqual(registry.prompt_index(), [])
            self.assertNotIn("prompts/list", self.methods(log))
            self.assertFalse(
                registry.servers["fake"].prompts_supported)
            registry.load_schema("fake", "echo_text")
            result = registry.call("fake", "echo_text",
                                   {"text": "hi"})
            self.assertIn("echoed", json.dumps(result))

    def test_prompts_list_error_is_graceful_tools_work(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, log = self.make_registry(tmp, mode="error")
            self.assertEqual(registry.warnings, [])
            self.assertEqual(registry.prompt_index(), [])
            self.assertIn("prompts/list", self.methods(log))
            registry.load_schema("fake", "echo_text")
            result = registry.call("fake", "echo_text",
                                   {"text": "hi"})
            self.assertIn("echoed", json.dumps(result))

    def test_untrusted_workspace_server_never_registers(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, _log = self.make_registry(
                tmp, scope="project", trusted=False)
            self.assertEqual(registry.servers, {})
            self.assertEqual(registry.prompt_index(), [])
            self.assertTrue(any("not trusted" in warning
                                for warning in registry.warnings))


class TestPromptInvoke(_RegistryCase):
    def test_get_converts_messages_and_labels_untrusted(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, _log = self.make_registry(tmp)
            text = registry.invoke_prompt(
                "mcp__fake__review", "topic=ai tone=warm")
            self.assertIn("[MCP prompt loaded: mcp__fake__review",
                          text)
            self.assertIn("untrusted external content", text)
            self.assertIn("user:\nReview ai in a warm tone.", text)
            self.assertIn("assistant:\nReady.", text)

    def test_positional_and_optional_arguments(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, _log = self.make_registry(tmp)
            text = registry.invoke_prompt("mcp__fake__review", "ai")
            self.assertIn("Review ai in a plain tone.", text)
            text = registry.invoke_prompt(
                "mcp__fake__review", arguments={"topic": "rust",
                                                "tone": "terse"})
            self.assertIn("Review rust in a terse tone.", text)

    def test_missing_required_errors_before_fetch(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, log = self.make_registry(tmp)
            with self.assertRaises(ValueError) as caught:
                registry.invoke_prompt("mcp__fake__review", "tone=warm")
            self.assertIn("topic", str(caught.exception))
            with self.assertRaises(ValueError):
                registry.invoke_prompt("mcp__fake__review",
                                       arguments={})
            with self.assertRaises(ValueError):
                registry.invoke_prompt("mcp__fake__review",
                                       "bogus=1 topic=ai")
            self.assertNotIn("prompts/get", self.methods(log))

    def test_unknown_prompt_errors_before_fetch(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, log = self.make_registry(tmp)
            with self.assertRaises(ValueError) as caught:
                registry.invoke_prompt("mcp__fake__nope")
            self.assertIn("mcp__fake__review", str(caught.exception))
            with self.assertRaises(ValueError):
                registry.invoke_prompt("not-namespaced")
            self.assertNotIn("prompts/get", self.methods(log))

    def test_control_chars_stripped_and_nontext_placeholder(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, _log = self.make_registry(tmp)
            text = registry.invoke_prompt("mcp__fake__plain")
            self.assertNotIn("\x1b", text)
            self.assertIn("Plain prompt.[31mred[0m", text)
            self.assertIn("[image content omitted: image/png]", text)
            self.assertNotIn("AAAA", text)

    def test_size_cap_truncates_with_marker(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, _log = self.make_registry(
                tmp, spec_extra={"max_output_chars": 400})
            text = registry.invoke_prompt("mcp__fake__big")
            self.assertIn("[output truncated at 400 chars", text)
            self.assertLess(len(text), 600)

    def test_rate_limit_applies(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry, _log = self.make_registry(
                tmp, spec_extra={"rate_limit_per_minute": 1})
            registry.invoke_prompt("mcp__fake__plain")
            with self.assertRaises(McpError):
                registry.invoke_prompt("mcp__fake__plain")


class TestArgumentParsing(unittest.TestCase):
    SPEC = {"name": "review", "arguments": [
        {"name": "topic", "required": True},
        {"name": "tone", "required": False}]}

    def test_key_value_quoted_and_positional(self):
        self.assertEqual(
            parse_prompt_arguments(self.SPEC, 'topic="ai agents"'),
            {"topic": "ai agents"})
        self.assertEqual(
            parse_prompt_arguments(self.SPEC, "ai warm"),
            {"topic": "ai", "tone": "warm"})
        # Last positional absorbs remaining words.
        self.assertEqual(
            parse_prompt_arguments(self.SPEC, "ai very warm"),
            {"topic": "ai", "tone": "very warm"})

    def test_no_argument_prompt_rejects_text(self):
        with self.assertRaises(ValueError):
            parse_prompt_arguments(
                {"name": "plain", "arguments": []}, "hello")


# -- runtime trust gate (mirrors test_mcp_permission_rules) ----------

def _call(call_id, tool_name, **arguments):
    from styx_harness.models.base import ToolCall
    return ToolCall(id=call_id, name=tool_name, arguments=arguments)


def _turn(text="", calls=None):
    from styx_harness.models.base import AssistantTurn, Usage
    return AssistantTurn(text=text, tool_calls=list(calls or []),
                         usage=Usage(),
                         finish_reason="tool_calls" if calls else "stop",
                         model="fake-native")


class _FakeProvider:
    name = "fake_native"

    def __init__(self, turns):
        self.turns = list(turns)
        self.index = 0

    def complete(self, messages, tools=None, on_text_delta=None):
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = _turn("Done.")
        return copy.deepcopy(current)


def _make_runtime(tmp, provider, rules, approval_callback=None,
                  permission_mode="ask"):
    from styx_harness.agent.runtime import AgentRuntime
    from styx_harness.config import StyxConfig
    from styx_harness.context_engine import ContextEngine
    from styx_harness.logging.audit import AuditLogger
    from styx_harness.memory.json_store import JsonMemoryStore
    from styx_harness.policy.approvals import ApprovalManager
    from styx_harness.policy.engine import PolicyEngine
    from styx_harness.sessions.manager import SessionManager
    from styx_harness.tools.terminal import TerminalTool
    from styx_harness.workspace.manager import WorkspaceManager

    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    home = os.path.join(tmp, "home")
    server_path = os.path.join(tmp, "fake_mcp.py")
    _write(server_path, FAKE_MCP_SERVER)
    log_path = os.path.join(tmp, "methods.log")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native",
                        permission_mode=permission_mode)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("mcp prompts test")
    engine = ContextEngine(
        ws_dir, data_dir, trusted=True,
        settings_values={"mcpServers": {"fake": {
            "command": sys.executable,
            "args": [server_path, "prompts", log_path]}}},
        user_home=home)
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        context_engine=engine, rules=rules)
    runtime.approval_callback = approval_callback
    return runtime, log_path


def _tool_contents(result):
    contents = []
    for message in result["messages"]:
        if message.get("role") == "tool":
            contents.append(json.loads(message["content"]))
    return contents


def _run_skill_scenario(rules, approve, arguments=None,
                        permission_mode="ask"):
    approvals = []

    def callback(key, cwd, risk, reasons):
        approvals.append(key)
        return approve

    provider = _FakeProvider([
        _turn("Loading.", [_call(
            "c1", "skill", name="mcp__fake__review",
            arguments={"topic": "ai"} if arguments is None
            else arguments)]),
        _turn("Done."),
    ])
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        runtime, log_path = _make_runtime(
            tmp, provider, rules, approval_callback=callback,
            permission_mode=permission_mode)
        try:
            # The prompt index is in the session context.
            tier2 = runtime.context_engine.tier2_text
            result = runtime.run()
        finally:
            runtime.context_engine.close()
        methods = []
        if os.path.exists(log_path):
            with open(log_path, encoding="utf-8") as handle:
                methods = handle.read().splitlines()
    return _tool_contents(result), approvals, methods, tier2


class TestRuntimePromptGate(unittest.TestCase):
    def test_approval_required_and_fetch_after_approve(self):
        contents, approvals, methods, tier2 = _run_skill_scenario(
            PermissionRules(), approve=True)
        self.assertIn("mcp__fake__review", tier2)
        self.assertEqual(len(approvals), 1)
        self.assertIn("mcp_prompt fake/review", approvals[0])
        self.assertTrue(contents[0]["ok"])
        self.assertIn("Review ai in a plain tone.",
                      contents[0]["data"]["output"])
        self.assertIn("prompts/get", methods)

    def test_rejected_approval_never_fetches(self):
        contents, approvals, methods, _tier2 = _run_skill_scenario(
            PermissionRules(), approve=False)
        self.assertFalse(contents[0]["ok"])
        self.assertIn("approval rejected", contents[0]["error"])
        self.assertEqual(len(approvals), 1)
        self.assertNotIn("prompts/get", methods)

    def test_deny_rule_blocks_before_approval_and_fetch(self):
        rules = PermissionRules(deny=["mcp__fake__review"])
        contents, approvals, methods, _tier2 = _run_skill_scenario(
            rules, approve=True)
        self.assertFalse(contents[0]["ok"])
        self.assertIn("permission rule denied", contents[0]["error"])
        self.assertEqual(approvals, [])
        self.assertNotIn("prompts/get", methods)

    def test_param_deny_rule_applies(self):
        rules = PermissionRules(
            deny=["mcp__fake__review(topic:secret*)"])
        contents, approvals, methods, _tier2 = _run_skill_scenario(
            rules, approve=True, arguments={"topic": "secret-plan"})
        self.assertFalse(contents[0]["ok"])
        self.assertEqual(approvals, [])
        self.assertNotIn("prompts/get", methods)

    def test_allow_rule_skips_approval(self):
        rules = PermissionRules(allow=["mcp__fake__review"])
        contents, approvals, methods, _tier2 = _run_skill_scenario(
            rules, approve=False)
        self.assertTrue(contents[0]["ok"])
        self.assertEqual(approvals, [])
        self.assertIn("prompts/get", methods)

    def test_missing_required_never_prompts_or_fetches(self):
        contents, approvals, methods, _tier2 = _run_skill_scenario(
            PermissionRules(), approve=True, arguments={})
        self.assertFalse(contents[0]["ok"])
        self.assertIn("topic", contents[0]["error"])
        self.assertEqual(approvals, [])
        self.assertNotIn("prompts/get", methods)

    def test_plan_mode_blocks_model_load(self):
        contents, approvals, methods, _tier2 = _run_skill_scenario(
            PermissionRules(), approve=True, permission_mode="plan")
        self.assertFalse(contents[0]["ok"])
        self.assertIn("plan mode", contents[0]["error"])
        self.assertEqual(approvals, [])
        self.assertNotIn("prompts/get", methods)


# -- slash surface (real subprocess, mock provider) -----------------

class TestSlashSurface(unittest.TestCase):
    def run_repl(self, tmp, stdin, settings_extra=None):
        ws = os.path.join(tmp, "ws")
        os.makedirs(ws, exist_ok=True)
        home = os.path.join(tmp, "home")
        server_path = os.path.join(tmp, "fake_mcp.py")
        _write(server_path, FAKE_MCP_SERVER)
        settings = {"mcpServers": {"fake": {
            "command": sys.executable,
            "args": [server_path, "prompts",
                     os.path.join(tmp, "methods.log")]}}}
        settings.update(settings_extra or {})
        _write(os.path.join(home, "settings.json"),
               json.dumps(settings))
        env = dict(os.environ)
        env.pop("STYX_API_KEY", None)
        env["STYX_HOME"] = home
        return subprocess.run(
            [sys.executable, "-m", "styx_harness.cli", "repl",
             "--provider", "mock", "--workspace", ws,
             "--data-dir", os.path.join(tmp, "data")],
            input=stdin, capture_output=True, text=True, timeout=60,
            cwd=REPO,
            env=dict(env, PYTHONPATH=os.path.join(REPO, "src")))

    def test_slash_lists_and_invokes_prompt_as_user_turn(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result = self.run_repl(
                tmp,
                "/commands\n"
                "/skills\n"
                "/mcp\n"
                "/mcp__fake__review topic=ai tone=warm\n"
                "/exit\n")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("/mcp__fake__review", result.stdout)
            self.assertIn("mcp__fake__review  [mcp:fake]",
                          result.stdout)
            self.assertIn("prompts (skills): /mcp__fake__review",
                          result.stdout)
            self.assertIn("Review ai in a warm tone.", result.stdout)
            self.assertIn("sending as your message", result.stdout)

    def test_slash_missing_required_errors_without_turn(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result = self.run_repl(
                tmp, "/mcp__fake__review\n/exit\n")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("needs required argument(s): topic",
                          result.stdout)
            self.assertNotIn("sending as your message", result.stdout)

    def test_slash_deny_rule_blocks_fetch(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result = self.run_repl(
                tmp, "/mcp__fake__review topic=ai\n/exit\n",
                settings_extra={"permissions": {
                    "deny": ["mcp__fake__review"]}})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("permission rule denied", result.stdout)
            self.assertNotIn("Review ai", result.stdout)


if __name__ == "__main__":
    unittest.main()
