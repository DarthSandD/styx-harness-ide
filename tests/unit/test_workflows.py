"""Stage 35 dynamic workflows.

Covers the contract: AST-allowlisted restricted scripts (no
imports, dunder/private access, eval/open, format traversal),
agent/parallel/pipeline/phase/log/tool primitives through the
runtime delegate gates, exact approval bound to the script hash,
hook/rule/plan gates, persisted run records, resume reusing
completed agent steps, caps and timeout, and the styx workflow
CLI plus /workflows slash surface.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.delegation import NEVER_INHERITED
from styx_harness.hooks import HookRunner
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.policy.rules import PermissionRules
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workflows import (
    WorkflowRunner, WorkflowStore, validate_script)
from styx_harness.workspace.manager import WorkspaceManager

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

SCRIPT = '''
meta = {"name": "audit-two", "description": "check two areas",
        "phases": ["Scan", "Verify"]}
phase("Scan")
log("starting " + args["target"])
found = parallel([
    {"objective": "scan parser", "profile": "explore",
     "label": "scan-parser"},
    {"objective": "scan cli", "profile": "explore",
     "label": "scan-cli"},
])
phase("Verify")
checked = pipeline(
    [r["summary"] for r in found],
    [{"objective": "verify {item}", "profile": "explore"}])
result = {"found": [r["summary"] for r in found],
          "checked": [r["summary"] for r in checked]}
'''


def turn(text="", calls=None):
    return AssistantTurn(text=text, tool_calls=list(calls or []),
                         usage=Usage(),
                         finish_reason="tool_calls" if calls else "stop",
                         model="fake-native")


class WorkflowProvider:
    """Root asks for the workflow once; children echo objectives."""

    name = "fake_native"

    def __init__(self, script=SCRIPT, action="run", run_id=""):
        self.script = script
        self.action = action
        self.run_id = run_id
        self.root_calls = 0
        self.child_objectives = []
        self.seen_tools = []
        self._lock = threading.Lock()

    def complete(self, messages, tools=None, on_text_delta=None):
        names = [t["function"]["name"] for t in (tools or [])]
        with self._lock:
            if "workflow" in names:
                self.seen_tools = names
                self.root_calls += 1
                if self.root_calls == 1:
                    args = {"action": self.action,
                            "script": self.script,
                            "args": {"target": "repo"}}
                    if self.run_id:
                        args["run_id"] = self.run_id
                    return turn(calls=[ToolCall(
                        id="w1", name="workflow", arguments=args)])
                return turn("workflow done")
            objective = ""
            for message in reversed(messages):
                if message.get("role") == "user":
                    objective = str(message.get("content") or "")
                    break
            first = objective.splitlines()[0] if objective else ""
            objective = first.replace("Objective: ", "", 1)
            self.child_objectives.append(objective)
            return turn("did: " + objective)


def make_runtime(tmp, provider, mode="ask", rules=None, hooks=None,
                 approve=True):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake_native", model="fake-native",
                        permission_mode=mode)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5.0)
    policy = PolicyEngine(workspace.root, ApprovalManager(
        auto_approve_low=True, auto_approve_medium=False,
        auto_approve_high=False))
    sessions = SessionManager(data_dir)
    session = sessions.new_session("workflow test")
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session,
        rules=rules, hooks=hooks)
    if approve:
        runtime.approval_callback = lambda *a, **k: True
    return runtime, data_dir


class ValidateTests(unittest.TestCase):
    def test_meta_and_grammar_accepted(self):
        meta = validate_script(SCRIPT)
        self.assertEqual(meta["name"], "audit-two")
        self.assertEqual(meta["phases"], ["Scan", "Verify"])
        self.assertEqual(len(meta["script_sha256"]), 64)

    def test_escapes_rejected(self):
        bad = [
            "import os\nresult = os.environ",
            "result = open('/etc/passwd').read()",
            "result = ().__class__.__base__",
            "result = '{0.__class__}'.format(1)",
            "x = eval('1+1')",
            "class Evil:\n    pass",
            "result = agent.__globals__",
            "def f():\n    return globals()\nresult = f()",
            "result = [x for x in ().__class__.__subclasses__()]",
        ]
        for script in bad:
            with self.assertRaises(ValueError, msg=script):
                validate_script(script)


class RunnerTests(unittest.TestCase):
    def _runner(self, tmp, max_agents=32):
        calls = []

        def execute_agent(spec):
            calls.append(spec["objective"])
            return {"ok": True,
                    "data": {"status": "finished",
                             "summary": "did: " + spec["objective"],
                             "profile": spec.get("profile", "general"),
                             "child_session_id": "child-%d" % len(calls)},
                    "error": ""}

        def execute_tool(name, args):
            return {"ok": True, "data": {"name": name}, "error": ""}

        store = WorkflowStore(tmp)
        return WorkflowRunner(store, execute_agent, execute_tool,
                              max_agents=max_agents), store, calls

    def test_parallel_pipeline_phases_and_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, calls = self._runner(tmp)
            record = runner.run(SCRIPT, args={"target": "repo"})
            self.assertEqual(record["status"], "completed",
                             record["error"])
            self.assertEqual(record["result"]["found"],
                             ["did: scan parser", "did: scan cli"])
            self.assertEqual(
                record["result"]["checked"],
                ["did: verify did: scan parser",
                 "did: verify did: scan cli"])
            self.assertEqual([p["title"] for p in record["phases"]],
                             ["Scan", "Verify"])
            self.assertEqual(len(record["steps"]), 4)
            listed = store.list()
            self.assertEqual(listed[0]["agents_ok"], 4)
            self.assertNotIn("script", listed[0])

    def test_resume_reuses_completed_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, store, calls = self._runner(tmp)
            first = runner.run(SCRIPT, args={"target": "repo"})
            self.assertEqual(len(calls), 4)
            runner2, _store, calls2 = self._runner(tmp)
            second = runner2.run(SCRIPT, args={"target": "repo"},
                                 resumed_from=first["id"])
            self.assertEqual(second["status"], "completed")
            self.assertEqual(calls2, [])  # nothing re-spent
            self.assertTrue(all(s["cached"]
                                for s in second["steps"]))
            self.assertEqual(second["result"], first["result"])

    def test_agent_cap_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store, _calls = self._runner(tmp, max_agents=1)
            record = runner.run(
                'a = agent("one")\nb = agent("two")\n'
                'result = [a["ok"], b["ok"], b["error"]]')
            self.assertEqual(record["result"][:2], [True, False])
            self.assertIn("cap", record["result"][2])
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store, _calls = self._runner(tmp)
            record = runner.run("while True:\n    pass",
                                timeout_seconds=1.0)
            self.assertEqual(record["status"], "failed")
            self.assertIn("timed out", record["error"])

    def test_tool_primitive_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, _store, _calls = self._runner(tmp)
            record = runner.run(
                'ok = tool("read", path="x.txt")\n'
                'bad = tool("bash", command="ls")\n'
                'result = [ok["ok"], bad["ok"], bad["error"]]')
            self.assertEqual(record["result"][:2], [True, False])
            self.assertIn("read-only", record["result"][2])


class RuntimeTests(unittest.TestCase):
    def test_workflow_tool_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = WorkflowProvider()
            runtime, data_dir = make_runtime(tmp, provider)
            result = runtime.run("audit two areas")
            self.assertEqual(result["status"], "finished")
            self.assertIn("workflow", provider.seen_tools)
            self.assertIn("workflow", NEVER_INHERITED)
            runs = WorkflowStore(data_dir).list()
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["status"], "completed")
            self.assertEqual(runs[0]["agents"], 4)
            self.assertEqual(sorted(provider.child_objectives), [
                "scan cli", "scan parser",
                "verify did: scan cli", "verify did: scan parser"])

    def test_exact_approval_required_without_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = WorkflowProvider()
            runtime, data_dir = make_runtime(tmp, provider,
                                             approve=False)
            runtime.run("audit")
            self.assertEqual(WorkflowStore(data_dir).list(), [])
            self.assertEqual(provider.child_objectives, [])

    def test_plan_mode_blocks_run_but_not_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = WorkflowProvider()
            runtime, data_dir = make_runtime(tmp, provider,
                                             mode="plan")
            runtime.run("plan it")
            self.assertEqual(WorkflowStore(data_dir).list(), [])
            normalized, outcome = runtime._execute_workflow({
                "id": "v1", "name": "workflow",
                "arguments": {"action": "validate",
                              "script": SCRIPT}})
            self.assertEqual(outcome, "ok")
            self.assertTrue(normalized["data"]["valid"])

    def test_hook_and_rule_deny(self):
        with tempfile.TemporaryDirectory() as tmp:
            hooks = HookRunner()
            hooks.add_callable(
                "PreToolUse", "workflow",
                lambda p: {"decision": "deny",
                           "reason": "no workflows today"})
            provider = WorkflowProvider()
            runtime, data_dir = make_runtime(tmp, provider,
                                             hooks=hooks)
            runtime.run("audit")
            self.assertEqual(WorkflowStore(data_dir).list(), [])
        with tempfile.TemporaryDirectory() as tmp:
            from styx_harness.workflows import script_hash
            rules = PermissionRules(
                deny=["Workflow(%s)" % script_hash(SCRIPT)])
            provider = WorkflowProvider()
            runtime, data_dir = make_runtime(tmp, provider,
                                             rules=rules)
            runtime.run("audit")
            self.assertEqual(WorkflowStore(data_dir).list(), [])


class CliTests(unittest.TestCase):
    def test_styx_workflow_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            script_path = os.path.join(tmp, "audit.py")
            with open(script_path, "w", encoding="utf-8") as handle:
                handle.write(SCRIPT)
            mock_path = os.path.join(tmp, "mock.json")
            with open(mock_path, "w", encoding="utf-8") as handle:
                json.dump([{"text": "child summary"}], handle)
            env = dict(os.environ,
                       PYTHONPATH=os.path.join(REPO, "src"),
                       STYX_DATA_DIR=os.path.join(tmp, "data"),
                       STYX_WORKSPACE=ws)

            def run(*argv):
                return subprocess.run(
                    [sys.executable, "-m", "styx_harness.cli", *argv],
                    capture_output=True, text=True, env=env, cwd=tmp,
                    timeout=120)

            validated = run("workflow", "validate", script_path)
            self.assertEqual(validated.returncode, 0, validated.stderr)
            self.assertIn("valid workflow audit-two", validated.stdout)
            bad_path = os.path.join(tmp, "bad.py")
            with open(bad_path, "w", encoding="utf-8") as handle:
                handle.write("import os\n")
            rejected = run("workflow", "validate", bad_path)
            self.assertEqual(rejected.returncode, 1)
            ran = run("workflow", "run", script_path,
                      "--provider", "mock", "--mock-script", mock_path,
                      "--args", '{"target": "repo"}')
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertIn("phase: Scan", ran.stdout)
            self.assertIn("[completed] audit-two", ran.stdout)
            listed = run("workflow", "list")
            self.assertIn("audit-two", listed.stdout)
            run_id = listed.stdout.split()[0]
            shown = run("workflow", "show", run_id)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertNotIn('"script":', shown.stdout)
            resumed = run("workflow", "resume", run_id,
                          "--provider", "mock",
                          "--mock-script", mock_path)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            self.assertIn("cached=4", resumed.stdout)


if __name__ == "__main__":
    unittest.main()
