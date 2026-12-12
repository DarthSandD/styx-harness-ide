"""Stage 2 MCP deferred schemas and staged compaction tests.

MCP: a real stdio JSON-RPC server (a small Python script) proves
the client handshake, deferred schema loading, and tool calls; a
call before schema load is refused. Compaction: pruning stubs old
tool results, summarizing preserves user requests and conclusions,
re-injection carries task and plan, and system tiers plus recent
turns survive untouched.
"""
import json
import os
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.compaction import (
    maybe_compact,
    messages_tokens,
    prune_tool_results,
    reinjection_block,
    summarize_old_turns,
)
from styx_harness.mcp import McpRegistry

FAKE_MCP_SERVER = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        method = message.get("method")
        if "id" not in message:
            continue
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{
                "name": "echo_text",
                "description": "Echo the given text back",
                "inputSchema": {"type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"]}}]}
        elif method == "tools/call":
            args = message["params"]["arguments"]
            result = {"content": [{"type": "text",
                                   "text": "echo: " + args["text"]}],
                      "isError": False}
        else:
            result = {}
        sys.stdout.write(json.dumps(
            {"jsonrpc": "2.0", "id": message["id"],
             "result": result}) + "\\n")
        sys.stdout.flush()
""")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class McpTests(unittest.TestCase):
    def _registry(self, tmp):
        server_path = os.path.join(tmp, "fake_mcp.py")
        write(server_path, FAKE_MCP_SERVER)
        values = {"mcpServers": {"fake": {
            "command": sys.executable, "args": [server_path]}}}
        return McpRegistry.from_settings(values, tmp, timeout=10)

    def test_deferred_schema_then_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = self._registry(tmp)
            try:
                self.assertEqual(registry.warnings, [])
                index = registry.render_index()
                self.assertIn("fake/echo_text", index)
                # Schema details stay out of the index.
                self.assertNotIn("inputSchema", index)
                # Calling before loading the schema is refused.
                with self.assertRaises(ValueError):
                    registry.call("fake", "echo_text", {"text": "hi"})
                matches = registry.search("echo")
                self.assertEqual(matches, [("fake", "echo_text")])
                schema = registry.load_schema("fake", "echo_text")
                self.assertIn("inputSchema", schema)
                result = registry.call("fake", "echo_text",
                                       {"text": "hello styx"})
                self.assertIn("echo: hello styx",
                              json.dumps(result))
            finally:
                registry.stop_all()

    def test_broken_server_warns_and_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            values = {"mcpServers": {"broken": {
                "command": os.path.join(tmp, "does-not-exist")}}}
            registry = McpRegistry.from_settings(values, tmp, timeout=5)
            self.assertEqual(registry.tool_index(), [])
            self.assertTrue(any("failed to start" in w
                                for w in registry.warnings))
            registry.stop_all()


def long_conversation(turns=12, tool_chars=2000):
    messages = [{"role": "system", "content": "tier one"},
                {"role": "system", "content": "tier two"}]
    for index in range(turns):
        messages.append({"role": "user",
                         "content": "request number %d" % index})
        messages.append({"role": "assistant", "content": "",
                         "tool_calls": [{"id": "c%d" % index,
                                         "type": "function",
                                         "function": {"name": "read",
                                                      "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": "c%d" % index,
                         "name": "read",
                         "content": '{"ok": true, "data": "%s"}'
                                    % ("x" * tool_chars)})
        messages.append({"role": "assistant",
                         "content": "conclusion number %d" % index})
    return messages


class CompactionTests(unittest.TestCase):
    def test_prune_stubs_old_tool_results_only(self):
        messages = long_conversation()
        pruned_messages, pruned = prune_tool_results(messages)
        self.assertGreater(pruned, 0)
        # System tiers and the recent window are untouched.
        self.assertEqual(pruned_messages[0]["content"], "tier one")
        self.assertEqual(pruned_messages[-1]["content"],
                         "conclusion number 11")
        stubs = [m for m in pruned_messages
                 if "pruned by compaction" in str(m.get("content"))]
        self.assertEqual(len(stubs), pruned)
        self.assertLess(messages_tokens(pruned_messages),
                        messages_tokens(messages))

    def test_summarize_preserves_requests_and_conclusions(self):
        messages = long_conversation()
        compacted, count = summarize_old_turns(messages)
        self.assertGreater(count, 0)
        joined = "\n".join(str(m.get("content")) for m in compacted)
        self.assertIn("Compacted conversation summary", joined)
        self.assertIn("request number 0", joined)
        self.assertIn("conclusion number 5", joined)
        # Recent turns survive verbatim; no orphaned tool results.
        self.assertEqual(compacted[-1]["content"], "conclusion number 11")
        roles = [m["role"] for m in compacted]
        self.assertEqual(roles[:2], ["system", "system"])

    def test_maybe_compact_stages_and_reinjects(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = os.path.join(tmp, "plan.md")
            write(plan_path, "# Plan\n1. do the thing\n2. verify it\n")
            messages = long_conversation()
            reinjection = reinjection_block(
                task="ship the feature", plan_path=plan_path,
                files_changed="changed or created: a.py",
                commands_run=["python3 -m unittest"],
                loaded_skills=["deploy"],
                instruction_sources=["/ws/STYX.md"])
            compacted, report = maybe_compact(
                messages, window_tokens=4000, reinjection=reinjection)
            self.assertIsNotNone(report)
            self.assertLess(report["tokens_after"],
                            report["tokens_before"])
            joined = "\n".join(str(m.get("content")) for m in compacted)
            self.assertIn("Original task: ship the feature", joined)
            self.assertIn("do the thing", joined)
            self.assertIn("a.py", joined)
            self.assertIn("deploy", joined)

    def test_no_compaction_under_threshold(self):
        messages = [{"role": "system", "content": "s"},
                    {"role": "user", "content": "hi"}]
        compacted, report = maybe_compact(messages, window_tokens=200000)
        self.assertIsNone(report)
        self.assertEqual(compacted, messages)


if __name__ == "__main__":
    unittest.main()
