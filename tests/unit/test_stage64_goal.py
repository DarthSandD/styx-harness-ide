"""Stage 64 /goal persistent goal loop tests.

Parsing (control words, ``--`` escape, resume N validation),
state persistence in the session record and resume restore,
budget exhaustion and resume renewal, subgoal management, judge
verdict parsing (fences, aliases, garbage pauses), needs_user
parking and reply resumption, judge failure fail-safe, session
isolation, the status-line indicator, the REPL end to end with a
mock script, and the desktop payload/composer path.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.config import StyxConfig, apply_config_dict
from styx_harness.goal_loop import (
    GoalJudgeError, GoalLoop, GoalTurnFailed, judge_goal,
    normalize_state, parse_goal_command, parse_verdict,
    public_state, render_status, resolve_budget, status_indicator)
from styx_harness.sessions.manager import SessionManager
from styx_harness.settings import UNTRUSTED_BLOCKED_KEYS

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def make_loop(session=None, budget=250):
    session = session if session is not None else {"id": "s1"}
    notes, events = [], []
    loop = GoalLoop(
        session,
        emit=lambda kind, payload: events.append((kind, payload)),
        notify=notes.append)
    return loop, session, notes, events


def verdicts(*items):
    """A judge callable replaying (verdict, reason) pairs."""
    queue = list(items)

    def judge(state, latest):
        kind, reason = queue.pop(0)
        return {"verdict": kind, "reason": reason}

    return judge


def runner(*summaries):
    """A run_turn callable replaying summaries; records tasks."""
    queue = list(summaries)
    tasks = []

    def run_turn(task):
        tasks.append(task)
        return {"status": "finished",
                "summary": queue.pop(0) if queue else "more"}

    run_turn.tasks = tasks
    return run_turn


class ParseTests(unittest.TestCase):
    def test_set_plain_text(self):
        self.assertEqual(parse_goal_command("ship it"),
                         ("set", "ship it"))

    def test_control_words(self):
        self.assertEqual(parse_goal_command("pause"), ("pause", ""))
        self.assertEqual(parse_goal_command("clear"), ("clear", ""))
        self.assertEqual(parse_goal_command("status"), ("status", ""))
        self.assertEqual(parse_goal_command("show"), ("status", ""))
        self.assertEqual(parse_goal_command("subgoals"),
                         ("subgoals", ""))
        self.assertEqual(parse_goal_command(""), ("status", ""))
        self.assertEqual(parse_goal_command("add tests pass"),
                         ("add", "tests pass"))
        self.assertEqual(parse_goal_command("remove 2"),
                         ("remove", 2))
        self.assertEqual(parse_goal_command("remove all"),
                         ("remove", "all"))

    def test_leading_control_word_is_control_not_goal(self):
        # "pause the build" runs pause and rejects the extra text;
        # the escape sets it as goal text instead.
        with self.assertRaises(ValueError):
            parse_goal_command("pause the build")
        self.assertEqual(
            parse_goal_command("-- pause the build"),
            ("set", "pause the build"))
        with self.assertRaises(ValueError):
            parse_goal_command("--")

    def test_resume_validation(self):
        self.assertEqual(parse_goal_command("resume"),
                         ("resume", None))
        self.assertEqual(parse_goal_command("continue 5"),
                         ("resume", 5))
        for bad in ("resume 0", "resume -3", "resume soon",
                    "resume 2.5"):
            with self.assertRaises(ValueError, msg=bad):
                parse_goal_command(bad)

    def test_remove_validation(self):
        for bad in ("remove", "remove 0", "remove first"):
            with self.assertRaises(ValueError, msg=bad):
                parse_goal_command(bad)


class CommandTests(unittest.TestCase):
    def test_set_message_and_kickoff(self):
        loop, session, _notes, events = make_loop()
        message, kickoff = loop.apply("set", "ship it", budget=250)
        self.assertEqual(
            message, "⊙ Goal set (250-turn budget): ship it")
        self.assertIn("ship it", kickoff)
        self.assertEqual(session["goal_loop"]["state"], "active")
        self.assertEqual(events[0][0], "goal.set")

    def test_replace_existing_goal_resets(self):
        loop, session, _n, _e = make_loop()
        loop.apply("set", "old goal")
        loop.apply("add", "old criterion")
        loop.apply("set", "new goal")
        state = loop.state
        self.assertEqual(state["goal"], "new goal")
        self.assertEqual(state["subgoals"], [])
        self.assertEqual(state["turns_used"], 0)

    def test_pause_resume_keeps_count(self):
        loop, _s, _n, _e = make_loop()
        loop.apply("set", "g", budget=10)
        loop.run_after_turn(
            {"summary": "one"}, runner("two"),
            verdicts(("continue", "more"),
                     ("needs_user", "ask me")))
        self.assertEqual(loop.state["turns_used"], 1)
        message, kickoff = loop.apply("pause")
        self.assertIsNone(kickoff)
        self.assertIn("⏸ Goal paused — 1/10 turns used", message)
        message, kickoff = loop.apply("resume", None)
        self.assertEqual(loop.state["turns_used"], 1)
        self.assertEqual(loop.state["budget"], 10)
        self.assertIn("Goal continuation 1/10", kickoff)

    def test_resume_n_fresh_round(self):
        loop, _s, _n, _e = make_loop()
        loop.apply("set", "g", budget=10)
        loop.run_after_turn(
            {"summary": "one"}, runner("two"),
            verdicts(("continue", "more"),
                     ("needs_user", "ask me")))
        loop.apply("resume", 3)
        self.assertEqual(loop.state["turns_used"], 0)
        self.assertEqual(loop.state["budget"], 3)
        self.assertEqual(loop.state["state"], "active")

    def test_clear_and_status(self):
        loop, session, _n, events = make_loop()
        self.assertIn("No goal set", loop.apply("status")[0])
        loop.apply("set", "g")
        loop.apply("add", "tests pass")
        status = loop.apply("status")[0]
        self.assertIn("Goal: g", status)
        self.assertIn("1. tests pass", status)
        self.assertIn("0/250 turns used", status)
        message, _k = loop.apply("clear")
        self.assertIn("Goal cleared", message)
        self.assertNotIn("goal_loop", session)
        self.assertEqual(events[-1][0], "goal.cleared")

    def test_subgoal_add_list_remove(self):
        loop, _s, _n, _e = make_loop()
        with self.assertRaises(ValueError):
            loop.apply("add", "orphan")
        loop.apply("set", "g")
        loop.apply("add", "first")
        loop.apply("add", "second")
        self.assertEqual(loop.apply("subgoals")[0],
                         "1. first\n2. second")
        message, _k = loop.apply("remove", 1)
        self.assertIn("Removed subgoal 1: first", message)
        self.assertEqual(loop.state["subgoals"], ["second"])
        with self.assertRaises(ValueError):
            loop.apply("remove", 9)
        loop.apply("remove", "all")
        self.assertEqual(loop.state["subgoals"], [])
        self.assertIn("No subgoals", loop.apply("subgoals")[0])


class LoopTests(unittest.TestCase):
    def test_continue_then_achieved(self):
        loop, _s, notes, events = make_loop()
        loop.apply("set", "ship it", budget=250)
        run = runner("step two", "step three")
        result = loop.run_after_turn(
            {"summary": "step one"}, run,
            verdicts(("continue", "tests not run"),
                     ("continue", "docs missing"),
                     ("done", "all met")))
        self.assertEqual(result["summary"], "step three")
        self.assertEqual(notes, [
            "↻ Continuing toward goal (1/250): tests not run",
            "↻ Continuing toward goal (2/250): docs missing",
            "✓ Goal achieved: all met"])
        # Continuation prompts are labelled and carry the goal,
        # the judge reason, and the turn counter.
        self.assertIn("[Goal continuation 1/250", run.tasks[0])
        self.assertIn("Goal: ship it", run.tasks[0])
        self.assertIn("Judge reason: tests not run", run.tasks[0])
        self.assertEqual(loop.state["state"], "achieved")
        self.assertEqual([kind for kind, _p in events],
                         ["goal.set", "goal.continue",
                          "goal.continue", "goal.achieved"])

    def test_budget_exhaustion_pauses_then_bare_resume_renews(self):
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g", budget=1)
        loop.run_after_turn(
            {"summary": "one"}, runner("two"),
            verdicts(("continue", "more"), ("continue", "still")))
        self.assertEqual(loop.state["state"], "paused")
        self.assertEqual(loop.state["turns_used"], 1)
        self.assertIn("⏸ Goal paused — 1/1 turns used", notes[-1])
        loop.apply("resume", None)
        self.assertEqual(loop.state["turns_used"], 0)
        self.assertEqual(loop.state["budget"], 1)
        self.assertEqual(loop.state["state"], "active")

    def test_needs_user_parks_and_reply_resumes(self):
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")
        loop.run_after_turn(
            {"summary": "which database?"}, runner(),
            verdicts(("needs_user", "pick a database")))
        self.assertEqual(loop.state["state"], "needs_user")
        self.assertIn("waiting on you", notes[-1])
        # The user's reply turn runs normally; judging resumes
        # automatically afterwards.
        run = runner("built it")
        loop.run_after_turn(
            {"summary": "use sqlite"}, run,
            verdicts(("continue", "now build"),
                     ("done", "built")))
        self.assertEqual(len(run.tasks), 1)
        self.assertEqual(loop.state["state"], "achieved")

    def test_blocked_parks_until_resume(self):
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")
        loop.run_after_turn(
            {"summary": "api down"}, runner(),
            verdicts(("blocked", "upstream outage")))
        self.assertEqual(loop.state["state"], "blocked")
        self.assertIn("⏸ Goal blocked: upstream outage", notes[-1])
        # A normal turn does not auto-continue a blocked goal.
        loop.run_after_turn({"summary": "hi"}, runner(),
                            verdicts())
        self.assertEqual(loop.state["state"], "blocked")

    def test_judge_failure_pauses_never_achieves(self):
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")

        def broken(state, latest):
            raise GoalJudgeError("judge verdict was not valid JSON")

        loop.run_after_turn({"summary": "one"}, runner(), broken)
        self.assertEqual(loop.state["state"], "paused")
        self.assertIn("judge could not decide", notes[-1])

    def test_unknown_verdict_pauses(self):
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")
        loop.run_after_turn(
            {"summary": "one"}, runner(),
            lambda state, latest: {"verdict": "maybe",
                                    "reason": "?"})
        self.assertEqual(loop.state["state"], "paused")
        self.assertIn("unreadable verdict", notes[-1])

    def test_interrupt_during_continuation_pauses(self):
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")

        def interrupting(task):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            loop.run_after_turn(
                {"summary": "one"}, interrupting,
                verdicts(("continue", "more")))
        self.assertEqual(loop.state["state"], "paused")
        self.assertIn("⏸ Goal paused", notes[-1])

    def test_paused_goal_never_auto_continues(self):
        loop, _s, _n, _e = make_loop()
        loop.apply("set", "g")
        loop.apply("pause")
        result = loop.run_after_turn(
            {"summary": "one"}, runner(), verdicts())
        self.assertEqual(result["summary"], "one")
        self.assertEqual(loop.state["state"], "paused")

    def test_two_sessions_isolated(self):
        loop_a, _sa, _n, _e = make_loop({"id": "a"})
        loop_b, _sb, _n2, _e2 = make_loop({"id": "b"})
        loop_a.apply("set", "goal a")
        self.assertIsNone(loop_b.state)
        loop_b.apply("set", "goal b")
        loop_a.apply("clear")
        self.assertIsNone(loop_a.state)
        self.assertEqual(loop_b.state["goal"], "goal b")


class JudgeTests(unittest.TestCase):
    def test_parse_plain_and_fenced(self):
        self.assertEqual(
            parse_verdict('{"verdict": "done", "reason": "ok"}'),
            {"verdict": "done", "reason": "ok"})
        self.assertEqual(
            parse_verdict('```json\n{"verdict": "continue", '
                          '"reason": "more"}\n```')["verdict"],
            "continue")
        self.assertEqual(
            parse_verdict('```\n{"verdict": "needs_user", '
                          '"reason": "ask"}\n```')["verdict"],
            "needs_user")

    def test_parse_aliases(self):
        self.assertEqual(
            parse_verdict('{"verdict": "wait", "reason": "x"}')
            ["verdict"], "blocked")
        self.assertEqual(
            parse_verdict(
                '{"verdict": "needs_external", "reason": "x"}')
            ["verdict"], "needs_user")

    def test_parse_garbage_raises(self):
        for bad in ("", "done!", '{"verdict": "maybe"}',
                    '["done"]', '{"reason": "no verdict"}'):
            with self.assertRaises(GoalJudgeError, msg=bad):
                parse_verdict(bad)

    def test_judge_goal_mock_provider(self):
        from styx_harness.models.mock import MockProvider

        provider = MockProvider([{
            "text": '{"verdict": "continue", "reason": "more"}'}])
        state = {"goal": "g", "subgoals": ["tests pass"],
                 "state": "active", "turns_used": 1, "budget": 250,
                 "last_reason": "", "progress": ["did a bit"]}
        verdict = judge_goal(provider, "mock", state, "latest")
        self.assertEqual(verdict["verdict"], "continue")
        self.assertEqual(verdict["model"], "mock")

    def test_judge_goal_provider_failure(self):
        class Broken:
            def complete(self, messages, tools=None):
                raise RuntimeError("route down")

        state = {"goal": "g", "state": "active"}
        with self.assertRaises(GoalJudgeError):
            judge_goal(Broken(), "", state, "latest")
        with self.assertRaises(GoalJudgeError):
            judge_goal(object(), "", state, "latest")


class PersistenceTests(unittest.TestCase):
    def test_session_record_round_trip_and_resume_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(tmp)
            session = manager.new_session("task", session_id="s1")
            loop = GoalLoop(session,
                            save=lambda: manager.save(session))
            loop.apply("set", "ship it", budget=7)
            loop.apply("add", "tests pass")
            loop.run_after_turn(
                {"summary": "one"}, runner("two"),
                verdicts(("continue", "more"),
                         ("needs_user", "which env?")))
            # A fresh load (resume/--continue) restores everything.
            restored = manager.load("s1")
            loop2 = GoalLoop(restored)
            state = loop2.state
            self.assertEqual(state["goal"], "ship it")
            self.assertEqual(state["subgoals"], ["tests pass"])
            self.assertEqual(state["state"], "needs_user")
            self.assertEqual(state["turns_used"], 1)
            self.assertEqual(state["budget"], 7)
            self.assertEqual(state["last_reason"], "which env?")
            self.assertTrue(state["progress"])

    def test_malformed_record_reads_as_no_goal(self):
        for raw in (None, "x", {}, {"goal": ""},
                    {"goal": "g", "state": "bogus",
                     "turns_used": "many", "budget": -1}):
            loop = GoalLoop({"id": "s", "goal_loop": raw})
            if isinstance(raw, dict) and raw.get("goal"):
                self.assertEqual(loop.state["state"], "paused")
                self.assertEqual(loop.state["budget"], 250)
            else:
                self.assertIsNone(loop.state)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_nested_goals_settings(self):
        config = StyxConfig()
        self.assertEqual(config.goal_max_turns, 250)
        apply_config_dict(config, {"goals": {"max_turns": 12,
                                             "judge_model": "fast"}})
        self.assertEqual(config.goal_max_turns, 12)
        self.assertEqual(config.goal_judge_model, "fast")
        apply_config_dict(config, {"goal_max_turns": 9})
        self.assertEqual(config.goal_max_turns, 9)

    def test_untrusted_workspace_cannot_raise_budget(self):
        for key in ("goal_max_turns", "goal_judge_model", "goals"):
            self.assertIn(key, UNTRUSTED_BLOCKED_KEYS)

    def test_resolve_budget(self):
        self.assertEqual(resolve_budget(250), 250)
        self.assertEqual(resolve_budget(0), 250)
        self.assertEqual(resolve_budget("junk"), 250)
        self.assertEqual(resolve_budget(10 ** 9), 10000)


class StatusLineTests(unittest.TestCase):
    def test_indicator(self):
        base = {"goal": "g", "subgoals": [], "turns_used": 3,
                "budget": 250, "last_reason": "", "progress": []}
        self.assertEqual(
            status_indicator(dict(base, state="active")),
            "goal 3/250")
        self.assertEqual(
            status_indicator(dict(base, state="paused")),
            "goal 3/250 paused")
        self.assertEqual(
            status_indicator(dict(base, state="achieved")), "")
        self.assertEqual(status_indicator(None), "")

    def test_format_status_line_shows_goal(self):
        from styx_harness.cli import format_status_line

        config = SimpleNamespace(
            model="m", permission_mode="ask", effort="",
            profile="default",
            effective_model=lambda: "m")
        runtime = SimpleNamespace(
            context_engine=None, state=None,
            session={"goal_loop": {
                "goal": "g", "state": "active", "turns_used": 3,
                "budget": 250, "subgoals": []}})
        self.assertIn("goal 3/250",
                      format_status_line(config, runtime))

    def test_slash_help_and_commands(self):
        from styx_harness.cli import SLASH_COMMANDS, SLASH_HELP

        self.assertIn("/goal <text>", SLASH_HELP)
        self.assertIn("/goal", [name for name, _d in SLASH_COMMANDS])

    def test_public_state_shape(self):
        payload = public_state({
            "goal": "g", "state": "active", "turns_used": 1,
            "budget": 250, "subgoals": ["a"],
            "last_reason": "r", "progress": ["secret-ish note"]})
        self.assertNotIn("progress", payload)
        self.assertEqual(payload["subgoals"], ["a"])
        self.assertIn("Goal: g", render_status(payload))


class ReplEndToEndTests(unittest.TestCase):
    def run_repl(self, tmp, script, stdin, extra=(), env_extra=None):
        ws = os.path.join(tmp, "ws")
        os.makedirs(ws, exist_ok=True)
        script_path = os.path.join(tmp, "script.json")
        with open(script_path, "w", encoding="utf-8") as handle:
            json.dump(script, handle)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.join(REPO, "src")
        env["PYTHONIOENCODING"] = "utf-8"
        env["NO_COLOR"] = "1"
        env.update(env_extra or {})
        return subprocess.run(
            [sys.executable, "-m", "styx_harness.cli", "repl",
             "--workspace", ws,
             "--data-dir", os.path.join(tmp, "data"),
             "--provider", "mock",
             "--mock-script", script_path] + list(extra),
            cwd=tmp, env=env, input=stdin, capture_output=True,
            text=True, encoding="utf-8", timeout=120)

    def test_goal_loop_and_resume_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = [
                {"type": "finish", "summary": "step one"},
                {"text": '{"verdict": "continue", '
                         '"reason": "tests not run"}'},
                {"type": "finish", "summary": "step two"},
                {"text": '{"verdict": "done", "reason": "met"}'},
            ]
            result = self.run_repl(
                tmp, script,
                "/goal ship it\n/goal add tests pass\n"
                "/goal status\n/exit\n")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("⊙ Goal set (250-turn budget): ship it",
                          result.stdout)
            self.assertIn(
                "↻ Continuing toward goal (1/250): tests not run",
                result.stdout)
            self.assertIn("✓ Goal achieved: met", result.stdout)
            self.assertIn("goal 1/250", result.stdout)
            # Resume restores the goal from the session record.
            result = self.run_repl(
                tmp, [], "/goal status\n/exit\n",
                extra=("--continue",))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Goal: ship it", result.stdout)
            self.assertIn("State: achieved · 1/250 turns used",
                          result.stdout)

    def test_budget_exhaustion_via_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = [
                {"type": "finish", "summary": "one"},
                {"text": '{"verdict": "continue", "reason": "m"}'},
                {"type": "finish", "summary": "two"},
                {"text": '{"verdict": "continue", "reason": "m"}'},
            ]
            result = self.run_repl(
                tmp, script, "/goal g\n/exit\n",
                env_extra={"STYX_GOAL_MAX_TURNS": "1"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("⊙ Goal set (1-turn budget): g",
                          result.stdout)
            self.assertIn("⏸ Goal paused — 1/1 turns used",
                          result.stdout)


class AdversarialReviewTests(unittest.TestCase):
    """Stage 64 review findings: cancel, status gate, fork,
    resume cap, steers, redaction, failure masking, malformed
    lists."""

    def test_cancel_during_judge_stops_loop(self):
        # Finding 1: cancel lands while the judge call runs; the
        # verdict must not start another turn (whose run() would
        # reset the runtime cancelled flag).
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")
        stopped = []

        def judge(state, latest):
            stopped.append(True)  # cancel pressed mid-judge
            return {"verdict": "continue", "reason": "more"}

        run = runner("two")
        with self.assertRaises(KeyboardInterrupt):
            loop.run_after_turn(
                {"status": "finished", "summary": "one"}, run,
                judge, should_stop=lambda: bool(stopped))
        self.assertEqual(run.tasks, [])
        self.assertEqual(loop.state["state"], "paused")
        self.assertIn("⏸ Goal paused", notes[-1])

    def test_non_finished_turn_never_judged(self):
        # Finding 2: stopped/failed/cancelled turns pause the
        # goal naming the status; the judge never runs. A
        # needs_user goal whose reply turn finishes judges again.
        for status in ("stopped", "failed", "cancelled"):
            loop, _s, notes, _e = make_loop()
            loop.apply("set", "g")

            def judge(state, latest):
                raise AssertionError("judge must not run")

            result = loop.run_after_turn(
                {"status": status, "summary": "partial"},
                runner(), judge)
            self.assertEqual(result["status"], status)
            self.assertEqual(loop.state["state"], "paused")
            self.assertIn("turn %s" % status, notes[-1])
        loop, _s, _n, _e = make_loop()
        loop.apply("set", "g")
        loop.run_after_turn(
            {"status": "finished", "summary": "which db?"},
            runner(), verdicts(("needs_user", "pick one")))
        self.assertEqual(loop.state["state"], "needs_user")
        loop.run_after_turn(
            {"status": "finished", "summary": "sqlite"},
            runner(), verdicts(("done", "built")))
        self.assertEqual(loop.state["state"], "achieved")

    def test_fork_does_not_carry_goal(self):
        # Finding 3: the fork re-approves actions and starts
        # goal-free; the source keeps its goal.
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(tmp)
            session = manager.new_session("task", session_id="s1")
            loop = GoalLoop(session,
                            save=lambda: manager.save(session))
            loop.apply("set", "ship it")
            forked = manager.fork("s1")
            self.assertNotIn("goal_loop", forked)
            self.assertNotIn(
                "goal_loop", manager.load(forked["id"]))
            self.assertEqual(
                manager.load("s1")["goal_loop"]["goal"], "ship it")

    def test_resume_n_capped_at_configured_budget(self):
        # Finding 4: resume N cannot raise the operator cap.
        loop, _s, _n, _e = make_loop()
        loop.apply("set", "g", budget=10)
        message, _k = loop.apply("resume", 999, budget=10)
        self.assertEqual(loop.state["budget"], 10)
        self.assertIn("capped at the configured maximum of 10",
                      message)
        message, _k = loop.apply("resume", 5, budget=10)
        self.assertEqual(loop.state["budget"], 5)
        self.assertNotIn("capped", message)

    def test_pending_steer_parks_loop(self):
        # Finding 5: an undelivered steer at the turn boundary
        # parks like needs_user, judge untouched, steer intact
        # for the composer; the reply turn resumes judging.
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")

        def judge(state, latest):
            raise AssertionError("judge must not run")

        result = loop.run_after_turn(
            {"status": "finished", "summary": "one",
             "pending_steers": ["wait, use sqlite"]},
            runner(), judge)
        self.assertEqual(loop.state["state"], "needs_user")
        self.assertEqual(result["pending_steers"],
                         ["wait, use sqlite"])
        self.assertIn("queued message", notes[-1])
        loop.run_after_turn(
            {"status": "finished", "summary": "sqlite it is"},
            runner(), verdicts(("done", "built")))
        self.assertEqual(loop.state["state"], "achieved")
        # Steers queued during the judge call park too.
        loop2, _s2, _n2, _e2 = make_loop()
        loop2.apply("set", "g")
        queued = []
        run = runner("two")

        def judge2(state, latest):
            queued.append("hold on")
            return {"verdict": "continue", "reason": "more"}

        loop2.run_after_turn(
            {"status": "finished", "summary": "one"}, run, judge2,
            pending_steers=lambda: list(queued))
        self.assertEqual(loop2.state["state"], "needs_user")
        self.assertEqual(run.tasks, [])

    def test_judge_prompt_and_events_redacted(self):
        # Finding 6: subgoals/progress in the judge prompt and
        # goal text in goal.* event payloads are redacted.
        secret = "sk-1234567890abcdef"
        captured = {}

        class Provider:
            def complete(self, messages, tools=None):
                captured["messages"] = messages
                return SimpleNamespace(
                    text='{"verdict": "continue", "reason": "m"}',
                    model="mock")

        state = {"goal": "ship it", "state": "active",
                 "subgoals": ["use key " + secret],
                 "progress": ["tried " + secret],
                 "turns_used": 0, "budget": 250,
                 "last_reason": ""}
        judge_goal(Provider(), "mock", state, "latest")
        prompt = captured["messages"][1]["content"]
        self.assertNotIn(secret, prompt)
        self.assertIn("[REDACTED]", prompt)
        loop, _s, _n, events = make_loop()
        loop.apply("set", "ship with " + secret)
        loop.apply("add", "criterion " + secret)
        payloads = json.dumps([payload for _k, payload in events])
        self.assertNotIn(secret, payloads)

    def test_failed_continuation_surfaces_not_interrupt(self):
        # Finding 7: a failed continuation pauses with its
        # reason and returns the failed result; no interrupt.
        loop, _s, notes, _e = make_loop()
        loop.apply("set", "g")
        failed = {"status": "failed", "summary": "provider down"}

        def run_turn(task):
            raise GoalTurnFailed(failed)

        result = loop.run_after_turn(
            {"status": "finished", "summary": "one"}, run_turn,
            verdicts(("continue", "more")))
        self.assertEqual(result, failed)
        self.assertEqual(loop.state["state"], "paused")
        self.assertIn("continuation turn failed: provider down",
                      loop.state["last_reason"])
        self.assertIn("continuation turn failed", notes[-1])

    def test_string_typed_lists_are_malformed(self):
        # Finding 8: string subgoals/progress read as empty, not
        # as one criterion per character.
        state = normalize_state({
            "goal": "g", "state": "active",
            "subgoals": "tests pass", "progress": "did a bit"})
        self.assertEqual(state["subgoals"], [])
        self.assertEqual(state["progress"], [])
        state = normalize_state({
            "goal": "g", "subgoals": ["ok", 42, None, " two "],
            "progress": [{"x": 1}, "note"]})
        self.assertEqual(state["subgoals"], ["ok", "two"])
        self.assertEqual(state["progress"], ["note"])


def http_request(method, url, data=None):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(
        url, data=body, method=method,
        headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class DesktopGoalTests(unittest.TestCase):
    def setUp(self):
        from styx_harness.desktop import server as server_module
        from styx_harness.desktop.state import AppState

        self.server = server_module
        self.tmp = tempfile.TemporaryDirectory()
        ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(ws)
        server_module.STATE = AppState(
            ws, os.path.join(self.tmp.name, "data"))
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = ("http://127.0.0.1:%d/api"
                     % self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.wait_idle()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        self.tmp.cleanup()

    def wait_idle(self):
        for _ in range(300):
            _code, status = http_request(
                "GET", self.base + "/status")
            if status["task"].get("status") != "running":
                return status
            time.sleep(0.1)
        self.fail("task never finished")

    def wait_goal_state(self, want):
        for _ in range(300):
            _code, overview = http_request(
                "GET", self.base + "/overview")
            goal = overview.get("goal") or {}
            if goal.get("state") == want and \
                    overview["task"].get("status") != "running":
                return overview
            time.sleep(0.1)
        self.fail("goal never reached %s" % want)

    def start(self, payload):
        code, data = http_request(
            "POST", self.base + "/task/start", payload)
        self.assertEqual(code, 200, data)
        return data

    def test_desktop_goal_set_loop_payload_and_controls(self):
        script = [
            {"type": "finish", "summary": "step one"},
            {"text": '{"verdict": "continue", "reason": "more"}'},
            {"type": "finish", "summary": "step two"},
            {"text": '{"verdict": "done", "reason": "met"}'},
        ]
        started = self.start({
            "task": "/goal ship it", "provider": "mock",
            "permission_mode": "ask", "mock_script": script})
        self.assertTrue(started["started"])
        self.assertIn("⊙ Goal set (250-turn budget): ship it",
                      started["goal_message"])
        self.assertEqual(started["goal"]["state"], "active")
        overview = self.wait_goal_state("achieved")
        self.assertEqual(overview["goal"]["goal"], "ship it")
        self.assertEqual(overview["goal"]["state"], "achieved")
        self.assertEqual(overview["goal"]["turns_used"], 1)
        _code, events = http_request(
            "GET", self.base + "/events?since=0")
        kinds = [event["type"] for event in events["events"]]
        self.assertIn("goal.set", kinds)
        self.assertIn("goal.continue", kinds)
        self.assertIn("goal.achieved", kinds)
        # Control commands in the composer start no task.
        status = self.start({
            "task": "/goal status", "provider": "mock",
            "permission_mode": "ask", "continue": True})
        self.assertFalse(status["started"])
        self.assertIn("Goal: ship it", status["goal_message"])
        cleared = self.start({
            "task": "/goal clear", "provider": "mock",
            "permission_mode": "ask", "continue": True})
        self.assertFalse(cleared["started"])
        self.assertIsNone(cleared["goal"])
        _code, overview = http_request("GET", self.base + "/overview")
        self.assertIsNone(overview["goal"])

    def test_desktop_goal_pause_resume(self):
        # Park a goal with a needs_user verdict, pause it from
        # the composer, then resume into a fresh round.
        script = [
            {"type": "finish", "summary": "which env?"},
            {"text": '{"verdict": "needs_user", '
                     '"reason": "pick an env"}'},
        ]
        self.start({"task": "/goal deploy", "provider": "mock",
                    "permission_mode": "ask",
                    "mock_script": script})
        overview = self.wait_goal_state("needs_user")
        self.assertEqual(overview["goal"]["state"], "needs_user")
        paused = self.start({
            "task": "/goal pause", "provider": "mock",
            "permission_mode": "ask", "continue": True})
        self.assertFalse(paused["started"])
        self.assertEqual(paused["goal"]["state"], "paused")
        script = [
            {"type": "finish", "summary": "deployed"},
            {"text": '{"verdict": "done", "reason": "live"}'},
        ]
        resumed = self.start({
            "task": "/goal resume 5", "provider": "mock",
            "permission_mode": "ask", "continue": True,
            "mock_script": script})
        self.assertTrue(resumed["started"])
        self.assertEqual(resumed["goal"]["budget"], 5)
        overview = self.wait_goal_state("achieved")
        self.assertEqual(overview["goal"]["state"], "achieved")


    def test_desktop_cancel_keeps_running_until_thread_exits(self):
        # Finding 1 (desktop): cancel while the task thread is
        # alive marks cancelling, not cancelled, and a second
        # task start is refused until the thread exits.
        state = self.server.STATE
        release = threading.Event()
        thread = threading.Thread(
            target=lambda: release.wait(10), daemon=True)
        thread.start()
        state.task_thread = thread
        state.task_runtime = SimpleNamespace(
            cancelled=False, session={"id": "s-cancel"})
        state.current_task = {"status": "running",
                              "session_id": "s-cancel",
                              "task": "/goal ship it"}
        try:
            code, data = http_request(
                "POST", self.base + "/task/cancel", {})
            self.assertEqual(code, 200, data)
            self.assertTrue(data["cancelled"])
            self.assertTrue(state.task_runtime.cancelled)
            self.assertEqual(state.current_task["status"],
                             "running")
            self.assertTrue(state.current_task["cancelling"])
            code, data = http_request(
                "POST", self.base + "/task/start",
                {"task": "another", "provider": "mock",
                 "permission_mode": "ask"})
            self.assertEqual(code, 409, data)
        finally:
            release.set()
            thread.join(timeout=10)
            state.task_thread = None
            state.task_runtime = None
            state.current_task = {"status": "idle",
                                  "session_id": "", "task": ""}

    def test_desktop_goal_control_sets_active_session(self):
        # Finding 9: a /goal control command against a named
        # session makes it active, so the overview/status bar
        # show that session's goal.
        manager = SessionManager(
            os.path.join(self.tmp.name, "data"))
        record = manager.new_session("goal: other",
                                     session_id="goal-other")
        loop = GoalLoop(record, save=lambda: manager.save(record))
        loop.apply("set", "other goal", budget=7)
        self.assertNotEqual(
            self.server.STATE.active_session_id, "goal-other")
        status = self.start({
            "task": "/goal status", "provider": "mock",
            "permission_mode": "ask",
            "session_id": "goal-other"})
        self.assertFalse(status["started"])
        self.assertEqual(status["goal"]["goal"], "other goal")
        _code, overview = http_request(
            "GET", self.base + "/overview")
        self.assertEqual(overview["active_session_id"],
                         "goal-other")
        self.assertEqual(overview["goal"]["goal"], "other goal")
        self.assertEqual(overview["goal"]["budget"], 7)

    def test_desktop_goal_settings_layers(self):
        # Finding 9: settings-scope goal_judge_model and budget
        # apply on desktop like the REPL; env and desktop
        # settings override in that order.
        state = self.server.STATE
        loaded = SimpleNamespace(values={
            "goals": {"max_turns": 9, "judge_model": "fast"}})
        with mock.patch(
                "styx_harness.settings.load_settings",
                return_value=loaded), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STYX_GOAL_MAX_TURNS", None)
            os.environ.pop("STYX_GOAL_JUDGE_MODEL", None)
            self.assertEqual(
                self.server._goal_settings(state), (9, "fast"))
            os.environ["STYX_GOAL_JUDGE_MODEL"] = "env-judge"
            self.assertEqual(
                self.server._goal_settings(state),
                (9, "env-judge"))
            state.settings["goal_max_turns"] = 3
            state.settings["goal_judge_model"] = "desktop-judge"
            try:
                self.assertEqual(
                    self.server._goal_settings(state),
                    (3, "desktop-judge"))
            finally:
                state.settings.pop("goal_max_turns", None)
                state.settings.pop("goal_judge_model", None)

    def test_desktop_goal_events_redacted(self):
        # Finding 6 (desktop): goal.* bus payloads never carry
        # the raw secret from the goal text.
        secret = "sk-1234567890abcdef"
        script = [
            {"type": "finish", "summary": "step one"},
            {"text": '{"verdict": "done", "reason": "met"}'},
        ]
        self.start({
            "task": "/goal ship with " + secret,
            "provider": "mock", "permission_mode": "ask",
            "mock_script": script})
        self.wait_goal_state("achieved")
        _code, events = http_request(
            "GET", self.base + "/events?since=0")
        goal_events = [event for event in events["events"]
                       if event["type"].startswith("goal.")]
        self.assertTrue(goal_events)
        self.assertNotIn(secret, json.dumps(goal_events))



if __name__ == "__main__":
    unittest.main()
