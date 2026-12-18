"""Stage 41: granular MCP permission rules.

mcp__server__tool(param:glob) deny/ask rules, whole-tool and
server-wide rules, merged precedence with legacy mcp_call(tool)
rules, and the runtime gate: parameter deny blocks before approval,
parameter ask forces exact approval over a legacy allow, exact
whole-tool allow skips approval but never plan/schema checks.
"""
import copy
import json
import os
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.policy.rules import PermissionRules, parse_rule


class TestParseMcpRule(unittest.TestCase):
    def test_param_rule_fields(self):
        rule = parse_rule(
            "mcp__github__create_pull_request(repo:acme*)", "deny")
        self.assertEqual(rule.mcp_server, "github")
        self.assertEqual(rule.mcp_tool, "create_pull_request")
        self.assertEqual(rule.specifier, "repo:acme*")

    def test_server_wide_and_whole_tool(self):
        self.assertIsNone(parse_rule("mcp__github", "deny").mcp_tool)
        rule = parse_rule("mcp__github__create_pull_request", "allow")
        self.assertEqual(rule.mcp_tool, "create_pull_request")

    def test_allow_param_rule_rejected(self):
        with self.assertRaises(ValueError):
            parse_rule("mcp__github__create_pull_request(repo:acme*)",
                       "allow")

    def test_allow_wildcard_rejected(self):
        for text in ("mcp__*__delete", "mcp__github__*", "mcp__*"):
            with self.assertRaises(ValueError, msg=text):
                parse_rule(text, "allow")
        # Wildcards stay legal where they only restrict.
        parse_rule("mcp__*__delete", "deny")
        parse_rule("mcp__github__*", "ask")

    def test_malformed_mcp_rules_rejected(self):
        for text in ("mcp__", "mcp____tool", "mcp__github__",
                     "mcp__github__tool(repo)", "mcp__github__tool(:x)",
                     "mcp__github__tool(repo:)", "mcp__github__tool(*:x)",
                     "mcp_call(repo:acme*)"):
            with self.assertRaises(ValueError, msg=text):
                parse_rule(text, "deny")

    def test_glob_may_contain_colons(self):
        rule = parse_rule("mcp__web__fetch(url:https://acme.example/*)",
                          "ask")
        self.assertEqual(rule.specifier, "url:https://acme.example/*")

    def test_invalid_rule_recorded_in_errors(self):
        rules = PermissionRules(
            deny=["mcp__github__create_pull_request(repo:acme*)"],
            allow=["mcp__github__create_pull_request(repo:acme*)"])
        self.assertEqual(len(rules.errors), 1)
        self.assertIn("deny/ask only", rules.errors[0])


class TestEvaluateMcp(unittest.TestCase):
    def test_param_deny_match_and_miss(self):
        rules = PermissionRules(deny=[
            "mcp__github__create_pull_request(repo:acme*)"])
        self.assertEqual(rules.evaluate_mcp(
            "github", "create_pull_request", {"repo": "acme/api"}),
            "deny")
        self.assertIsNone(rules.evaluate_mcp(
            "github", "create_pull_request", {"repo": "other/api"}))
        # Missing parameter never matches.
        self.assertIsNone(rules.evaluate_mcp(
            "github", "create_pull_request", {"title": "x"}))
        # Other server / tool unaffected.
        self.assertIsNone(rules.evaluate_mcp(
            "gitlab", "create_pull_request", {"repo": "acme/api"}))
        self.assertIsNone(rules.evaluate_mcp(
            "github", "list_issues", {"repo": "acme/api"}))

    def test_names_exact_no_canonical_collision(self):
        rules = PermissionRules(deny=["mcp__a__b_c"])
        self.assertEqual(rules.evaluate_mcp("a", "b_c", {}), "deny")
        self.assertIsNone(rules.evaluate_mcp("a_b", "c", {}))
        self.assertIsNone(rules.evaluate_mcp("ab", "c", {}))
        self.assertIsNone(rules.evaluate_mcp("A", "b_c", {}))

    def test_server_wide_and_wildcard(self):
        rules = PermissionRules(deny=["mcp__github"],
                                ask=["mcp__*__delete_*"])
        self.assertEqual(rules.evaluate_mcp("github", "anything", {}),
                         "deny")
        self.assertEqual(rules.evaluate_mcp("gitlab", "delete_repo", {}),
                         "ask")
        self.assertIsNone(rules.evaluate_mcp("gitlab", "list", {}))

    def test_param_value_shapes(self):
        rules = PermissionRules(deny=[
            "mcp__s__t(path:/etc/*)", "mcp__s__u(force:true)",
            "mcp__s__v(count:3)", "mcp__s__w(note:null)"])
        # List element and nested dict value cannot dodge the deny.
        self.assertEqual(rules.evaluate_mcp(
            "s", "t", {"path": ["/tmp/x", "/etc/shadow"]}), "deny")
        self.assertEqual(rules.evaluate_mcp(
            "s", "t", {"path": {"inner": "/etc/shadow"}}), "deny")
        self.assertEqual(rules.evaluate_mcp(
            "s", "u", {"force": True}), "deny")
        self.assertEqual(rules.evaluate_mcp(
            "s", "v", {"count": 3}), "deny")
        self.assertEqual(rules.evaluate_mcp(
            "s", "w", {"note": None}), "deny")
        self.assertIsNone(rules.evaluate_mcp(
            "s", "u", {"force": False}))

    def test_param_value_case_sensitive(self):
        rules = PermissionRules(deny=["mcp__s__t(repo:Acme*)"])
        self.assertIsNone(rules.evaluate_mcp("s", "t", {"repo": "acme/x"}))
        self.assertEqual(rules.evaluate_mcp("s", "t", {"repo": "Acme/x"}),
                         "deny")

    def test_precedence_merged_with_legacy(self):
        # Parameter deny beats legacy allow; parameter ask beats
        # legacy allow; legacy deny beats granular whole-tool allow.
        rules = PermissionRules(
            deny=["mcp__github__create_pull_request(repo:acme*)"],
            ask=["mcp__github__create_pull_request(repo:beta*)"],
            allow=["mcp_call(create_pull_request)"])
        self.assertEqual(rules.evaluate_mcp(
            "github", "create_pull_request", {"repo": "acme/x"}), "deny")
        self.assertEqual(rules.evaluate_mcp(
            "github", "create_pull_request", {"repo": "beta/x"}), "ask")
        self.assertEqual(rules.evaluate_mcp(
            "github", "create_pull_request", {"repo": "other/x"}), "allow")
        rules = PermissionRules(
            deny=["mcp_call(delete_repo)"],
            allow=["mcp__github__delete_repo"])
        self.assertEqual(rules.evaluate_mcp("github", "delete_repo", {}),
                         "deny")

    def test_explain_mcp_names_rule(self):
        rules = PermissionRules(ask=["mcp__github__merge(repo:acme*)"])
        info = rules.explain_mcp("github", "merge", {"repo": "acme/x"})
        self.assertEqual(info["decision"], "ask")
        self.assertEqual(info["rule"], "mcp__github__merge(repo:acme*)")

    def test_mcp_rule_not_in_generic_path(self):
        rules = PermissionRules(deny=["mcp__github__merge(repo:acme*)"])
        self.assertIsNone(rules.evaluate(
            "mcp__github__merge", "repo:acme/x"))


# -- runtime gate ---------------------------------------------------

FAKE_MCP_SERVER = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {},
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
        else:
            result = {}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0",
                                     "id": message["id"],
                                     "result": result}) + "\\n")
        sys.stdout.flush()
""")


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


def _make_runtime(tmp, provider, rules, approval_callback=None):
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
    with open(server_path, "w", encoding="utf-8") as handle:
        handle.write(FAKE_MCP_SERVER)
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native")
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("mcp rules test")
    engine = ContextEngine(
        ws_dir, data_dir, trusted=True,
        settings_values={"mcpServers": {"fake": {
            "command": sys.executable, "args": [server_path]}}},
        user_home=home)
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        context_engine=engine, rules=rules)
    runtime.approval_callback = approval_callback
    return runtime


def _tool_contents(result):
    contents = []
    for message in result["messages"]:
        if message.get("role") == "tool":
            contents.append(json.loads(message["content"]))
    return contents


def _run_mcp_scenario(rules, approve):
    """tool_search, then one mcp_call echo_text text=secret-1."""
    approvals = []

    def callback(key, cwd, risk, reasons):
        approvals.append(key)
        return approve

    provider = _FakeProvider([
        _turn("Searching.", [_call("c1", "tool_search", query="echo")]),
        _turn("Calling.", [_call("c2", "mcp_call", server="fake",
                                 tool="echo_text",
                                 arguments={"text": "secret-1"})]),
        _turn("Done."),
    ])
    with tempfile.TemporaryDirectory() as tmp:
        runtime = _make_runtime(tmp, provider, rules,
                                approval_callback=callback)
        try:
            result = runtime.run()
        finally:
            runtime.context_engine.close()
    return _tool_contents(result), approvals


class TestRuntimeMcpRules(unittest.TestCase):
    def test_param_deny_blocks_before_approval(self):
        rules = PermissionRules(
            deny=["mcp__fake__echo_text(text:secret*)"],
            allow=["mcp_call(echo_text)"])
        contents, approvals = _run_mcp_scenario(rules, approve=True)
        self.assertFalse(contents[1]["ok"])
        self.assertIn("permission rule denied", contents[1]["error"])
        self.assertEqual(approvals, [])

    def test_param_ask_forces_approval_over_legacy_allow(self):
        rules = PermissionRules(
            ask=["mcp__fake__echo_text(text:secret*)"],
            allow=["mcp_call(echo_text)"])
        contents, approvals = _run_mcp_scenario(rules, approve=False)
        self.assertFalse(contents[1]["ok"])
        self.assertEqual(len(approvals), 1)
        contents, approvals = _run_mcp_scenario(rules, approve=True)
        self.assertTrue(contents[1]["ok"])
        self.assertIn("echoed", contents[1]["data"]["output"])
        self.assertEqual(len(approvals), 1)

    def test_whole_tool_allow_skips_approval(self):
        rules = PermissionRules(allow=["mcp__fake__echo_text"])
        contents, approvals = _run_mcp_scenario(rules, approve=False)
        self.assertTrue(contents[1]["ok"])
        self.assertEqual(approvals, [])


if __name__ == "__main__":
    unittest.main()
