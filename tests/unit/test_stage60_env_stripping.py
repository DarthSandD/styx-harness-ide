"""Stage 60: always-on terminal secret-env stripping.

Hermes v1.1.0 parity: local commands never inherit secret-shaped
environment variables, whatever the sandbox mode (off included,
and with no sandbox configured at all). The operator-only
env_passthrough list exempts exact names; an untrusted workspace
cannot set it.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.config import StyxConfig, apply_config_dict
from styx_harness.sandbox import (
    Sandbox, is_secret_env_name, scrubbed_env, strip_secret_env)
from styx_harness.settings import UNTRUSTED_BLOCKED_KEYS, load_settings
from styx_harness.tools.process_tool import ProcessTool
from styx_harness.tools.terminal import TerminalTool
from styx_harness.workspace.manager import WorkspaceManager

PLAIN = "STYX60_PLAIN"
TOKEN = "STYX60_API_TOKEN"
ENV_COMMAND_KEYS = (PLAIN, TOKEN, "HOME")


def env_print_command():
    code = ("import os,json;print(json.dumps("
            "{k:os.environ.get(k) for k in %r}))"
            % (list(ENV_COMMAND_KEYS),))
    return '"%s" -c "%s"' % (sys.executable, code)


def parse_env_output(text):
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError("no env JSON in output: %r" % text)


class FakeNonLocalBackend:
    """Stands in for docker/ssh: argv runs the command locally so
    the test can see which environment the backend CLI received."""

    kind = "docker"

    def availability(self):
        return True, ""

    def label(self):
        return "fake docker backend"

    def build_argv(self, command, cwd):
        return [sys.executable, "-c",
                "import os,json;print(json.dumps("
                "{k:os.environ.get(k) for k in %r}))"
                % (list(ENV_COMMAND_KEYS),)]


class StripSecretEnvTests(unittest.TestCase):
    def test_preserves_home_path_and_ordinary_vars(self):
        env = strip_secret_env({
            "HOME": "/home/op", "PATH": "/usr/bin", "LANG": "C",
            "EDITOR": "vi", PLAIN: "plain-visible"})
        self.assertEqual(env, {
            "HOME": "/home/op", "PATH": "/usr/bin", "LANG": "C",
            "EDITOR": "vi", PLAIN: "plain-visible"})

    def test_drops_exact_and_pattern_names(self):
        env = strip_secret_env({
            "PATH": "/usr/bin",
            # Exact-name list.
            "SSH_AUTH_SOCK": "/tmp/sock",
            "GPG_AGENT_INFO": "x",
            "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/creds.json",
            "STYX_VAULT_PASSPHRASE": "x",
            # Secret-shaped patterns.
            "OPENAI_API_KEY": "x", "MY_SECRET": "x",
            "AWS_ACCESS_KEY_ID": "x", "GH_TOKEN": "x",
            "DB_PASSWORD": "x", "SESSION_COOKIE": "x"})
        self.assertEqual(env, {"PATH": "/usr/bin"})

    def test_exact_names_match_case_insensitively(self):
        self.assertTrue(is_secret_env_name("ssh_auth_sock"))
        self.assertTrue(is_secret_env_name("Ssh_Auth_Sock"))
        env = strip_secret_env({"ssh_auth_sock": "/tmp/sock",
                                "PATH": "/usr/bin"})
        self.assertEqual(env, {"PATH": "/usr/bin"})

    def test_passthrough_exempts_exact_name_case_insensitively(self):
        source = {TOKEN: "token-visible", "OTHER_TOKEN": "x",
                  "PATH": "/usr/bin"}
        env = strip_secret_env(source, passthrough=("styx60_api_token",))
        self.assertEqual(env, {TOKEN: "token-visible",
                               "PATH": "/usr/bin"})
        env = scrubbed_env(source, passthrough=(TOKEN,))
        self.assertEqual(env[TOKEN], "token-visible")
        self.assertNotIn("OTHER_TOKEN", env)

    def test_passthrough_has_no_wildcards(self):
        env = strip_secret_env({TOKEN: "x", "PATH": "/usr/bin"},
                               passthrough=("STYX60_*", "*"))
        self.assertEqual(env, {"PATH": "/usr/bin"})

    def test_scrubbed_env_still_resets_home(self):
        env = scrubbed_env({"HOME": "/home/op", "PATH": "/usr/bin",
                            TOKEN: "x"})
        self.assertEqual(env, {"HOME": "/tmp", "PATH": "/usr/bin"})


class SandboxCommandEnvTests(unittest.TestCase):
    SOURCE = {"HOME": "/home/op", "PATH": "/usr/bin",
              TOKEN: "token-visible", "ssh_auth_sock": "/tmp/sock"}

    def test_off_mode_strips_but_keeps_home(self):
        env = Sandbox(mode="off").command_env(dict(self.SOURCE))
        self.assertEqual(env, {"HOME": "/home/op", "PATH": "/usr/bin"})

    def test_off_label_says_stripping_still_applies(self):
        self.assertEqual(
            Sandbox(mode="off").describe(),
            "sandbox off: commands run directly, no isolation; "
            "secret-shaped env vars stripped")

    def test_workspace_write_resets_home_and_strips(self):
        env = Sandbox(mode="workspace-write").command_env(
            dict(self.SOURCE))
        self.assertEqual(env, {"HOME": "/tmp", "PATH": "/usr/bin"})

    def test_passthrough_exempt_in_both_modes(self):
        for mode in ("off", "workspace-write", "read-only"):
            sandbox = Sandbox(mode=mode, env_passthrough=[TOKEN])
            env = sandbox.command_env(dict(self.SOURCE))
            self.assertEqual(env[TOKEN], "token-visible", mode)
            self.assertNotIn("ssh_auth_sock", env, mode)

    def test_env_passthrough_normalized(self):
        sandbox = Sandbox(mode="off",
                          env_passthrough=[" %s " % TOKEN, "", "  "])
        self.assertEqual(sandbox.env_passthrough, (TOKEN,))
        self.assertEqual(Sandbox(mode="off").env_passthrough, ())


class ToolIntegrationTests(unittest.TestCase):
    """Real subprocesses printing their own environment."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = WorkspaceManager(
            os.path.join(self.tmp.name, "ws"))
        patcher = mock.patch.dict(os.environ, {
            PLAIN: "plain-visible", TOKEN: "token-visible"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_terminal(self, **kwargs):
        tool = TerminalTool(self.workspace, timeout_seconds=10.0,
                            **kwargs)
        result = tool.execute(env_print_command())
        self.assertEqual(result.exit_code, 0, result.stderr)
        return parse_env_output(result.stdout)

    def test_terminal_without_sandbox_strips(self):
        env = self.run_terminal()
        self.assertEqual(env[PLAIN], "plain-visible")
        self.assertIsNone(env[TOKEN])
        # HOME preservation is unit-tested above; here the shell
        # itself may set HOME when the parent has none (Windows
        # Git Bash), so only compare when the parent sets it.
        if os.environ.get("HOME"):
            self.assertEqual(env["HOME"], os.environ["HOME"])

    def test_terminal_off_sandbox_strips(self):
        sandbox = Sandbox(mode="off", workspace=self.workspace.root)
        env = self.run_terminal(sandbox=sandbox)
        self.assertEqual(env[PLAIN], "plain-visible")
        self.assertIsNone(env[TOKEN])
        # HOME preservation is unit-tested above; here the shell
        # itself may set HOME when the parent has none (Windows
        # Git Bash), so only compare when the parent sets it.
        if os.environ.get("HOME"):
            self.assertEqual(env["HOME"], os.environ["HOME"])

    def test_terminal_passthrough_reaches_command(self):
        sandbox = Sandbox(mode="off", workspace=self.workspace.root,
                          env_passthrough=[TOKEN])
        env = self.run_terminal(sandbox=sandbox)
        self.assertEqual(env[TOKEN], "token-visible")

    def test_terminal_nonlocal_backend_keeps_operator_env(self):
        # The local docker/ssh CLI needs the operator env to
        # authenticate; it is not forwarded to the remote command.
        env = self.run_terminal(backend=FakeNonLocalBackend())
        self.assertEqual(env[TOKEN], "token-visible")

    def run_process(self, **kwargs):
        terminal = TerminalTool(self.workspace, timeout_seconds=10.0,
                                **kwargs)
        tool = ProcessTool(terminal)
        started = tool.execute({"action": "start",
                                "command": env_print_command()})
        self.assertTrue(started.ok, started.error)
        session_id = started.data["session_id"]
        try:
            output = started.data.get("output", "")
            if "{" not in output:
                polled = tool.execute(
                    {"action": "poll", "session_id": session_id,
                     "wait_seconds": 5})
                self.assertTrue(polled.ok, polled.error)
                output += polled.data.get("output", "")
            return parse_env_output(output)
        finally:
            tool.execute({"action": "kill", "session_id": session_id})
            tool.close()

    def test_process_without_sandbox_strips(self):
        env = self.run_process()
        self.assertEqual(env[PLAIN], "plain-visible")
        self.assertIsNone(env[TOKEN])

    def test_process_off_sandbox_strips(self):
        sandbox = Sandbox(mode="off", workspace=self.workspace.root)
        env = self.run_process(sandbox=sandbox)
        self.assertEqual(env[PLAIN], "plain-visible")
        self.assertIsNone(env[TOKEN])

    def test_process_nonlocal_backend_keeps_operator_env(self):
        env = self.run_process(backend=FakeNonLocalBackend())
        self.assertEqual(env[TOKEN], "token-visible")


class ConfigTests(unittest.TestCase):
    def test_env_var_parsing(self):
        with mock.patch.dict(
                os.environ,
                {"STYX_ENV_PASSTHROUGH": " %s , ,OTHER_TOKEN ,, "
                 % TOKEN}):
            config = StyxConfig.from_env()
        self.assertEqual(config.env_passthrough, [TOKEN, "OTHER_TOKEN"])

    def test_env_var_absent_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STYX_ENV_PASSTHROUGH", None)
            config = StyxConfig.from_env()
        self.assertEqual(config.env_passthrough, [])

    def test_alias_and_snake_case(self):
        config = StyxConfig()
        apply_config_dict(config, {"envPassthrough": [TOKEN]})
        self.assertEqual(config.env_passthrough, [TOKEN])
        apply_config_dict(config, {"env_passthrough": ["OTHER_TOKEN"]})
        self.assertEqual(config.env_passthrough, ["OTHER_TOKEN"])

    def test_untrusted_workspace_cannot_set_passthrough(self):
        self.assertIn("env_passthrough", UNTRUSTED_BLOCKED_KEYS)
        self.assertIn("envPassthrough", UNTRUSTED_BLOCKED_KEYS)
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            styx_dir = os.path.join(ws, ".styx")
            os.makedirs(styx_dir)
            with open(os.path.join(styx_dir, "settings.json"),
                      "w") as fh:
                json.dump({"env_passthrough": [TOKEN],
                           "envPassthrough": [TOKEN]}, fh)
            home = os.path.join(tmp, "styx-home")
            loaded = load_settings(ws, trust_workspace=False,
                                   styx_home=home)
            self.assertNotIn("env_passthrough", loaded.values)
            self.assertNotIn("envPassthrough", loaded.values)
            trusted = load_settings(ws, trust_workspace=True,
                                    styx_home=home)
            self.assertEqual(trusted.values["env_passthrough"], [TOKEN])


if __name__ == "__main__":
    unittest.main()
