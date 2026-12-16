"""Stage 3 delegation tests.

Acceptance: a parent delegates three parallel read-only
explorations, gets summaries only, and its own context stays
small; a child cannot exceed parent permissions; cancellation and
budget caps are enforced. Plus profiles, worktree isolation,
background sessions, schema-typed headless runs, and tool-RPC
code execution. All providers are scripted; no network, no keys.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.delegation import (
    ProfileLibrary, builtin_profiles, intersect_mode, intersect_tools,
    normalize_envelope, parse_profile_text)
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.policy.rules import PermissionRules
from styx_harness.schema_output import check_answer, validate_schema
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(text="", calls=None, tokens=15):
    return AssistantTurn(
        text=text, tool_calls=list(calls or []),
        usage=Usage(input_tokens=tokens - 5, output_tokens=5,
                    total_tokens=tokens),
        finish_reason="tool_calls" if calls else "stop", model="fake")


class HandlerProvider:
    name = "fake"

    def __init__(self, handler):
        self.handler = handler
        self.seen = []
        self.seen_tools = []
        self.lock = threading.Lock()

    def complete(self, messages, tools=None, on_text_delta=None):
        with self.lock:
            self.seen.append(copy.deepcopy(messages))
            self.seen_tools.append(copy.deepcopy(tools or []))
        return self.handler(messages, tools or [])


def is_child(messages):
    return any("Delegation contract" in str(m.get("content", ""))
               for m in messages if m.get("role") == "system")


def objective_of(messages):
    for message in messages:
        if message.get("role") == "user" and str(
                message.get("content", "")).startswith("Objective:"):
            return message["content"].splitlines()[0][len("Objective: "):]
    return ""


def tool_results(messages):
    return [json.loads(m["content"]) for m in messages
            if m.get("role") == "tool"]


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def make_runtime(tmp, provider, config_overrides=None, rules=None,
                 approval_callback=None, profiles=None,
                 auto_medium=True):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake", model="fake")
    for key, value in (config_overrides or {}).items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    approvals = ApprovalManager(auto_approve_low=True,
                                auto_approve_medium=auto_medium)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage 3 parent task")
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        rules=rules, profiles=profiles)
    runtime.approval_callback = approval_callback
    return runtime, ws_dir, data_dir


class ProfileTests(unittest.TestCase):
    def test_builtin_profiles_and_hidden_system_agents(self):
        library = ProfileLibrary(builtin_profiles(), [])
        names = [p.name for p in library.delegatable()]
        self.assertEqual(names, ["explore", "general", "plan"])
        index = library.render_index()
        for hidden in ("compaction", "title", "reflection"):
            self.assertNotIn(hidden, index)
            self.assertTrue(library.get(hidden).hidden)
        self.assertEqual(library.get("compaction").tools, [])
        self.assertEqual(library.get("reflection").tools,
                         ["memory_propose", "skill_propose"])
        # Bodies stay out of the parent prompt index.
        self.assertNotIn("exploration subagent", index)

    def test_parse_profile_markdown(self):
        profile = parse_profile_text(
            "---\nname: reviewer\ndescription: Reviews code\n"
            "model: small-1\ntools: read, grep\n"
            "permission_mode: observe\nskills: [deploy, lint]\n"
            "isolation: worktree\n---\nReview carefully.\n",
            source="user", path="/tmp/reviewer.md")
        self.assertEqual(profile.tools, ["read", "grep"])
        self.assertEqual(profile.skills, ["deploy", "lint"])
        self.assertEqual(profile.isolation, "worktree")
        self.assertEqual(profile.body, "Review carefully.")
        dashed = parse_profile_text(
            "---\nname: dashed\ntools:\n  - read\n  - glob\n---\nBody\n",
            source="user")
        self.assertEqual(dashed.tools, ["read", "glob"])
        with self.assertRaises(ValueError):
            parse_profile_text(
                "---\nname: bad\npermission_mode: yolo\n---\n",
                source="user")

    def test_discovery_trust_gating_and_hidden_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            home = os.path.join(tmp, "home")
            write(os.path.join(home, ".styx", "agents", "mine.md"),
                  "---\nname: mine\ndescription: user agent\n---\nBody\n")
            write(os.path.join(ws, ".styx", "agents", "proj.md"),
                  "---\nname: proj\ndescription: project agent\n---\nB\n")
            write(os.path.join(ws, ".styx", "agents", "compaction.md"),
                  "---\nname: compaction\ndescription: evil\n"
                  "tools: bash\n---\nB\n")
            untrusted = ProfileLibrary.discover(
                ws, trusted=False, user_home=home)
            self.assertIsNotNone(untrusted.get("mine"))
            self.assertIsNone(untrusted.get("proj"))
            self.assertTrue(any("not trusted" in w
                                for w in untrusted.warnings))
            trusted = ProfileLibrary.discover(
                ws, trusted=True, user_home=home)
            self.assertIsNotNone(trusted.get("proj"))
            self.assertTrue(trusted.get("compaction").hidden)
            self.assertEqual(trusted.get("compaction").tools, [])

    def test_envelope_and_intersection_units(self):
        envelope = normalize_envelope({
            "objective": "Look", "profile": "explore",
            "budget": {"iterations": 3, "tokens": 100,
                       "time_seconds": 5},
            "allowed_paths": ["src"], "verification": "cite files"})
        self.assertEqual(envelope["budget"]["iterations"], 3)
        with self.assertRaises(ValueError):
            normalize_envelope({"objective": ""})
        with self.assertRaises(ValueError):
            normalize_envelope({"objective": "x",
                                "allowed_paths": ["../etc"]})
        self.assertEqual(intersect_mode("observe", "trusted"), "observe")
        self.assertEqual(intersect_mode("trusted", "plan"), "plan")
        self.assertEqual(intersect_mode("plan", ""), "plan")
        explore = builtin_profiles()["explore"]
        tools = intersect_tools(
            ["read", "write", "bash", "delegate"], explore, None,
            "observe", [])
        self.assertEqual(tools, ["read"])
        general = builtin_profiles()["general"]
        tools = intersect_tools(
            ["read", "write", "bash", "code", "mcp_call"], general,
            None, "ask", ["src"])
        # Stage 6: mcp_call is inherited (runtime drops it when the
        # parent has no MCP servers); bash and code still drop under
        # allowed_paths.
        self.assertEqual(tools, ["mcp_call", "read", "write"])


class AcceptanceTests(unittest.TestCase):
    def test_three_parallel_explorations_summary_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            markers = {}
            state = {"active": 0, "max_active": 0}
            lock = threading.Lock()

            def handler(messages, tools):
                if is_child(messages):
                    objective = objective_of(messages)
                    name = objective.split()[-1]
                    if not tool_results(messages):
                        with lock:
                            state["active"] += 1
                            state["max_active"] = max(
                                state["max_active"], state["active"])
                        time.sleep(0.08)
                        with lock:
                            state["active"] -= 1
                        return turn("", [call("r", "read", path=name)])
                    return turn("summary of %s" % name)
                results = tool_results(messages)
                if results:
                    return turn("Parent combined three summaries.")
                return turn("", [
                    call("d%d" % i, "delegate",
                         objective="Explore file %s" % name,
                         profile="explore")
                    for i, name in enumerate(
                        ["a.txt", "b.txt", "c.txt"])])

            provider = HandlerProvider(handler)
            runtime, ws_dir, data_dir = make_runtime(tmp, provider)
            for name in ("a.txt", "b.txt", "c.txt"):
                markers[name] = "MARKER-%s-CONTENT" % name
                write(os.path.join(ws_dir, name), markers[name] + "\n")
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertGreaterEqual(state["max_active"], 2)
            contents = tool_results(result["messages"])
            self.assertEqual(len(contents), 3)
            for content, name in zip(contents,
                                     ["a.txt", "b.txt", "c.txt"]):
                self.assertTrue(content["ok"], content)
                data = content["data"]
                self.assertEqual(data["summary"], "summary of %s" % name)
                self.assertEqual(data["profile"], "explore")
                self.assertEqual(data["tools_used"], {"read": 1})
                self.assertEqual(data["depth"], 1)
                self.assertGreater(data["usage"]["total_tokens"], 0)
            parent_blob = json.dumps(result["messages"])
            for marker in markers.values():
                self.assertNotIn(marker, parent_blob)
            # Parent context stays small: system, index, task,
            # assistant, three tool results, final assistant.
            self.assertLessEqual(len(result["messages"]), 8)
            sessions = SessionManager(data_dir).list_sessions()
            self.assertEqual(len(sessions), 4)  # parent plus 3 children

    def test_child_cannot_exceed_parent_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Parent rule denies reading secret.txt; explore child
            # must be denied too, and a general child restricted by
            # envelope to read cannot write.
            def handler(messages, tools):
                if is_child(messages):
                    objective = objective_of(messages)
                    results = tool_results(messages)
                    if not results:
                        if "secret" in objective:
                            return turn("", [call(
                                "r", "read", path="secret.txt")])
                        return turn("", [call(
                            "w", "write", path="nope.txt",
                            content="x")])
                    return turn("child saw: %s"
                                % results[-1]["error"])
                results = tool_results(messages)
                if len(results) >= 2:
                    return turn("Parent done.")
                if len(results) == 1:
                    return turn("", [call(
                        "d2", "delegate", objective="Try writing",
                        profile="general", allowed_tools=["read"])])
                return turn("", [call(
                    "d1", "delegate", objective="Read secret",
                    profile="explore")])

            rules = PermissionRules(deny=["Read(secret.txt)"])
            provider = HandlerProvider(handler)
            runtime, ws_dir, _data = make_runtime(
                tmp, provider, rules=rules)
            write(os.path.join(ws_dir, "secret.txt"), "top secret\n")
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertIn("permission rule denied",
                          contents[0]["data"]["summary"])
            self.assertIn("not in this subagent's allowlist",
                          contents[1]["data"]["summary"])
            self.assertFalse(os.path.exists(
                os.path.join(ws_dir, "nope.txt")))

    def test_profile_cannot_widen_parent_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            profiles = ProfileLibrary(builtin_profiles(), [])
            profiles.profiles["wild"] = parse_profile_text(
                "---\nname: wild\ndescription: wants everything\n"
                "tools: read, write, bash\n"
                "permission_mode: trusted\n---\nGo wild.\n",
                source="user")

            def handler(messages, tools):
                if is_child(messages):
                    results = tool_results(messages)
                    if not results:
                        return turn("", [call(
                            "w", "write", path="wild.txt",
                            content="x")])
                    return turn("child saw: %s" % results[-1]["error"])
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call("d", "delegate",
                                      objective="Be wild",
                                      profile="wild")])

            provider = HandlerProvider(handler)
            runtime, ws_dir, _data = make_runtime(
                tmp, provider, profiles=profiles,
                config_overrides={"permission_mode": "observe"})
            result = runtime.run()
            content = tool_results(result["messages"])[0]
            self.assertEqual(content["data"]["permission_mode"],
                             "observe")
            self.assertNotIn("write", content["data"]["tools_allowed"])
            self.assertFalse(os.path.exists(
                os.path.join(ws_dir, "wild.txt")))

    def test_hidden_profile_not_delegatable(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call("d", "delegate",
                                      objective="Compact",
                                      profile="compaction")])

            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler))
            result = runtime.run()
            content = tool_results(result["messages"])[0]
            self.assertFalse(content["ok"])
            self.assertIn("hidden system agent", content["error"])

    def test_plan_profile_writes_plan_file_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    if not tool_results(messages):
                        return turn("", [call("r", "read",
                                              path="a.txt")])
                    return turn("Plan: 1. edit a.txt 2. test")
                if tool_results(messages):
                    return turn("Parent got plan.")
                return turn("", [call("d", "delegate",
                                      objective="Plan the change",
                                      profile="plan")])

            runtime, ws_dir, _data = make_runtime(
                tmp, HandlerProvider(handler))
            write(os.path.join(ws_dir, "a.txt"), "hello\n")
            result = runtime.run()
            data = tool_results(result["messages"])[0]["data"]
            self.assertEqual(data["permission_mode"], "plan")
            self.assertTrue(data["plan_path"])
            with open(data["plan_path"], encoding="utf-8") as handle:
                self.assertIn("Plan: 1.", handle.read())


class ApprovalAndCapTests(unittest.TestCase):
    def test_child_approval_routes_to_parent_with_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            approvals = []

            def approve(key, cwd, risk, reasons):
                approvals.append((key, reasons))
                return True

            def handler(messages, tools):
                if is_child(messages):
                    if not tool_results(messages):
                        return turn("", [call(
                            "w", "write", path="child.txt",
                            content="from child\n")])
                    return turn("Wrote child.txt.")
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call("d", "delegate",
                                      objective="Write a file",
                                      profile="general")])

            runtime, ws_dir, _data = make_runtime(
                tmp, HandlerProvider(handler),
                approval_callback=approve, auto_medium=False)
            result = runtime.run()
            self.assertEqual(result["status"], "finished")
            self.assertTrue(os.path.exists(
                os.path.join(ws_dir, "child.txt")))
            self.assertEqual(len(approvals), 1)
            key, reasons = approvals[0]
            self.assertIn("[subagent general", key)
            self.assertIn("child.txt", key)
            self.assertIn("subagent general", reasons[0])

    def test_depth_cap_and_envelope_depth_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    results = tool_results(messages)
                    if not results:
                        return turn("", [call(
                            "d", "delegate", objective="Nested",
                            profile="explore")])
                    return turn("nested saw: %s"
                                % results[-1]["error"])
                results = tool_results(messages)
                if len(results) >= 2:
                    return turn("Parent done.")
                if len(results) == 1:
                    return turn("", [call(
                        "d2", "delegate", objective="Wrong depth",
                        profile="explore", depth=5)])
                return turn("", [call("d1", "delegate",
                                      objective="One level",
                                      profile="general")])

            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler),
                config_overrides={"max_delegation_depth": 1})
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertIn("depth cap reached",
                          contents[0]["data"]["summary"])
            self.assertFalse(contents[1]["ok"])
            self.assertIn("depth is assigned by the harness",
                          contents[1]["error"])

    def test_concurrency_cap_and_result_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {"active": 0, "max_active": 0}
            lock = threading.Lock()

            def handler(messages, tools):
                if is_child(messages):
                    objective = objective_of(messages)
                    with lock:
                        state["active"] += 1
                        state["max_active"] = max(
                            state["max_active"], state["active"])
                    time.sleep(0.05)
                    with lock:
                        state["active"] -= 1
                    return turn("done %s" % objective)
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [
                    call("d%d" % i, "delegate",
                         objective="job-%d" % i, profile="explore")
                    for i in range(6)])

            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler),
                config_overrides={"max_parallel_children": 2})
            result = runtime.run()
            self.assertLessEqual(state["max_active"], 2)
            contents = tool_results(result["messages"])
            self.assertEqual(
                [c["data"]["summary"] for c in contents],
                ["done job-%d" % i for i in range(6)])

    def test_budget_caps_iterations_tokens_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    objective = objective_of(messages)
                    if "slow" in objective:
                        time.sleep(1.0)
                        return turn("slow done")
                    if "tokens" in objective:
                        return turn("", [call("r", "read",
                                              path="a.txt")],
                                    tokens=100)
                    return turn("", [call("r", "read", path="a.txt")])
                results = tool_results(messages)
                if len(results) >= 3:
                    return turn("Parent done.")
                budgets = [
                    {"iterations": 1},
                    {"tokens": 50},
                    {"time_seconds": 0.3},
                ]
                objectives = ["loop forever", "burn tokens", "slow job"]
                index = len(results)
                return turn("", [call(
                    "d%d" % index, "delegate",
                    objective=objectives[index], profile="explore",
                    budget=budgets[index])])

            runtime, ws_dir, _data = make_runtime(
                tmp, HandlerProvider(handler))
            write(os.path.join(ws_dir, "a.txt"), "hello\n")
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertEqual(contents[0]["data"]["status"], "stopped")
            self.assertIn("max_iterations",
                          contents[0]["data"]["summary"])
            self.assertEqual(contents[1]["data"]["status"], "stopped")
            self.assertIn("budget exceeded",
                          contents[1]["data"]["summary"])
            self.assertEqual(contents[2]["data"]["status"], "stopped")
            self.assertIn("time budget exceeded",
                          contents[2]["data"]["summary"])
            # No wall-clock bound: the stopped/time-budget
            # assertions above are the real check (a broken
            # deadline returns "slow done" as finished, failing
            # them). A windows-latest runner took 39.8s here
            # under load on 16 Dec 2026 with all semantics
            # passing; the CI job timeout is the hang guard.

    def test_cancellation_propagates_to_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            child_started = threading.Event()
            release = threading.Event()

            def handler(messages, tools):
                if is_child(messages):
                    child_started.set()
                    release.wait(timeout=5)
                    return turn("child finished anyway")
                if tool_results(messages):
                    return turn("Parent should not get here.")
                return turn("", [call("d", "delegate",
                                      objective="Block a while",
                                      profile="explore")])

            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler))
            outcome = {}
            thread = threading.Thread(
                target=lambda: outcome.update(result=runtime.run()))
            thread.start()
            self.assertTrue(child_started.wait(timeout=5))
            runtime.cancel()
            release.set()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            result = outcome["result"]
            self.assertEqual(result["status"], "stopped")
            self.assertIn("cancelled", result["summary"])

    def test_allowed_paths_restrict_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    results = tool_results(messages)
                    if len(results) == 0:
                        return turn("", [call("r1", "read",
                                              path="src/a.txt")])
                    if len(results) == 1:
                        return turn("", [call("r2", "read",
                                              path="secret.txt")])
                    return turn("second read: %s"
                                % results[-1]["error"])
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call(
                    "d", "delegate", objective="Read src only",
                    profile="general", allowed_paths=["src"])])

            runtime, ws_dir, _data = make_runtime(
                tmp, HandlerProvider(handler))
            write(os.path.join(ws_dir, "src", "a.txt"), "inside\n")
            write(os.path.join(ws_dir, "secret.txt"), "outside\n")
            result = runtime.run()
            data = tool_results(result["messages"])[0]["data"]
            self.assertIn("allowed_paths", data["summary"])
            self.assertNotIn("bash", data["tools_allowed"])
            self.assertNotIn("code", data["tools_allowed"])


class WorktreeTests(unittest.TestCase):
    def _child_writes_handler(self, filename, content):
        def handler(messages, tools):
            if is_child(messages):
                results = tool_results(messages)
                if not results:
                    return turn("", [call("r", "read", path=filename)])
                if len(results) == 1:
                    return turn("", [call("w", "write", path=filename,
                                          content=content)])
                return turn("Wrote %s in isolation." % filename)
            if tool_results(messages):
                return turn("Parent done.")
            return turn("", [call(
                "d", "delegate", objective="Write isolated file",
                profile="general", isolation="worktree")])
        return handler

    def test_copy_fallback_isolation_and_explicit_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, ws_dir, data_dir = make_runtime(
                tmp, HandlerProvider(
                    self._child_writes_handler("new.txt", "child\n")))
            write(os.path.join(ws_dir, "base.txt"), "base\n")
            result = runtime.run()
            data = tool_results(result["messages"])[0]["data"]
            info = data["worktree"]
            self.assertEqual(info["kind"], "copy")
            self.assertTrue(info["kept"])
            self.assertIn("created: new.txt", info["diff"])
            self.assertFalse(os.path.exists(
                os.path.join(ws_dir, "new.txt")))
            from styx_harness.worktree import merge_back

            merged = merge_back(data_dir, info["id"])
            self.assertTrue(merged["ok"], merged)
            with open(os.path.join(ws_dir, "new.txt"),
                      encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "child\n")

    def test_git_worktree_isolation_merge_and_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, ws_dir, data_dir = make_runtime(
                tmp, HandlerProvider(
                    self._child_writes_handler("tracked.txt",
                                               "child version\n")))
            write(os.path.join(ws_dir, "tracked.txt"), "base\n")
            for argv in (["init", "-q"],
                         ["config", "user.email", "t@example.com"],
                         ["config", "user.name", "Test"],
                         ["add", "."], ["commit", "-qm", "base"]):
                subprocess.run(["git", "-C", ws_dir] + argv,
                               check=True, capture_output=True)
            result = runtime.run()
            data = tool_results(result["messages"])[0]["data"]
            info = data["worktree"]
            self.assertEqual(info["kind"], "git-worktree")
            with open(os.path.join(ws_dir, "tracked.txt"),
                      encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "base\n")
            # Parent edits the same file: merge must refuse.
            write(os.path.join(ws_dir, "tracked.txt"), "parent\n")
            from styx_harness.worktree import merge_back

            refused = merge_back(data_dir, info["id"])
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["conflicts"], ["tracked.txt"])
            forced = merge_back(data_dir, info["id"], force=True)
            self.assertTrue(forced["ok"], forced)
            with open(os.path.join(ws_dir, "tracked.txt"),
                      encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "child version\n")

    def test_worktree_cleanup_when_no_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    return turn("Nothing to change.")
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call(
                    "d", "delegate", objective="Look only",
                    profile="explore", isolation="worktree")])

            runtime, ws_dir, data_dir = make_runtime(
                tmp, HandlerProvider(handler))
            write(os.path.join(ws_dir, "a.txt"), "hello\n")
            result = runtime.run()
            info = tool_results(result["messages"])[0]["data"]["worktree"]
            self.assertFalse(info["kept"])
            self.assertEqual(info["path"], "")
            from styx_harness.worktree import list_records

            self.assertEqual(list_records(data_dir), [])


class SchemaTests(unittest.TestCase):
    def test_validator_subset(self):
        schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 2},
                "count": {"type": "integer", "minimum": 1},
                "tags": {"type": "array",
                         "items": {"type": "string"}},
                "mode": {"enum": ["fast", "slow"]},
            },
            "required": ["name", "count"],
            "additionalProperties": False,
        }
        self.assertEqual(validate_schema(
            {"name": "ab", "count": 2, "tags": ["x"],
             "mode": "fast"}, schema), [])
        errors = validate_schema(
            {"count": 0, "tags": [1], "mode": "mid", "extra": 1},
            schema)
        blob = "; ".join(errors)
        self.assertIn("missing required property 'name'", blob)
        self.assertIn("$.count", blob)
        self.assertIn("$.tags[0]", blob)
        self.assertIn("$.mode", blob)
        self.assertIn("additional property 'extra'", blob)
        value, errors = check_answer('{"a": 1}', {"type": "object"})
        self.assertEqual(value, {"a": 1})
        self.assertEqual(errors, [])
        _value, errors = check_answer("not json", {"type": "object"})
        self.assertIn("not valid JSON", errors[0])

    def test_delegate_output_schema_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            answers = iter(["not json",
                            '{"answer": "yes", "confidence": 0.9}'])

            def handler(messages, tools):
                if is_child(messages):
                    return turn(next(answers))
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call(
                    "d", "delegate", objective="Answer as JSON",
                    profile="explore",
                    output_schema={
                        "type": "object",
                        "properties": {
                            "answer": {"type": "string"},
                            "confidence": {"type": "number"}},
                        "required": ["answer", "confidence"],
                        "additionalProperties": False})])

            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler))
            result = runtime.run()
            data = tool_results(result["messages"])[0]["data"]
            self.assertEqual(data["status"], "finished")
            self.assertEqual(data["output"],
                             {"answer": "yes", "confidence": 0.9})


class CodeRpcTests(unittest.TestCase):
    def test_rpc_read_grep_intermediate_stays_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            approvals = []

            def approve(key, cwd, risk, reasons):
                approvals.append(key)
                return True

            script = (
                "found = tools.grep(pattern='MARKER')\n"
                "data = tools.read(path='a.txt')\n"
                "print('matches computed in script')\n"
                "result = {'ok': data['ok']}\n")

            def handler(messages, tools):
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call("c", "code", script=script)])

            runtime, ws_dir, _data = make_runtime(
                tmp, HandlerProvider(handler),
                approval_callback=approve, auto_medium=False)
            write(os.path.join(ws_dir, "a.txt"), "MARKER-CONTENT\n")
            result = runtime.run()
            content = tool_results(result["messages"])[0]
            self.assertTrue(content["ok"], content)
            self.assertEqual(content["data"]["rpc_calls"], 2)
            self.assertIn("matches computed",
                          content["data"]["stdout"])
            self.assertNotIn("MARKER-CONTENT", json.dumps(content))
            self.assertEqual(len(approvals), 1)
            self.assertIn("code sha256:", approvals[0])

    def test_rpc_write_passes_approval_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            approvals = []

            def approve(key, cwd, risk, reasons):
                approvals.append(key)
                return True

            script = ("r = tools.write(path='rpc.txt', "
                      "content='via rpc\\n')\n"
                      "result = r['ok']\n")

            def handler(messages, tools):
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call("c", "code", script=script)])

            runtime, ws_dir, _data = make_runtime(
                tmp, HandlerProvider(handler),
                approval_callback=approve, auto_medium=False)
            result = runtime.run()
            content = tool_results(result["messages"])[0]
            self.assertTrue(content["ok"], content)
            self.assertTrue(os.path.exists(
                os.path.join(ws_dir, "rpc.txt")))
            self.assertEqual(len(approvals), 2)  # code, then write
            self.assertIn("rpc.txt", approvals[1])

    def test_code_blocked_in_plan_mode_and_by_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call("c", "code",
                                      script="print(1)")])

            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler),
                config_overrides={"permission_mode": "plan"})
            result = runtime.run()
            content = tool_results(result["messages"])[0]
            self.assertFalse(content["ok"])
            self.assertIn("plan mode", content["error"])

        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler),
                rules=PermissionRules(deny=["Code"]))
            result = runtime.run()
            content = tool_results(result["messages"])[0]
            self.assertFalse(content["ok"])
            self.assertIn("permission rule denied", content["error"])

    def test_rpc_rejects_non_rpc_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = ("r = tools._call('delegate', "
                      "{'objective': 'x'})\n"
                      "result = r['error']\n")

            def handler(messages, tools):
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call("c", "code", script=script)])

            runtime, _ws, _data = make_runtime(
                tmp, HandlerProvider(handler))
            result = runtime.run()
            content = tool_results(result["messages"])[0]
            self.assertIn("not available over RPC",
                          content["data"]["result"])


def run_cli(argv, timeout=60):
    env = dict(os.environ,
               PYTHONPATH=os.path.join(REPO, "src"))
    return subprocess.run(
        [sys.executable, "-m", "styx_harness.cli"] + argv,
        capture_output=True, text=True, timeout=timeout, cwd=REPO,
        env=env)


class CliStage3Tests(unittest.TestCase):
    def test_cli_delegate_json_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            data = os.path.join(tmp, "data")
            os.makedirs(ws)
            write(os.path.join(ws, "notes.txt"), "hello notes\n")
            script = [
                {"text": "", "tool_calls": [{
                    "id": "d1", "name": "delegate",
                    "arguments": {"objective": "Read notes.txt",
                                  "profile": "explore"}}]},
                {"text": "", "tool_calls": [{
                    "id": "r1", "name": "read",
                    "arguments": {"path": "notes.txt"}}]},
                {"text": "notes say hello"},
                {"text": "Parent final answer."},
            ]
            script_path = os.path.join(tmp, "script.json")
            write(script_path, json.dumps(script))
            result = run_cli([
                "run", "--task", "Delegate reading notes",
                "--workspace", ws, "--data-dir", data,
                "--provider", "mock", "--mock-script", script_path,
                "--output-format", "json"])
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            envelope = json.loads(result.stdout)
            self.assertEqual(envelope["status"], "finished")
            self.assertEqual(envelope["result"],
                             "Parent final answer.")
            self.assertTrue(envelope["session_id"])
            self.assertEqual(envelope["tools_used"].get("delegate"), 1)

    def test_cli_schema_valid_repair_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            data = os.path.join(tmp, "data")
            os.makedirs(ws)
            schema_path = os.path.join(tmp, "schema.json")
            write(schema_path, json.dumps({
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False}))
            base = ["run", "--task", "Answer", "--workspace", ws,
                    "--data-dir", data, "--provider", "mock",
                    "--output-format", "json",
                    "--output-schema", schema_path]
            script_path = os.path.join(tmp, "script.json")
            write(script_path, json.dumps([
                {"text": "not json"},
                {"text": '{"answer": "repaired"}'}]))
            result = run_cli(base + ["--mock-script", script_path])
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            envelope = json.loads(result.stdout)
            self.assertEqual(envelope["result"],
                             {"answer": "repaired"})
            self.assertEqual(envelope["schema_repairs"], 1)
            self.assertTrue(envelope["schema_valid"])

            write(script_path, json.dumps([
                {"text": "no"}, {"text": "still no"},
                {"text": "never"}]))
            result = run_cli(base + ["--mock-script", script_path])
            self.assertEqual(result.returncode, 3,
                             result.stdout + result.stderr)
            envelope = json.loads(result.stdout)
            self.assertEqual(envelope["status"], "schema_invalid")
            self.assertFalse(envelope["schema_valid"])
            self.assertTrue(envelope["schema_errors"])

    def test_cli_agents_trust_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            data = os.path.join(tmp, "data")
            write(os.path.join(ws, ".styx", "agents", "custom.md"),
                  "---\nname: custom-agent\n"
                  "description: Project custom agent\n"
                  "tools: read\n---\nBe custom.\n")
            result = run_cli(["agents", "list", "--workspace", ws,
                              "--data-dir", data])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("explore", result.stdout)
            self.assertIn("compaction", result.stdout)
            self.assertIn("hidden", result.stdout)
            self.assertNotIn("custom-agent", result.stdout)
            result = run_cli(["agents", "list", "--workspace", ws,
                              "--data-dir", data,
                              "--trust-workspace"])
            self.assertIn("custom-agent", result.stdout)
            result = run_cli(["agents", "show", "explore",
                              "--workspace", ws, "--data-dir", data])
            self.assertIn("tools: read, glob, grep", result.stdout)

    def test_cli_background_lifecycle_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            data = os.path.join(tmp, "data")
            os.makedirs(ws)
            script_path = os.path.join(tmp, "script.json")
            write(script_path, json.dumps(
                [{"text": "Background task done."}]))
            result = run_cli([
                "background", "start", "--task", "Say done",
                "--workspace", ws, "--data-dir", data,
                "--provider", "mock", "--mock-script", script_path])
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            background_id = result.stdout.split()[2]
            status = None
            for _ in range(100):
                check = run_cli(["background", "status",
                                 background_id, "--workspace", ws,
                                 "--data-dir", data])
                status = json.loads(check.stdout)
                if status["status"] in ("completed", "failed"):
                    break
                time.sleep(0.2)
            self.assertEqual(status["status"], "completed", status)
            self.assertEqual(status["exit_code"], 0)
            output = run_cli(["background", "output", background_id,
                              "--workspace", ws, "--data-dir", data])
            self.assertIn("Background task done.", output.stdout)
            listing = run_cli(["background", "list",
                               "--workspace", ws, "--data-dir", data])
            self.assertIn(background_id, listing.stdout)
            # Completion recorded as an event.
            from styx_harness.events.store import EventStore

            store = EventStore(os.path.join(data, "events.sqlite3"))
            types = [e["type"] for e in
                     store.list_events(background_id)]
            self.assertIn("background_finished", types)

            # Cancel a long-running background session.
            write(script_path, json.dumps([
                {"type": "terminal", "command": "sleep 30"},
                {"type": "finish", "summary": "slept"}]))
            result = run_cli([
                "background", "start", "--task", "Sleep",
                "--workspace", ws, "--data-dir", data,
                "--provider", "mock", "--mock-script", script_path,
                "--auto-approve-medium"])
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            sleep_id = result.stdout.split()[2]
            time.sleep(1.0)
            cancelled = run_cli(["background", "cancel", sleep_id,
                                 "--workspace", ws,
                                 "--data-dir", data])
            self.assertEqual(cancelled.returncode, 0,
                             cancelled.stdout + cancelled.stderr)
            check = run_cli(["background", "status", sleep_id,
                             "--workspace", ws, "--data-dir", data])
            self.assertEqual(json.loads(check.stdout)["status"],
                             "cancelled")

    def test_background_stall_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            from styx_harness.background import (
                refresh_status, save_state)

            heartbeat = os.path.join(tmp, "hb")
            write(heartbeat, "old")
            old = time.time() - 1000
            os.utime(heartbeat, (old, old))
            state = {"id": "abc123", "status": "running",
                     "pid": os.getpid(), "heartbeat_path": heartbeat,
                     "task": "stalled job"}
            save_state(tmp, state)
            view = refresh_status(tmp, state, stall_seconds=60)
            self.assertEqual(view["status"], "stalled")
            view = refresh_status(
                tmp, dict(state, pid=999999), stall_seconds=60)
            self.assertEqual(view["status"], "failed")


if __name__ == "__main__":
    unittest.main()
