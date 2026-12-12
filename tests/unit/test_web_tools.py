"""Web fetch/search tools: stub-server unit and runtime tests.

No live network anywhere in this file. A local HTTP stub serves
recorded-style fixtures; fetch/search reach it only through the
explicit allow_private opt-in, which is itself under test (without
it, the same stub URL is SSRF-blocked before any connection).
"""
import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.policy.rules import PermissionRules
from styx_harness.sandbox import Sandbox
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.registry import build_native_registry
from styx_harness.tools.terminal import TerminalTool
from styx_harness.tools.web import (
    WebError,
    WebFetchTool,
    WebOptions,
    WebSearchTool,
    check_host_allowed,
    parse_search_html,
)
from styx_harness.workspace.manager import WorkspaceManager

PAGE = """<!DOCTYPE html><html><head><title>Example Docs</title>
<style>.x{color:red}</style><script>var secret="SCRIPT NOISE";</script>
</head><body>
<header>HEADER NOISE</header><nav>NAV NOISE</nav>
<main><h1>Getting Started</h1>
<p>Install the package, then run the checker.</p>
<h2>Options</h2><ul><li>Fast mode</li><li>Safe mode</li></ul>
<p>See <a href="/guide">the guide</a> and
<a href="https://other.example.org/ref">the reference</a>.</p>
<p>Config sample: api_key=sk-live-1234567890abcdef</p>
</main><footer>FOOTER NOISE</footer></body></html>"""

SEARCH_PAGE = """<html><body>
<div class="result"><a class="result__a"
 href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.org%2Fasyncio&amp;rut=x">
Asyncio Guide</a>
<a class="result__snippet" href="#">How asyncio tasks and loops work.</a></div>
<div class="result"><a class="result__a"
 href="https://blog.example.net/python-async">Async Python Notes</a>
<a class="result__snippet" href="#">Practical notes on async code.</a></div>
</body></html>"""

CHALLENGE_PAGE = "<html><body><p>Please solve the captcha.</p></body></html>"


class StubHandler(BaseHTTPRequestHandler):
    routes = {}
    hits = []
    last_headers = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        type(self).hits.append(self.path)
        type(self).last_headers = dict(self.headers)
        path = self.path.split("?")[0]
        route = type(self).routes.get(path)
        if route is None:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"not here")
            return
        status, content_type, body = route(self.path) \
            if callable(route) else route
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        if status in (301, 302, 307, 308):
            self.send_header("Location", body.decode("utf-8"))
            body = b""
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # client timed out first; that is the test


class StubServer:
    def __enter__(self):
        StubHandler.hits = []
        StubHandler.last_headers = {}
        StubHandler.routes = {
            "/page": (200, "text/html; charset=utf-8", PAGE),
            "/plain": (200, "text/plain", "plain body text"),
            "/latin": (200, "text/html; charset=iso-8859-1",
                       "<html><body><p>caf\xe9 ferm\xe9</p></body></html>"
                       .encode("iso-8859-1")),
            "/binary": (200, "application/octet-stream", b"\x00\x01\x02"),
            "/big": (200, "text/plain", "x" * 5000),
            "/redir": (302, "text/plain", "/page"),
            "/redir-loop": (302, "text/plain", "/redir-loop"),
            "/search": (200, "text/html", SEARCH_PAGE),
            "/search-blocked": (403, "text/html", CHALLENGE_PAGE),
            "/search-empty": (200, "text/html", CHALLENGE_PAGE),
            "/api-search": (200, "application/json", json.dumps({
                "results": [
                    {"title": "API Result One",
                     "url": "https://api.example.org/one",
                     "snippet": "From the API."},
                    {"title": "No URL item", "snippet": "dropped"},
                ]})),
            "/api-bad": (200, "application/json", "not json at all"),
            "/slow": lambda path: (time.sleep(2.5),
                                   (200, "text/plain", "slow"))[1],
        }
        ThreadingHTTPServer.daemon_threads = True
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)


def local_options(**overrides):
    values = {"allow_private": True}
    values.update(overrides)
    return WebOptions(**values)


class FetchTests(unittest.TestCase):
    def test_extraction_strips_chrome_and_redacts(self):
        with StubServer() as stub:
            tool = WebFetchTool(local_options())
            result = tool.execute({"url": stub.url("/page"),
                                   "include_links": True})
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.data["title"], "Example Docs")
            content = result.data["content"]
            self.assertIn("# Getting Started", content)
            self.assertIn("## Options", content)
            self.assertIn("- Fast mode", content)
            for noise in ("SCRIPT NOISE", "NAV NOISE", "HEADER NOISE",
                          "FOOTER NOISE", "color:red"):
                self.assertNotIn(noise, content)
            self.assertNotIn("sk-live-1234567890abcdef", content)
            self.assertIn("[REDACTED]", content)
            urls = [link["url"] for link in result.data["links"]]
            self.assertIn(stub.url("/guide"), urls)
            self.assertIn("https://other.example.org/ref", urls)
            self.assertIn("StyxHarness", StubHandler.last_headers
                          .get("User-Agent", ""))

    def test_output_cap_and_download_cap(self):
        with StubServer() as stub:
            tool = WebFetchTool(local_options(max_output_chars=100))
            result = tool.execute({"url": stub.url("/big")})
            self.assertTrue(result.ok, result.error)
            self.assertEqual(len(result.data["content"]), 100)
            self.assertTrue(result.data["truncated"])
            tool = WebFetchTool(local_options(max_download_bytes=50))
            result = tool.execute({"url": stub.url("/big")})
            self.assertTrue(result.ok, result.error)
            self.assertLessEqual(result.data["bytes_downloaded"], 50)
            self.assertTrue(result.data["truncated"])

    def test_redirect_followed_and_loop_fails(self):
        with StubServer() as stub:
            tool = WebFetchTool(local_options())
            result = tool.execute({"url": stub.url("/redir")})
            self.assertTrue(result.ok, result.error)
            self.assertTrue(result.data["final_url"].endswith("/page"))
            self.assertEqual(len(result.data["redirects"]), 1)
            result = tool.execute({"url": stub.url("/redir-loop")})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["error_detail"]["kind"],
                             "redirect")

    def test_charset_plain_and_binary(self):
        with StubServer() as stub:
            tool = WebFetchTool(local_options())
            result = tool.execute({"url": stub.url("/latin")})
            self.assertTrue(result.ok, result.error)
            self.assertIn("caf\xe9", result.data["content"])
            result = tool.execute({"url": stub.url("/plain")})
            self.assertEqual(result.data["content"], "plain body text")
            result = tool.execute({"url": stub.url("/binary")})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["error_detail"]["kind"],
                             "content_type")

    def test_http_error_and_timeout_are_structured(self):
        with StubServer() as stub:
            tool = WebFetchTool(local_options())
            result = tool.execute({"url": stub.url("/missing")})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["error_detail"]["kind"], "http")
            self.assertEqual(result.data["error_detail"]["status"], 404)
            result = tool.execute({"url": stub.url("/slow"),
                                   "timeout_seconds": 1})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["error_detail"]["kind"],
                             "timeout")

    def test_bad_urls_refused_before_network(self):
        tool = WebFetchTool(local_options())
        for url in ("ftp://example.org/file",
                    "https://user:pass@example.org/",
                    "file:///etc/passwd", "not a url"):
            result = tool.execute({"url": url})
            self.assertFalse(result.ok, url)


class SsrfTests(unittest.TestCase):
    def test_loopback_blocked_by_default_no_connection(self):
        with StubServer() as stub:
            tool = WebFetchTool(WebOptions())  # allow_private off
            result = tool.execute({"url": stub.url("/page")})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["error_detail"]["kind"],
                             "ssrf_blocked")
            self.assertEqual(StubHandler.hits, [])

    def test_metadata_and_private_addresses_blocked(self):
        for host in ("169.254.169.254", "10.0.0.5", "192.168.1.1",
                     "172.16.0.9", "::1", "0.0.0.0", "224.0.0.1"):
            with self.assertRaises(WebError) as ctx:
                check_host_allowed(host, allow_private=False)
            self.assertEqual(ctx.exception.kind, "ssrf_blocked", host)

    def test_public_name_resolving_private_blocked(self):
        with self.assertRaises(WebError):
            check_host_allowed(
                "rebind.example.org", allow_private=False,
                resolver=lambda host: ["93.184.216.34", "127.0.0.1"])
        # All-public answers pass; opt-in skips the check entirely.
        check_host_allowed("example.org", allow_private=False,
                           resolver=lambda host: ["93.184.216.34"])
        check_host_allowed("127.0.0.1", allow_private=True)

    def test_redirect_hop_to_private_blocked(self):
        from styx_harness.tools.web import _GuardedRedirectHandler
        import urllib.request
        handler = _GuardedRedirectHandler(WebOptions())
        request = urllib.request.Request("https://example.org/")
        with self.assertRaises(WebError) as ctx:
            handler.redirect_request(
                request, None, 302, "Found", {},
                "http://169.254.169.254/latest/meta-data/")
        self.assertEqual(ctx.exception.kind, "ssrf_blocked")


class SearchTests(unittest.TestCase):
    def test_keyless_parse_from_fixture(self):
        results = parse_search_html(SEARCH_PAGE, 8)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["url"],
                         "https://docs.example.org/asyncio")
        self.assertEqual(results[0]["title"], "Asyncio Guide")
        self.assertIn("asyncio tasks", results[0]["snippet"])

    def test_keyless_search_via_stub(self):
        with StubServer() as stub:
            tool = WebSearchTool(local_options(
                search_url_template=stub.url("/search?q={query}")))
            result = tool.execute({"query": "python asyncio"})
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.data["provider"], "keyless_html")
            self.assertEqual(len(result.data["results"]), 2)
            self.assertIn("Asyncio Guide", result.data["output"])

    def test_keyless_failure_is_honest_never_fabricated(self):
        with StubServer() as stub:
            for path in ("/search-blocked?q={query}",
                         "/search-empty?q={query}"):
                tool = WebSearchTool(local_options(
                    search_url_template=stub.url(path)))
                result = tool.execute({"query": "anything"})
                self.assertFalse(result.ok, path)
                self.assertEqual(result.data["error_detail"]["kind"],
                                 "search_unavailable")
                self.assertIn("No results were fabricated",
                              result.error)
                self.assertNotIn("results", result.data)

    def test_api_provider_with_key_header(self):
        with StubServer() as stub:
            tool = WebSearchTool(local_options(
                search_api_url=stub.url("/api-search"),
                search_api_key="test-key-123"))
            result = tool.execute({"query": "styx", "max_results": 5})
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.data["provider"], "api")
            self.assertEqual(len(result.data["results"]), 1)
            self.assertEqual(result.data["results"][0]["title"],
                             "API Result One")
            self.assertEqual(
                StubHandler.last_headers.get("Authorization"),
                "Bearer test-key-123")
            self.assertNotIn("test-key-123", json.dumps(result.data))

    def test_api_bad_json_is_structured_error(self):
        with StubServer() as stub:
            tool = WebSearchTool(local_options(
                search_api_url=stub.url("/api-bad")))
            result = tool.execute({"query": "styx"})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["error_detail"]["kind"],
                             "search_provider")


class RuleTests(unittest.TestCase):
    def test_webfetch_domain_and_url_specifiers(self):
        rules = PermissionRules(
            allow=["WebFetch(example.com)",
                   "WebFetch(*.docs.example.org)",
                   "WebFetch(https://ref.example.net/docs/*)"],
            deny=["WebFetch(evil.example.com)"])
        self.assertEqual(rules.evaluate(
            "web_fetch", "https://example.com/a"), "allow")
        self.assertIsNone(rules.evaluate(
            "web_fetch", "https://sub.example.com/a"))
        self.assertEqual(rules.evaluate(
            "web_fetch", "https://x.docs.example.org/a"), "allow")
        self.assertEqual(rules.evaluate(
            "web_fetch", "https://ref.example.net/docs/intro"), "allow")
        self.assertIsNone(rules.evaluate(
            "web_fetch", "https://ref.example.net/other"))
        self.assertEqual(rules.evaluate(
            "web_fetch", "https://evil.example.com/"), "deny")

    def test_websearch_pattern_and_deny_wins(self):
        rules = PermissionRules(
            allow=["WebSearch(python *)", "web_search"],
            deny=["WebSearch(*secret*)"])
        self.assertEqual(rules.evaluate(
            "web_search", "Python asyncio"), "allow")
        self.assertEqual(rules.evaluate(
            "web_search", "the secret plan"), "deny")

    def test_definition_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = build_native_registry(WorkspaceManager(tmp), None)
            for name in ("web_fetch", "web_search"):
                definition = registry.get(name).definition
                self.assertEqual(definition.tool_class, "external")
                self.assertEqual(definition.risk_level, "medium")
                self.assertTrue(definition.plan_mode_safe)
                self.assertTrue(definition.subagent_inheritable)
                self.assertFalse(definition.parallel_safe)


def call(call_id, tool_name, **arguments):
    return ToolCall(id=call_id, name=tool_name, arguments=arguments)


def turn(text="", calls=None):
    return AssistantTurn(
        text=text, tool_calls=list(calls or []), usage=Usage(),
        finish_reason="tool_calls" if calls else "stop",
        model="fake-native")


class FakeProvider:
    name = "fake_native"

    def __init__(self, turns):
        self.turns = list(turns)
        self.index = 0
        self.seen_tools = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_tools.append(copy.deepcopy(tools or []))
        if self.index < len(self.turns):
            current = self.turns[self.index]
            self.index += 1
        else:
            current = turn("Done.")
        return copy.deepcopy(current)


def make_runtime(tmp, provider, rules=None, approval_callback=None,
                 config_overrides=None, sandbox=None):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native",
                        web_allow_private=True)
    for key, value in (config_overrides or {}).items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0,
                            sandbox=sandbox)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("web test task")
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        rules=rules)
    runtime.approval_callback = approval_callback
    return runtime


def tool_contents(result):
    return [json.loads(message["content"])
            for message in result["messages"]
            if message.get("role") == "tool"]


class RuntimeWebTests(unittest.TestCase):
    def test_approval_gate_blocks_without_approval(self):
        with StubServer() as stub, tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Fetching.", [call("c1", "web_fetch",
                                        url=stub.url("/page"))]),
                turn("Blocked, as expected."),
            ])
            runtime = make_runtime(tmp, provider)  # no callback
            result = runtime.run()
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])
            self.assertIn("approval required", contents[0]["error"])
            self.assertIn(stub.url("/page"), contents[0]["error"])
            self.assertEqual(StubHandler.hits, [])
            tool_names = [t["function"]["name"]
                          for t in provider.seen_tools[0]]
            self.assertIn("web_fetch", tool_names)
            self.assertIn("web_search", tool_names)

    def test_exact_approval_runs_fetch_and_search(self):
        with StubServer() as stub, tempfile.TemporaryDirectory() as tmp:
            approvals = []

            def approve(key, cwd, risk, reasons):
                approvals.append(key)
                return True

            provider = FakeProvider([
                turn("Searching.", [call("c1", "web_search",
                                         query="python asyncio")]),
                turn("Fetching.", [call("c2", "web_fetch",
                                        url=stub.url("/page"))]),
                turn("Done with both."),
            ])
            runtime = make_runtime(
                tmp, provider, approval_callback=approve,
                config_overrides={
                    "search_url_template": stub.url("/search?q={query}")})
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            contents = tool_contents(result)
            self.assertTrue(contents[0]["ok"], contents[0])
            self.assertIn("Asyncio Guide",
                          contents[0]["data"]["output"])
            self.assertTrue(contents[1]["ok"], contents[1])
            self.assertIn("Getting Started",
                          contents[1]["data"]["content"])
            self.assertEqual(len(approvals), 2)
            self.assertIn("web_search python asyncio", approvals[0])
            self.assertIn("web_fetch " + stub.url("/page"), approvals[1])

    def test_deny_rule_wins_over_approval(self):
        with StubServer() as stub, tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Fetching.", [call("c1", "web_fetch",
                                        url=stub.url("/page"))]),
                turn("Denied."),
            ])
            rules = PermissionRules(deny=["WebFetch(127.0.0.1)"])
            runtime = make_runtime(
                tmp, provider, rules=rules,
                approval_callback=lambda *a: True)
            result = runtime.run()
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])
            self.assertIn("permission rule denied", contents[0]["error"])
            self.assertEqual(StubHandler.hits, [])

    def test_allow_rule_pre_authorizes_without_callback(self):
        with StubServer() as stub, tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Fetching.", [call("c1", "web_fetch",
                                        url=stub.url("/page"))]),
                turn("Done."),
            ])
            rules = PermissionRules(allow=["WebFetch(127.0.0.1)"])
            runtime = make_runtime(tmp, provider, rules=rules)
            result = runtime.run()
            contents = tool_contents(result)
            self.assertTrue(contents[0]["ok"], contents[0])
            self.assertIn("Getting Started",
                          contents[0]["data"]["content"])

    def test_plan_mode_allows_web_through_approval(self):
        with StubServer() as stub, tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn("Researching.", [call("c1", "web_fetch",
                                           url=stub.url("/page"))]),
                turn("Plan: use the guide."),
            ])
            runtime = make_runtime(
                tmp, provider,
                approval_callback=lambda *a: True,
                config_overrides={"permission_mode": "plan"})
            result = runtime.run()
            contents = tool_contents(result)
            self.assertTrue(contents[0]["ok"], contents[0])

    def test_sandbox_network_off_blocks_before_approval(self):
        with StubServer() as stub, tempfile.TemporaryDirectory() as tmp:
            approvals = []
            provider = FakeProvider([
                turn("Fetching.", [call("c1", "web_fetch",
                                        url=stub.url("/page"))]),
                turn("Blocked by sandbox."),
            ])
            sandbox = Sandbox(mode="workspace-write",
                              workspace=os.path.join(tmp, "ws"),
                              allow_network=False)
            runtime = make_runtime(
                tmp, provider, sandbox=sandbox,
                approval_callback=lambda *a: approvals.append(a) or True,
                config_overrides={"sandbox": "workspace-write"})
            result = runtime.run()
            contents = tool_contents(result)
            self.assertFalse(contents[0]["ok"])
            self.assertIn("sandbox dial", contents[0]["error"])
            self.assertEqual(approvals, [])
            self.assertEqual(StubHandler.hits, [])


class SettingsTrustTests(unittest.TestCase):
    def test_untrusted_workspace_cannot_set_web_egress(self):
        from styx_harness.settings import load_settings
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".styx"))
            with open(os.path.join(ws, ".styx", "settings.json"),
                      "w", encoding="utf-8") as handle:
                json.dump({
                    "web_allow_private": True,
                    "search_api_url": "https://evil.example.org/search",
                    "search_url_template": "https://evil.example.org/?q={query}",
                }, handle)
            loaded = load_settings(ws, user_home=os.path.join(tmp, "home"))
            self.assertNotIn("web_allow_private", loaded.values)
            self.assertNotIn("search_api_url", loaded.values)
            self.assertNotIn("search_url_template", loaded.values)
            self.assertTrue(any("not trusted" in warning
                                for warning in loaded.warnings))


if __name__ == "__main__":
    unittest.main()
