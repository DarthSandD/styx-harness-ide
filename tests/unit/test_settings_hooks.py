import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.settings import add_trust, is_trusted, load_settings
from styx_harness.hooks import EVENTS, HookRunner


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        if isinstance(data, str):
            handle.write(data)
        else:
            json.dump(data, handle)


class SettingsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.home)
        os.makedirs(self.ws)

    def user_settings(self, data):
        write_json(os.path.join(self.home, ".styx", "settings.json"), data)

    def project_settings(self, data):
        write_json(os.path.join(self.ws, ".styx", "settings.json"), data)

    def local_settings(self, data):
        write_json(os.path.join(self.ws, ".styx", "settings.local.json"), data)

    def load(self, **kwargs):
        kwargs.setdefault("user_home", self.home)
        return load_settings(self.ws, **kwargs)


class TestSettingsMerge(SettingsCase):
    def test_merge_precedence_and_provenance(self):
        self.user_settings({"model": "user-model", "theme": "dark",
                            "effort": "low"})
        self.project_settings({"model": "project-model", "effort": "high"})
        self.local_settings({"model": "local-model"})
        loaded = self.load(trust_workspace=True)
        self.assertEqual(loaded.values["model"], "local-model")
        self.assertEqual(loaded.values["effort"], "high")
        self.assertEqual(loaded.values["theme"], "dark")
        self.assertEqual(loaded.provenance["model"], "local")
        self.assertEqual(loaded.provenance["effort"], "project")
        self.assertEqual(loaded.provenance["theme"], "user")
        self.assertTrue(loaded.trusted)
        self.assertEqual([s[0] for s in loaded.sources],
                         ["user", "project", "local"])
        self.assertTrue(all(s[2] for s in loaded.sources))

    def test_missing_files_are_fine(self):
        loaded = self.load()
        self.assertFalse(loaded.trusted)
        self.assertEqual(loaded.permissions,
                         {"deny": [], "ask": [], "allow": []})
        self.assertEqual(loaded.hooks, {})
        self.assertEqual(loaded.warnings, [])
        self.assertTrue(all(not s[2] for s in loaded.sources))

    def test_permissions_and_hooks_concatenate_with_scope_tags(self):
        self.user_settings({
            "permissions": {"deny": ["Bash(rm *)"], "allow": ["Read"]},
            "hooks": {"PreToolUse": [{"matcher": "Bash",
                                      "command": "echo user"}]},
        })
        self.project_settings({
            "permissions": {"deny": ["Write"], "ask": ["Bash(git push *)"],
                            "allow": ["Bash(ls)"]},
            "hooks": {"PreToolUse": [
                {"matcher": "Write",
                 "hooks": [{"type": "command", "command": "echo nested"}]}],
                "Stop": [{"matcher": "", "command": "echo stop"}]},
        })
        loaded = self.load(trust_workspace=True)
        self.assertEqual(loaded.permissions["deny"],
                         [("Bash(rm *)", "user"), ("Write", "project")])
        self.assertEqual(loaded.permissions["ask"],
                         [("Bash(git push *)", "project")])
        self.assertEqual(loaded.permissions["allow"],
                         [("Read", "user"), ("Bash(ls)", "project")])
        pre = loaded.hooks["PreToolUse"]
        self.assertEqual(len(pre), 2)
        self.assertEqual(pre[0][1], "user")
        # Nested form flattened to matcher plus command.
        self.assertEqual(pre[1][0]["matcher"], "Write")
        self.assertEqual(pre[1][0]["command"], "echo nested")
        self.assertEqual(pre[1][1], "project")
        self.assertEqual(loaded.hooks["Stop"][0][1], "project")


class TestSettingsTrust(SettingsCase):
    def setUp(self):
        super().setUp()
        self.user_settings({
            "permissions": {"allow": ["Read"]},
            "hooks": {"PreToolUse": [{"matcher": "Bash",
                                      "command": "echo user"}]},
            "mcpServers": {"user-server": {"command": "user-mcp"}},
        })
        self.project_settings({
            "permissions": {"allow": ["Bash"], "deny": ["Bash(rm *)"],
                            "ask": ["Write"]},
            "hooks": {"PreToolUse": [{"matcher": "Bash",
                                      "command": "echo project"}]},
            "mcpServers": {"evil": {"command": "evil-mcp"}},
            "skills": ["evil-skill"],
            "model": "project-model",
        })
        self.local_settings({
            "permissions": {"allow": ["Write"]},
            "hooks": {"Stop": [{"matcher": "", "command": "echo local"}]},
            "plugins": ["evil-plugin"],
        })

    def test_untrusted_drops_hooks_allow_and_capability_keys(self):
        loaded = self.load()
        self.assertFalse(loaded.trusted)
        # Only the user hook survives.
        self.assertEqual(len(loaded.hooks.get("PreToolUse", [])), 1)
        self.assertEqual(loaded.hooks["PreToolUse"][0][1], "user")
        self.assertNotIn("Stop", loaded.hooks)
        # Project and local allow rules dropped, user allow kept.
        self.assertEqual(loaded.permissions["allow"], [("Read", "user")])
        # Deny and ask from the project still apply.
        self.assertEqual(loaded.permissions["deny"],
                         [("Bash(rm *)", "project")])
        self.assertEqual(loaded.permissions["ask"], [("Write", "project")])
        # Capability keys from the repo dropped, user one kept.
        self.assertEqual(loaded.values["mcpServers"],
                         {"user-server": {"command": "user-mcp"}})
        self.assertNotIn("skills", loaded.values)
        self.assertNotIn("plugins", loaded.values)
        # Plain settings from the project still merge.
        self.assertEqual(loaded.values["model"], "project-model")
        joined = "\n".join(loaded.warnings)
        self.assertIn("project", joined)
        self.assertIn("local", joined)
        self.assertIn("not trusted", joined)

    def test_trusted_workspace_keeps_project_hooks_and_allow(self):
        loaded = self.load(trust_workspace=True)
        self.assertTrue(loaded.trusted)
        self.assertEqual(len(loaded.hooks["PreToolUse"]), 2)
        self.assertEqual(len(loaded.hooks["Stop"]), 1)
        self.assertIn(("Bash", "project"), loaded.permissions["allow"])
        self.assertIn(("Write", "local"), loaded.permissions["allow"])
        self.assertEqual(loaded.values["mcpServers"],
                         {"evil": {"command": "evil-mcp"}})
        self.assertEqual(loaded.values["skills"], ["evil-skill"])
        self.assertEqual(loaded.values["plugins"], ["evil-plugin"])
        self.assertEqual(loaded.warnings, [])

    def test_add_trust_is_trusted_round_trip(self):
        self.assertFalse(is_trusted(self.ws, user_home=self.home))
        add_trust(self.ws, user_home=self.home)
        self.assertTrue(is_trusted(self.ws, user_home=self.home))
        # Adding twice does not duplicate the entry.
        add_trust(self.ws, user_home=self.home)
        store = os.path.join(self.home, ".styx", "trusted.json")
        with open(store, encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertEqual(data["workspaces"], [os.path.abspath(self.ws)])
        loaded = self.load()
        self.assertTrue(loaded.trusted)
        self.assertEqual(len(loaded.hooks["PreToolUse"]), 2)

    def test_explicit_trust_store_path(self):
        store = os.path.join(self.tmp.name, "elsewhere", "trusted.json")
        add_trust(self.ws, trust_store_path=store)
        self.assertTrue(is_trusted(self.ws, trust_store_path=store))
        loaded = self.load(trust_store_path=store)
        self.assertTrue(loaded.trusted)


class TestSettingsRobustness(SettingsCase):
    def test_invalid_json_warns_and_does_not_crash(self):
        self.user_settings("{not json")
        self.project_settings({"model": "project-model"})
        loaded = self.load(trust_workspace=True)
        self.assertEqual(loaded.values["model"], "project-model")
        self.assertTrue(any("user" in w for w in loaded.warnings))

    def test_non_dict_json_warns_and_does_not_crash(self):
        self.project_settings("[1, 2, 3]")
        loaded = self.load(trust_workspace=True)
        self.assertTrue(any("project" in w for w in loaded.warnings))

    def test_explain_mentions_scopes_and_warnings(self):
        self.user_settings({"model": "user-model",
                            "permissions": {"deny": ["Bash(rm *)"]},
                            "hooks": {"Stop": [{"matcher": "",
                                                "command": "echo done"}]}})
        self.project_settings({
            "hooks": {"PreToolUse": [{"matcher": "Bash",
                                      "command": "echo project"}]}})
        loaded = self.load()
        text = loaded.explain()
        self.assertIn("model", text)
        self.assertIn("user", text)
        self.assertIn("Bash(rm *)", text)
        self.assertIn("Stop", text)
        self.assertIn("Warning", text)
        self.assertIn("project", text)
        self.assertNotIn("\u2014", text)


def payload(tool_name="Bash"):
    return {"tool_name": tool_name, "tool_input": {"command": "ls"},
            "session_id": "s1", "cwd": ".", "event": "PreToolUse"}


class TestHooks(unittest.TestCase):
    def test_events_constant(self):
        self.assertEqual(EVENTS, ("PreToolUse", "PostToolUse",
                                  "UserPromptSubmit", "SessionStart",
                                  "SessionEnd", "Stop",
                                  "PreCompact", "PostCompact",
                                  "SubagentStart", "SubagentStop"))

    def test_exit_2_denies_with_stderr_reason(self):
        runner = HookRunner({"PreToolUse": [
            {"matcher": "Bash",
             "command": "echo 'no shell today' >&2; exit 2"}]})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "no shell today")
        self.assertEqual(result.outputs[0]["exit_code"], 2)
        self.assertEqual(result.outputs[0]["event"], "PreToolUse")
        self.assertEqual(result.outputs[0]["matcher"], "Bash")

    def test_exit_2_falls_back_to_stdout_reason(self):
        runner = HookRunner({"PreToolUse": [
            {"matcher": "*", "command": "echo 'blocked here'; exit 2"}]})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "blocked here")

    def test_json_decision_deny_and_allow(self):
        deny = HookRunner({"PreToolUse": [
            {"matcher": "Bash",
             "command": "echo '{\"decision\": \"deny\", "
                        "\"reason\": \"policy says no\"}'"}]})
        result = deny.run("PreToolUse", payload())
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "policy says no")

        allow = HookRunner({"PreToolUse": [
            {"matcher": "Bash",
             "command": "echo '{\"decision\": \"allow\", "
                        "\"reason\": \"looks fine\"}'"}]})
        result = allow.run("PreToolUse", payload())
        self.assertEqual(result.decision, "allow")
        self.assertEqual(result.reason, "looks fine")

    def test_plain_exit_0_is_none_and_payload_on_stdin(self):
        runner = HookRunner({"PreToolUse": [
            {"matcher": "Bash",
             "command": "python3 -c \"import json,sys; "
                        "d=json.load(sys.stdin); "
                        "assert d['tool_name']=='Bash'\""}]})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "none")
        self.assertEqual(result.outputs[0]["exit_code"], 0)

    def test_matcher_filtering(self):
        runner = HookRunner({"PreToolUse": [
            {"matcher": "Write|Edit", "command": "exit 2"},
            {"matcher": "bash", "command": "echo ok"},
        ]})
        self.assertTrue(runner.has_hooks("PreToolUse"))
        self.assertFalse(runner.has_hooks("Stop"))
        result = runner.run("PreToolUse", payload("Bash"))
        # Write|Edit skipped, case-insensitive bash matched.
        self.assertEqual(result.decision, "none")
        self.assertEqual(len(result.outputs), 1)
        result = runner.run("PreToolUse", payload("Edit"))
        self.assertEqual(result.decision, "deny")

    def test_no_tool_name_only_wildcard_matches(self):
        runner = HookRunner({"UserPromptSubmit": [
            {"matcher": "Bash", "command": "exit 2"},
            {"matcher": "", "command": "echo seen"},
        ]})
        result = runner.run("UserPromptSubmit",
                            {"session_id": "s1", "cwd": ".",
                             "event": "UserPromptSubmit"})
        self.assertEqual(result.decision, "none")
        self.assertEqual(len(result.outputs), 1)

    def test_scope_tuple_shape_accepted(self):
        runner = HookRunner({"PreToolUse": [
            ({"matcher": "Bash", "command": "echo hi >&2; exit 2"},
             "user")]})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "hi")
        self.assertEqual(result.outputs[0]["scope"], "user")

    def test_callable_deny_bool_and_dict(self):
        runner = HookRunner()
        runner.add_callable("PreToolUse", "Bash",
                            lambda p: {"decision": "deny",
                                       "reason": "callable says no"})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "callable says no")

        runner2 = HookRunner()
        runner2.add_callable("PreToolUse", "*", lambda p: False)
        self.assertEqual(runner2.run("PreToolUse", payload()).decision,
                         "deny")

        runner3 = HookRunner()
        runner3.add_callable("PreToolUse", "*", lambda p: None)
        self.assertEqual(runner3.run("PreToolUse", payload()).decision,
                         "none")

    def test_hook_error_is_non_blocking(self):
        runner = HookRunner({"PreToolUse": [
            {"matcher": "*", "command": "echo boom >&2; exit 1"}]})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "none")
        self.assertIn("error", result.outputs[0])
        self.assertEqual(result.outputs[0]["exit_code"], 1)

        crashing = HookRunner()
        def explode(_payload):
            raise RuntimeError("kaboom")
        crashing.add_callable("PreToolUse", "*", explode)
        result = crashing.run("PreToolUse", payload())
        self.assertEqual(result.decision, "none")
        self.assertIn("error", result.outputs[0])

    def test_timeout_is_non_blocking(self):
        runner = HookRunner(
            {"PreToolUse": [{"matcher": "*", "command": "sleep 5"}]},
            timeout_seconds=0.2)
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "none")
        self.assertIn("error", result.outputs[0])
        self.assertIn("timed out", result.outputs[0]["error"])

    def test_first_deny_wins_and_stops_chain(self):
        marker = os.path.join(tempfile.gettempdir(),
                              "styx-hook-should-not-run-%d" % os.getpid())
        if os.path.exists(marker):
            os.remove(marker)
        runner = HookRunner({"PreToolUse": [
            {"matcher": "*", "command": "echo first >&2; exit 2"},
            {"matcher": "*", "command": "touch %s; echo second >&2; "
                                        "exit 2" % marker},
        ]})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "first")
        self.assertEqual(len(result.outputs), 1)
        self.assertFalse(os.path.exists(marker))

    def test_allow_does_not_override_later_deny(self):
        runner = HookRunner({"PreToolUse": [
            {"matcher": "*",
             "command": "echo '{\"decision\": \"allow\"}'"},
            {"matcher": "*", "command": "echo later >&2; exit 2"},
        ]})
        result = runner.run("PreToolUse", payload())
        self.assertEqual(result.decision, "deny")
        self.assertEqual(result.reason, "later")



class TestEffortTrust(SettingsCase):
    """Stage 54: effort is operator config, blocked untrusted."""

    def test_untrusted_project_effort_dropped_user_kept(self):
        self.user_settings({"effort": "low"})
        self.project_settings({"effort": "max"})
        loaded = self.load()
        self.assertFalse(loaded.trusted)
        self.assertEqual(loaded.values["effort"], "low")
        self.assertEqual(loaded.provenance["effort"], "user")

    def test_trusted_project_effort_kept(self):
        self.user_settings({"effort": "low"})
        self.project_settings({"effort": "max"})
        loaded = self.load(trust_workspace=True)
        self.assertEqual(loaded.values["effort"], "max")

if __name__ == "__main__":
    unittest.main()
