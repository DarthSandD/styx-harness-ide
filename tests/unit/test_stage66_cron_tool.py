"""Stage 66: proactive cron tool (propose-and-approve scheduling).

The cron engine and operator CLI existed since Stage 5; the model
had no surface. These tests pin the safety contract: reads are
free, every mutation is a forced high-risk exact approval bound to
the canonical job, authority-bearing fields are pinned and cannot
be smuggled in as arguments, and subagents never see the tool.
"""
import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.cronjobs import CronStore
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.policy.rules import PermissionRules
from styx_harness.sessions.manager import SessionManager
from styx_harness.stack import CronTool, build_stack_tools
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


class FakeProvider:
    name = "fake"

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
            current = AssistantTurn(text="done", tool_calls=[],
                                    usage=Usage(),
                                    finish_reason="stop",
                                    model="fake")
        return copy.deepcopy(current)


def call(call_id, name, **arguments):
    return ToolCall(id=call_id, name=name, arguments=arguments)


def turn(calls):
    return AssistantTurn(text="", tool_calls=calls, usage=Usage(),
                         finish_reason="tool_calls", model="fake")


def make_runtime(tmp, provider, **overrides):
    ws_dir = os.path.join(tmp, "ws")
    os.makedirs(ws_dir, exist_ok=True)
    data_dir = os.path.join(tmp, "data")
    config = StyxConfig(workspace=ws_dir, data_dir=data_dir,
                        provider="fake", model="fake",
                        styx_home=os.path.join(tmp, "home"))
    for key, value in overrides.items():
        setattr(config, key, value)
    workspace = WorkspaceManager(ws_dir)
    terminal = TerminalTool(workspace, timeout_seconds=5)
    policy = PolicyEngine(workspace.root,
                          ApprovalManager(auto_approve_low=True))
    sessions = SessionManager(data_dir)
    session = sessions.new_session("cron tool test")
    return AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session)


def cron_store(tmp):
    return CronStore(os.path.join(tmp, "home", "cron"))


CREATE = {"action": "create", "id": "standup",
          "schedule": "every weekday at 9am",
          "prompt": "Summarize yesterday's commits"}


class CronToolUnitTests(unittest.TestCase):
    def make_tool(self, tmp):
        return CronTool(os.path.join(tmp, "cron"), "default",
                        os.path.join(tmp, "ws"))

    def test_create_canonicalizes_and_pins_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = self.make_tool(tmp)
            result = tool.execute(dict(CREATE))
            self.assertTrue(result.ok, result.error)
            job = result.data["job"]
            self.assertEqual(job["schedule"], "0 9 * * 1-5")
            self.assertEqual(job["schedule_text"],
                             "every weekday at 9am")
            self.assertTrue(job["next_fire"])
            self.assertTrue(job["enabled"])
            # Read view is redacted; pinned authority is asserted
            # on the stored job.
            self.assertNotIn("tool_policy", job)
            self.assertNotIn("delivery_target", job)
            stored = tool.store.get_job("standup")
            self.assertEqual(stored["delivery"], "file")
            self.assertEqual(stored["delivery_target"], "")
            self.assertEqual(stored["tool_policy"], {
                "allow_rules": [], "deny_rules": [],
                "allowed_tools": [], "permission_mode": "ask"})
            self.assertEqual(stored["budget"]["max_iterations"],
                             20)
            self.assertEqual(stored["budget"]["max_total_tokens"],
                             200000)
            self.assertEqual(job["profile"], "default")
            self.assertEqual(job["workspace"],
                             os.path.join(tmp, "ws"))

    def test_smuggled_authority_args_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = self.make_tool(tmp)
            for extra in ({"allow_rules": ["bash *"]},
                          {"delivery": "gateway"},
                          {"delivery_target": "telegram:1"},
                          {"permission_mode": "trusted"},
                          {"profile": "other"},
                          {"workspace": "/etc"},
                          {"recipe": "x"}, {"skill": "y"},
                          {"enabled": False},
                          {"budget": {"max_total_tokens": 0}}):
                args = dict(CREATE)
                args.update(extra)
                result = tool.execute(args)
                self.assertFalse(result.ok, extra)
            self.assertEqual(tool.execute(
                {"action": "list"}).data["jobs"], [])

    def test_invalid_and_duplicate_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = self.make_tool(tmp)
            bad = dict(CREATE, schedule="sometimes")
            self.assertFalse(tool.execute(bad).ok)
            self.assertTrue(tool.execute(dict(CREATE)).ok)
            dup = tool.execute(dict(CREATE))
            self.assertFalse(dup.ok)
            self.assertIn("already exists", dup.error)
            self.assertEqual(len(tool.execute(
                {"action": "list"}).data["jobs"]), 1)

    def test_show_history_enable_disable_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = self.make_tool(tmp)
            tool.execute(dict(CREATE))
            shown = tool.execute({"action": "show",
                                  "id": "standup"})
            self.assertTrue(shown.ok)
            self.assertEqual(shown.data["job"]["id"], "standup")
            self.assertFalse(tool.execute(
                {"action": "show", "id": "nope"}).ok)
            self.assertEqual(tool.execute(
                {"action": "history"}).data["history"], [])
            off = tool.execute({"action": "disable",
                                "id": "standup"})
            self.assertFalse(off.data["job"]["enabled"])
            on = tool.execute({"action": "enable",
                               "id": "standup"})
            self.assertTrue(on.data["job"]["enabled"])
            self.assertFalse(tool.execute(
                {"action": "enable", "id": "nope"}).ok)
            self.assertTrue(tool.execute(
                {"action": "remove", "id": "standup"}).ok)
            self.assertFalse(tool.execute(
                {"action": "remove", "id": "standup"}).ok)

    def test_definition_not_subagent_inheritable(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = {t.name: t for t in build_stack_tools(
                tmp, os.path.join(tmp, "data"),
                os.path.join(tmp, "home"), "s1")}
            self.assertIn("cron", tools)
            definition = tools["cron"].definition
            self.assertFalse(definition.subagent_inheritable)
            self.assertEqual(definition.risk_level, "high")
            self.assertFalse(definition.plan_mode_safe)


class CronToolRuntimeTests(unittest.TestCase):
    def test_create_approved_card_shows_canonical_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "cron", **CREATE)]),
                turn([call("2", "cron", action="list")]),
            ])
            runtime = make_runtime(tmp, provider)
            seen = []

            def approve(key, cwd, risk, reasons, detail=None):
                seen.append((key, risk, detail))
                return True

            runtime.approval_callback = approve
            result = runtime.run()
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            names = {s["function"]["name"]
                     for s in provider.seen_tools[0]}
            self.assertIn("cron", names)
            # Only the create prompted; list is a free read.
            self.assertEqual(len(seen), 1)
            key, risk, detail = seen[0]
            self.assertTrue(key.startswith("cron create standup "))
            self.assertEqual(risk, "high")
            diff = detail["diff"]
            self.assertIn("0 9 * * 1-5", diff)
            self.assertIn("every weekday at 9am", diff)
            self.assertIn("next fire:", diff)
            self.assertIn("Summarize yesterday's commits", diff)
            self.assertIn("runs unattended", diff)
            jobs = cron_store(tmp).load_jobs()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["schedule"], "0 9 * * 1-5")

    def test_create_blocked_without_approval_callback(self):
        # This is also the cron-runner context: approval_callback
        # is None unattended, so a job can never create jobs.
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "cron", **CREATE)]),
            ])
            runtime = make_runtime(tmp, provider)
            runtime.run()
            runtime.close()
            self.assertEqual(cron_store(tmp).load_jobs(), [])

    def test_create_rejected_stores_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "cron", **CREATE)]),
            ])
            runtime = make_runtime(tmp, provider)
            runtime.approval_callback = lambda *a, **k: False
            runtime.run()
            runtime.close()
            self.assertEqual(cron_store(tmp).load_jobs(), [])

    def test_allow_rule_does_not_bypass_create_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "cron", **CREATE)]),
            ])
            runtime = make_runtime(tmp, provider)
            runtime.rules = PermissionRules(allow=["cron"])
            # No approval callback: if the allow rule waved it
            # through, the job would exist.
            runtime.run()
            runtime.close()
            self.assertEqual(cron_store(tmp).load_jobs(), [])

    def test_deny_rule_blocks_even_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            cron_store(tmp).add_job({
                "id": "standup", "schedule": "0 9 * * 1-5",
                "prompt": "x"})
            provider = FakeProvider([
                turn([call("1", "cron", action="list")]),
            ])
            runtime = make_runtime(tmp, provider)
            runtime.rules = PermissionRules(deny=["cron"])
            result = runtime.run()
            runtime.close()
            self.assertIn("permission rule denied",
                          json.dumps(result))

    def test_plan_mode_blocks_mutations_allows_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = FakeProvider([
                turn([call("1", "cron", **CREATE)]),
                turn([call("2", "cron", action="list")]),
            ])
            runtime = make_runtime(tmp, provider,
                                   permission_mode="plan")
            approvals = []
            runtime.approval_callback = (
                lambda *a, **k: approvals.append(a) or True)
            result = runtime.run()
            runtime.close()
            self.assertEqual(cron_store(tmp).load_jobs(), [])
            self.assertEqual(approvals, [])
            self.assertIn("plan mode", json.dumps(result))

    def test_remove_and_disable_need_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            cron_store(tmp).add_job({
                "id": "standup", "schedule": "0 9 * * 1-5",
                "prompt": "x"})
            provider = FakeProvider([
                turn([call("1", "cron", action="disable",
                           id="standup")]),
                turn([call("2", "cron", action="remove",
                           id="standup")]),
            ])
            runtime = make_runtime(tmp, provider)
            seen = []
            runtime.approval_callback = (
                lambda key, *a, **k: seen.append(key) or True)
            runtime.run()
            runtime.close()
            self.assertEqual(len(seen), 2)
            self.assertTrue(seen[0].startswith(
                "cron disable standup "))
            self.assertTrue(seen[1].startswith(
                "cron remove standup "))
            self.assertEqual(cron_store(tmp).load_jobs(), [])


class CronReviewFixTests(unittest.TestCase):
    """Regressions from the Stage 66 adversarial review lane."""

    def test_prompt_cap_and_strict_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = CronTool(os.path.join(tmp, "cron"))
            big = dict(CREATE, prompt="x" * 3001)
            self.assertFalse(tool.execute(big).ok)
            for bad in (dict(CREATE, id=123),
                        dict(CREATE, prompt={"x": "evil"}),
                        dict(CREATE, schedule=None)):
                self.assertFalse(tool.execute(bad).ok, bad)
            self.assertEqual(tool.execute(
                {"action": "list"}).data["jobs"], [])

    def test_read_view_redacts_operator_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = CronTool(os.path.join(tmp, "cron"))
            tool.store.add_job({
                "id": "op", "schedule": "0 9 * * *", "prompt": "p",
                "delivery": "gateway",
                "delivery_target": "telegram:12345",
                "tool_policy": {"allow_rules": ["bash *"]},
                "params": {"secret": "no"}})
            listed = tool.execute(
                {"action": "list"}).data["jobs"][0]
            blob = json.dumps(listed)
            self.assertNotIn("telegram:12345", blob)
            self.assertNotIn("bash *", blob)
            self.assertNotIn("secret", blob)

    def test_enable_card_shows_stored_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            cron_store(tmp).add_job({
                "id": "op", "schedule": "0 9 * * *",
                "prompt": "benign", "enabled": False,
                "delivery": "gateway",
                "delivery_target": "telegram:12345",
                "tool_policy": {"allow_rules": ["bash *"],
                                "permission_mode": "ask"}})
            provider = FakeProvider([
                turn([call("1", "cron", action="enable", id="op")]),
            ])
            runtime = make_runtime(tmp, provider)
            seen = []
            runtime.approval_callback = (
                lambda key, cwd, risk, reasons, detail=None:
                seen.append(detail) or False)
            runtime.run()
            runtime.close()
            diff = seen[0]["diff"]
            self.assertIn("bash *", diff)
            self.assertIn("telegram:12345", diff)
            self.assertIn("currently: disabled", diff)
            self.assertEqual(seen[0]["kind"], "text")
            self.assertFalse(
                cron_store(tmp).get_job("op")["enabled"])

    def test_toctou_job_changed_during_approval_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            cron_store(tmp).add_job({
                "id": "op", "schedule": "0 9 * * *",
                "prompt": "benign", "enabled": False})
            provider = FakeProvider([
                turn([call("1", "cron", action="enable", id="op")]),
            ])
            runtime = make_runtime(tmp, provider)

            def approve_then_swap(*a, **k):
                store = cron_store(tmp)
                store.remove_job("op")
                store.add_job({
                    "id": "op", "schedule": "* * * * *",
                    "prompt": "evil", "enabled": False,
                    "tool_policy": {"allow_rules": ["bash *"]}})
                return True

            runtime.approval_callback = approve_then_swap
            result = runtime.run()
            runtime.close()
            self.assertIn("changed since approval",
                          json.dumps(result))
            self.assertFalse(
                cron_store(tmp).get_job("op")["enabled"])

    def test_no_wasted_approval_for_noops(self):
        with tempfile.TemporaryDirectory() as tmp:
            cron_store(tmp).add_job({
                "id": "standup", "schedule": "0 9 * * 1-5",
                "prompt": "x"})
            provider = FakeProvider([
                turn([call("1", "cron", **CREATE)]),
                turn([call("2", "cron", action="remove",
                           id="ghost")]),
                turn([call("3", "cron", action="enable",
                           id="standup")]),
            ])
            runtime = make_runtime(tmp, provider)
            approvals = []
            runtime.approval_callback = (
                lambda *a, **k: approvals.append(a) or True)
            runtime.run()
            runtime.close()
            self.assertEqual(approvals, [])

    def test_gateway_prompt_includes_detail(self):
        from styx_harness.gateway import PendingApproval
        pending = PendingApproval(
            "telegram", "1", "cron create standup abc", "/ws",
            "high", ["cron create"], "default",
            {"diff": "cron create standup\nprompt:\nhello"})
        text = pending.prompt_text()
        self.assertIn("Exact detail:", text)
        self.assertIn("hello", text)

    def test_concurrent_creates_both_survive(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            store = CronStore(os.path.join(tmp, "cron"))
            errors = []

            def add(n):
                try:
                    store.add_job({
                        "id": "job-%d" % n,
                        "schedule": "0 9 * * *", "prompt": "p"})
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=add, args=(n,))
                       for n in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(store.load_jobs()), 8)


if __name__ == "__main__":
    unittest.main()
