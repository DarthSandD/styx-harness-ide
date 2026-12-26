"""Stage 65 fan-out aggregate spend ceiling tests.

Acceptance: parallel and sequential children share one aggregate
token/cost ceiling instead of each getting the full parent cap;
an explicit envelope ask reserves headroom siblings can see; an
exhausted ceiling blocks a child before it starts; nested
children debit the same ledger; the ceiling keys are operator
configuration, blocked from untrusted workspace settings. All
providers are scripted; no network, no keys.
"""
import copy
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.config import StyxConfig
from styx_harness.delegation import FanoutBudget
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sessions.manager import SessionManager
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager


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
        self.lock = threading.Lock()

    def complete(self, messages, tools=None, on_text_delta=None):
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


def make_runtime(tmp, provider, config_overrides=None):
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
                                auto_approve_medium=True)
    policy = PolicyEngine(workspace.root, approvals)
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage 65 parent task")
    return AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session)


class FanoutBudgetUnitTests(unittest.TestCase):
    def test_explicit_ask_reserves_and_settle_releases(self):
        ledger = FanoutBudget(max_tokens=100)
        first = ledger.reserve(60, 0.0)
        self.assertEqual(first["tokens"], 60)
        second = ledger.reserve(60, 0.0)
        self.assertEqual(second["tokens"], 40)
        third = ledger.reserve(10, 0.0)
        self.assertIn("exhausted", third["reason"])
        ledger.settle(first["id"])
        fourth = ledger.reserve(10, 0.0)
        self.assertEqual(fourth["tokens"], 10)
        self.assertEqual(fourth["reason"], "")

    def test_spend_draws_reservation_down_no_double_count(self):
        # Child reserves 60 and spends 60: a sibling asking 40
        # must still fit, not see 120 spent-or-reserved.
        ledger = FanoutBudget(max_tokens=100)
        first = ledger.reserve(60, 0.0)
        ledger.debit((first["id"],), 60, None, False)
        sibling = ledger.reserve(40, 0.0)
        self.assertEqual(sibling["reason"], "")
        self.assertEqual(sibling["tokens"], 40)

    def test_nested_child_draws_parent_headroom(self):
        ledger = FanoutBudget(max_tokens=100)
        outer = ledger.reserve(100, 0.0)
        ledger.debit((outer["id"],), 10, None, False)
        inner = ledger.reserve(10, 0.0, parent_id=outer["id"])
        self.assertEqual(inner["reason"], "")
        self.assertEqual(inner["tokens"], 10)
        ledger.debit((outer["id"], inner["id"]), 10, None, False)
        snap = ledger.snapshot()
        self.assertEqual(snap["spent_tokens"], 20)
        self.assertEqual(snap["remaining_tokens"], 0)

    def test_double_settle_cannot_steal_sibling(self):
        ledger = FanoutBudget(max_tokens=100)
        first = ledger.reserve(60, 0.0)
        second = ledger.reserve(40, 0.0)
        ledger.settle(first["id"])
        ledger.settle(first["id"])
        self.assertEqual(
            ledger.snapshot()["reserved_tokens"], 40)
        ledger.settle(second["id"])
        self.assertEqual(ledger.snapshot()["reserved_tokens"], 0)

    def test_no_ask_grants_remaining_without_reserving(self):
        ledger = FanoutBudget(max_tokens=100)
        grant = ledger.reserve(0, 0.0)
        self.assertEqual(grant["tokens"], 100)
        self.assertEqual(ledger.snapshot()["reserved_tokens"], 0)
        sibling = ledger.reserve(0, 0.0)
        self.assertEqual(sibling["tokens"], 100)
        ledger.debit((grant["id"],), 70, None, False)
        later = ledger.reserve(0, 0.0)
        self.assertEqual(later["tokens"], 30)

    def test_parent_limit_clamps_grant(self):
        ledger = FanoutBudget(max_tokens=1000)
        grant = ledger.reserve(0, 0.0, limit_tokens=25)
        self.assertEqual(grant["tokens"], 25)
        self.assertEqual(ledger.snapshot()["reserved_tokens"], 0)

    def test_debit_and_exceeded_and_snapshot(self):
        ledger = FanoutBudget(max_tokens=50, max_cost_usd=1.0)
        self.assertEqual(ledger.exceeded(), "")
        ledger.debit((), 60, 0.25, True)
        self.assertIn("token ceiling exceeded", ledger.exceeded())
        snap = ledger.snapshot()
        self.assertEqual(snap["spent_tokens"], 60)
        self.assertEqual(snap["spent_cost_usd"], 0.25)
        self.assertEqual(snap["remaining_tokens"], 0)

    def test_unlimited_never_binds(self):
        ledger = FanoutBudget()
        grant = ledger.reserve(0, 0.0)
        self.assertEqual(grant["tokens"], 0)
        self.assertEqual(grant["reason"], "")
        ledger.debit((), 10 ** 9, 10 ** 6, True)
        self.assertEqual(ledger.exceeded(), "")

    def test_cost_ceiling_blocks_when_exhausted(self):
        ledger = FanoutBudget(max_cost_usd=0.50)
        ledger.debit((), 10, 0.50, True)
        grant = ledger.reserve(0, 0.0)
        self.assertIn("cost ceiling exhausted", grant["reason"])


class FanoutRuntimeTests(unittest.TestCase):
    def test_sequential_children_share_ceiling(self):
        # Ceiling 100. Child one spends 60 in one turn and
        # finishes; child two is granted only the remaining 40
        # and stops when its own spend crosses that grant;
        # child three never starts.
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    objective = objective_of(messages)
                    if objective == "first":
                        return turn("first done", tokens=60)
                    return turn("", [call("r", "read", path="a.txt")],
                                tokens=60)
                results = tool_results(messages)
                if len(results) >= 3:
                    return turn("Parent done.")
                objectives = ["first", "second", "third"]
                index = len(results)
                return turn("", [call(
                    "d%d" % index, "delegate",
                    objective=objectives[index], profile="explore")])

            runtime = make_runtime(
                tmp, HandlerProvider(handler),
                {"fanout_max_total_tokens": 100})
            with open(os.path.join(tmp, "ws", "a.txt"), "w") as handle:
                handle.write("hello\n")
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertEqual(contents[0]["data"]["status"], "finished")
            self.assertEqual(
                contents[0]["data"]["budget_granted"]["tokens"], 100)
            self.assertEqual(
                contents[1]["data"]["budget_granted"]["tokens"], 40)
            self.assertEqual(contents[1]["data"]["status"], "stopped")
            self.assertFalse(contents[2]["ok"])
            self.assertIn("ceiling exhausted", contents[2]["error"])
            snap = runtime.fanout_snapshot()
            self.assertEqual(snap["spent_tokens"], 120)
            self.assertEqual(snap["reserved_tokens"], 0)

    def test_parallel_children_stop_on_aggregate(self):
        # Three parallel children, ceiling 100, each turn costs
        # 60 and loops on a read. No child may run away: the
        # aggregate crosses the ceiling and every child stops,
        # bounded by the turns already in flight.
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    return turn("", [call("r", "read", path="a.txt")],
                                tokens=60)
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [
                    call("d%d" % i, "delegate",
                         objective="job-%d" % i, profile="explore")
                    for i in range(3)])

            runtime = make_runtime(
                tmp, HandlerProvider(handler),
                {"fanout_max_total_tokens": 100})
            with open(os.path.join(tmp, "ws", "a.txt"), "w") as handle:
                handle.write("hello\n")
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertEqual(len(contents), 3)
            for content in contents:
                self.assertEqual(content["data"]["status"], "stopped")
            snap = runtime.fanout_snapshot()
            # At most one 60-token turn per child past the
            # crossing; never an unbounded fan-out.
            self.assertGreater(snap["spent_tokens"], 100)
            self.assertLessEqual(snap["spent_tokens"], 100 + 3 * 60)

    def test_parent_budget_bounds_aggregate_by_default(self):
        # No fan-out setting: the session token budget is the
        # aggregate ceiling for children.
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    return turn("child done", tokens=60)
                results = tool_results(messages)
                if len(results) >= 2:
                    return turn("Parent done.")
                return turn("", [call(
                    "d%d" % len(results), "delegate",
                    objective="job", profile="explore")],
                    tokens=10)

            runtime = make_runtime(
                tmp, HandlerProvider(handler),
                {"max_total_tokens": 100})
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertEqual(contents[0]["data"]["status"], "finished")
            # Parent turns 10 + 10 and child 60 = 80 of 100; the
            # second child is granted only the remaining 20, not
            # another 100.
            self.assertEqual(
                contents[1]["data"]["budget_granted"]["tokens"], 20)

    def test_nested_children_debit_same_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    objective = objective_of(messages)
                    if objective == "outer":
                        if tool_results(messages):
                            return turn("outer done", tokens=10)
                        return turn("", [call(
                            "g", "delegate", objective="inner",
                            profile="explore")], tokens=10)
                    return turn("inner done", tokens=30)
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call(
                    "d", "delegate", objective="outer",
                    profile="general")])

            runtime = make_runtime(
                tmp, HandlerProvider(handler),
                {"fanout_max_total_tokens": 1000})
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertEqual(contents[0]["data"]["status"], "finished")
            snap = runtime.fanout_snapshot()
            # Outer turns 10 + 10, inner 30: counted once each.
            self.assertEqual(snap["spent_tokens"], 50)

    def test_untrusted_workspace_cannot_set_ceilings(self):
        from styx_harness.settings import UNTRUSTED_BLOCKED_KEYS
        for key in ("fanout_max_total_tokens", "fanout_max_cost_usd",
                    "max_total_tokens", "max_cost_usd",
                    "max_tool_calls", "input_cost_per_million"):
            self.assertIn(key, UNTRUSTED_BLOCKED_KEYS)

    def test_explicit_ask_siblings_and_nested_spawn(self):
        # Outer child asks 100 of a 100 ceiling and spawns an
        # inner child: the inner grant draws from the outer
        # headroom instead of being refused as exhausted.
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    objective = objective_of(messages)
                    if objective == "outer":
                        if tool_results(messages):
                            return turn("outer done", tokens=10)
                        return turn("", [call(
                            "g", "delegate", objective="inner",
                            profile="explore",
                            budget={"tokens": 30})], tokens=10)
                    return turn("inner done", tokens=30)
                if tool_results(messages):
                    return turn("Parent done.")
                return turn("", [call(
                    "d", "delegate", objective="outer",
                    profile="general", budget={"tokens": 100})])

            runtime = make_runtime(
                tmp, HandlerProvider(handler),
                {"fanout_max_total_tokens": 100})
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertEqual(contents[0]["data"]["status"], "finished")
            self.assertEqual(
                runtime.fanout_snapshot()["spent_tokens"], 50)

    def test_cost_ceiling_with_price_table(self):
        # Price table: 1M input tokens = USD 1000, so a 60-token
        # child turn (55 input + 5 output at same rate) costs
        # USD 0.06 against a USD 0.10 fan-out ceiling; the next
        # child is granted only the remaining USD 0.04 and stops.
        with tempfile.TemporaryDirectory() as tmp:
            def handler(messages, tools):
                if is_child(messages):
                    return turn("", [call("r", "read", path="a.txt")],
                                tokens=60)
                results = tool_results(messages)
                if len(results) >= 2:
                    return turn("Parent done.")
                return turn("", [call(
                    "d%d" % len(results), "delegate",
                    objective="job", profile="explore")])

            runtime = make_runtime(
                tmp, HandlerProvider(handler),
                {"fanout_max_cost_usd": 0.10,
                 "input_cost_per_million_usd": 1000.0,
                 "output_cost_per_million_usd": 1000.0})
            with open(os.path.join(tmp, "ws", "a.txt"), "w") as handle:
                handle.write("hello\n")
            result = runtime.run()
            contents = tool_results(result["messages"])
            self.assertEqual(contents[0]["data"]["status"], "stopped")
            snap = runtime.fanout_snapshot()
            self.assertTrue(snap["cost_known"])
            self.assertGreater(snap["spent_cost_usd"], 0.10)

    def test_untrusted_nested_sections_stripped(self):
        from styx_harness.settings import load_settings
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".styx"))
            with open(os.path.join(ws, ".styx", "settings.json"),
                      "w") as handle:
                json.dump({
                    "provider": {"fanout_max_total_tokens": 999999,
                                 "name": "fake"},
                    "limits": {"max_cost_usd": 0,
                               "max_iterations": 7},
                    "input_cost_per_million": 0.000001,
                }, handle)
            loaded = load_settings(ws, styx_home=os.path.join(tmp, "home"))
            self.assertNotIn("fanout_max_total_tokens",
                             loaded.values.get("provider", {}))
            self.assertEqual(loaded.values["provider"]["name"], "fake")
            self.assertNotIn("max_cost_usd",
                             loaded.values.get("limits", {}))
            self.assertEqual(loaded.values["limits"]["max_iterations"], 7)
            self.assertNotIn("input_cost_per_million", loaded.values)

    def test_negative_ceiling_does_not_disable_parent_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(
                tmp, HandlerProvider(lambda m, t: turn("done")),
                {"fanout_max_total_tokens": -5,
                 "max_total_tokens": 100})
            self.assertEqual(
                runtime.fanout_snapshot()["max_tokens"], 100)

    def test_config_env_and_settings_keys(self):
        config = StyxConfig()
        self.assertEqual(config.fanout_max_total_tokens, 0)
        self.assertEqual(config.fanout_max_cost_usd, 0.0)
        from styx_harness.config import apply_config_dict
        apply_config_dict(config, {"fanout_max_total_tokens": 5000,
                                   "fanout_max_cost_usd": 2.5})
        self.assertEqual(config.fanout_max_total_tokens, 5000)
        self.assertEqual(config.fanout_max_cost_usd, 2.5)


if __name__ == "__main__":
    unittest.main()
