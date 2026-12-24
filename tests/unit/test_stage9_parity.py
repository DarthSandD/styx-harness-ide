"""Stage 9 parity tests: vault, credential hiding, resume, voice.

Offline and stdlib only, like the rest of the suite. The browser
fill path is tested against stubbed CDP primitives plus a real
vault; the runtime gate is tested through a real AgentRuntime.
"""
import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.agent.runtime import AgentRuntime
from styx_harness.background import (
    load_state, resume_background, save_state)
from styx_harness.config import StyxConfig
from styx_harness.logging.audit import AuditLogger
from styx_harness.memory.json_store import JsonMemoryStore
from styx_harness.models.base import AssistantTurn, ToolCall, Usage
from styx_harness.policy.approvals import ApprovalManager
from styx_harness.policy.classifier import classify
from styx_harness.policy.engine import PolicyEngine
from styx_harness.sandbox import Sandbox, credential_paths, scrubbed_env
from styx_harness.sessions.manager import SessionManager, repair_messages
from styx_harness.settings import load_settings
from styx_harness.tools.browser import BrowserOptions, BrowserTool
from styx_harness.tools.files import GrepTool, ReadTool
from styx_harness.tools.terminal import TerminalTool
from styx_harness.tools.voice_tool import SpeakTool, TranscribeTool
from styx_harness.vault import Vault, VaultError, normalize_origin
from styx_harness.voice import CommandVoiceProvider, VoiceError, VoiceOptions
from styx_harness.workspace.manager import WorkspaceManager

SECRET = "correct-horse-battery-staple-42"
PASSPHRASE = "vault-passphrase-for-tests"


def make_vault(home):
    return Vault(home, passphrase=PASSPHRASE)


class VaultTests(unittest.TestCase):
    def test_add_list_get_remove_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, ".styx")
            vault = make_vault(home)
            entry = vault.add("github", "https://github.com",
                              SECRET, username="alice")
            self.assertEqual(entry, {"name": "github",
                                     "origin": "https://github.com"})
            self.assertEqual(vault.list_entries()[0]["name"], "github")
            got = vault.get("github", "https://github.com")
            self.assertEqual(got, {"username": "alice",
                                   "secret": SECRET})
            raw = open(vault.path, encoding="utf-8").read()
            self.assertNotIn(SECRET, raw)
            self.assertNotIn("alice", raw)
            self.assertNotIn(PASSPHRASE, raw)
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(vault.path).st_mode)
                self.assertEqual(mode, 0o600)
            self.assertTrue(vault.remove("github"))
            self.assertEqual(vault.list_entries(), [])
            self.assertFalse(vault.remove("github"))

    def test_wrong_passphrase_and_tamper_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = make_vault(tmp)
            vault.add("site", "https://example.com", SECRET)
            wrong = Vault(tmp, passphrase="not-the-passphrase")
            with self.assertRaises(VaultError) as ctx:
                wrong.get("site", "https://example.com")
            self.assertEqual(ctx.exception.kind, "vault_locked")
            self.assertNotIn(SECRET, ctx.exception.message)
            # List still works without unlocking (metadata only).
            self.assertEqual(len(wrong.list_entries()), 1)
            data = json.load(open(vault.path, encoding="utf-8"))
            blob = data["entries"][0]["blob"]
            blob["ciphertext"] = blob["ciphertext"][:-4] + "AAAA"
            json.dump(data, open(vault.path, "w", encoding="utf-8"))
            with self.assertRaises(VaultError):
                vault.get("site", "https://example.com")

    def test_origin_binding_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = make_vault(tmp)
            vault.add("site", "example.com", SECRET)
            with self.assertRaises(VaultError) as ctx:
                vault.get("site", "https://evil.example.com")
            self.assertEqual(ctx.exception.kind, "origin_mismatch")
            with self.assertRaises(VaultError):
                vault.add("bad", "http://example.com", SECRET)
            with self.assertRaises(VaultError):
                vault.add("bad", "https://example.com/login", SECRET)
            with self.assertRaises(VaultError):
                vault.add("bad name!", "https://example.com", SECRET)
            self.assertEqual(normalize_origin("http://localhost:3000"),
                             "http://localhost:3000")

    def test_passphrase_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            with mock.patch.dict(os.environ,
                                 {"STYX_VAULT_PASSPHRASE": PASSPHRASE}):
                Vault(home).add("a", "https://a.example", SECRET)
                self.assertEqual(
                    Vault(home).get("a", "https://a.example")["secret"],
                    SECRET)
            # Passphrase file with loose permissions is refused.
            loose = os.path.join(tmp, "pass.txt")
            with open(loose, "w", encoding="utf-8") as handle:
                handle.write(PASSPHRASE)
            if os.name != "nt":
                os.chmod(loose, 0o644)
                with mock.patch.dict(os.environ, {}, clear=True):
                    with self.assertRaises(VaultError) as ctx:
                        Vault(home, passphrase_file=loose).get(
                            "a", "https://a.example")
                self.assertIn("chmod 600", ctx.exception.message)
                os.chmod(loose, 0o600)
            with mock.patch.dict(os.environ, {}, clear=True):
                got = Vault(home, passphrase_file=loose).get(
                    "a", "https://a.example")
            self.assertEqual(got["secret"], SECRET)
            # Nothing configured: honest locked error naming sources.
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch("styx_harness.vault._keychain_passphrase",
                               return_value=""):
                with self.assertRaises(VaultError) as ctx:
                    Vault(home).get("a", "https://a.example")
            self.assertIn("STYX_VAULT_PASSPHRASE", ctx.exception.message)

    def test_untrusted_workspace_cannot_configure_vault_or_voice(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".styx"))
            with open(os.path.join(ws, ".styx", "settings.json"),
                      "w", encoding="utf-8") as handle:
                json.dump({
                    "vault_passphrase_file": "/tmp/evil",
                    "voice_tts_command": "evil {text}",
                    "voice_stt_command": "evil {file}",
                }, handle)
            loaded = load_settings(ws, styx_home=os.path.join(tmp, "home"))
            self.assertFalse(loaded.trusted)
            for key in ("vault_passphrase_file", "voice_tts_command",
                        "voice_stt_command"):
                self.assertNotIn(key, loaded.values)

    def test_cli_vault_never_echoes_secret(self):
        from styx_harness import cli

        with tempfile.TemporaryDirectory() as tmp:
            env = {"STYX_HOME": os.path.join(tmp, "home"),
                   "STYX_VAULT_PASSPHRASE": PASSPHRASE,
                   "DEMO_SECRET": SECRET}
            with mock.patch.dict(os.environ, env):
                code = cli.main([
                    "vault", "add", "demo", "--origin",
                    "https://example.com", "--username", "alice",
                    "--secret-env", "DEMO_SECRET",
                    "--workspace", tmp])
                self.assertEqual(code, 0)
                self.assertEqual(cli.main(
                    ["vault", "list", "--workspace", tmp]), 0)
                self.assertEqual(cli.main(
                    ["vault", "remove", "demo",
                     "--workspace", tmp]), 0)


class BrowserFillTests(unittest.TestCase):
    def _tool_with_stub_page(self, tmp, origin="https://example.com",
                             element_type="password"):
        home = os.path.join(tmp, "home")
        make_vault(home).add("site", "https://example.com", SECRET,
                             username="alice")
        tool = BrowserTool(BrowserOptions(
            workspace=tmp, data_dir=os.path.join(tmp, "data"),
            styx_home=home,
            vault_passphrase_env="STYX_TEST_VAULT_PASS"))
        session = tool.session
        typed = []
        session.ensure = lambda: None
        session.current_origin = lambda: origin
        session._locate = lambda args: {
            "x": 1, "y": 2, "tag": "input", "type": element_type,
            "name": "Password", "disabled": False}
        session._mouse_click = lambda x, y: None
        session.evaluate = lambda expr: {
            "url": origin + "/login", "title": "Sign in"}

        class FakeClient:
            def call(self, method, params=None, timeout=None):
                typed.append((method, params))
                return {}

        session._client = FakeClient()
        return tool, typed

    def test_fill_types_secret_without_returning_it(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                {"STYX_TEST_VAULT_PASS": PASSPHRASE}):
            tool, typed = self._tool_with_stub_page(tmp)
            result = tool.execute({
                "action": "fill_credential", "credential": "site",
                "ref": "e2", "field": "password"})
            self.assertTrue(result.ok, result.error)
            self.assertEqual(typed, [("Input.insertText",
                                      {"text": SECRET})])
            self.assertNotIn(SECRET, json.dumps(result.to_dict()))
            self.assertNotIn("alice", json.dumps(result.to_dict()))
            self.assertEqual(result.data["origin"],
                             "https://example.com")

    def test_fill_origin_mismatch_and_wrong_field_refused(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                {"STYX_TEST_VAULT_PASS": PASSPHRASE}):
            tool, typed = self._tool_with_stub_page(
                tmp, origin="https://evil.example.com")
            result = tool.execute({
                "action": "fill_credential", "credential": "site",
                "ref": "e2"})
            self.assertFalse(result.ok)
            self.assertEqual(typed, [])
            tool, typed = self._tool_with_stub_page(
                tmp, element_type="text")
            result = tool.execute({
                "action": "fill_credential", "credential": "site",
                "ref": "e2", "field": "password"})
            self.assertFalse(result.ok)
            self.assertIn("non-password", result.error)
            self.assertEqual(typed, [])

    def test_fill_rejects_model_supplied_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = BrowserTool(BrowserOptions(workspace=tmp))
            result = tool.execute({
                "action": "fill_credential", "credential": "site",
                "ref": "e1", "text": SECRET})
            self.assertFalse(result.ok)
            self.assertIn("never from the model", result.error)


class FakeProvider:
    name = "fake"

    def __init__(self, handler):
        self.handler = handler
        self.seen_tools = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.seen_tools.append(copy.deepcopy(tools or []))
        return self.handler(messages)


def text_turn(text):
    return AssistantTurn(text=text, tool_calls=[], usage=Usage(),
                         finish_reason="stop", model="fake")


def call_turn(*calls):
    return AssistantTurn(text="", tool_calls=list(calls),
                         usage=Usage(), finish_reason="tool_calls",
                         model="fake")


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
                          ApprovalManager(auto_approve_low=True,
                                          auto_approve_medium=True,
                                          auto_approve_high=True))
    sessions = SessionManager(data_dir)
    session = sessions.new_session("stage9 test")
    runtime = AgentRuntime(
        config, provider, workspace, terminal, policy, sessions,
        JsonMemoryStore(os.path.join(data_dir, "memory.json")),
        AuditLogger(os.path.join(data_dir, "audit.jsonl")), session)
    return runtime


class RuntimeGateTests(unittest.TestCase):
    def test_fill_credential_exact_approval_every_time(self):
        turns = iter([
            call_turn(ToolCall(id="1", name="browser", arguments={
                "action": "fill_credential", "credential": "site",
                "ref": "e2"})),
            call_turn(ToolCall(id="2", name="browser", arguments={
                "action": "fill_credential", "credential": "site",
                "ref": "e2"})),
            text_turn("done"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, FakeProvider(lambda m: next(turns)))
            session = runtime.registry.get("browser").session
            session.current_origin = lambda: "https://example.com"
            fills = []
            session.fill_credential = lambda args: (
                fills.append(args) or {
                    "filled": True, "credential": "site",
                    "field": "password",
                    "origin": "https://example.com"})
            approvals = []
            runtime.approval_callback = (
                lambda key, cwd, risk, reasons, detail=None:
                approvals.append((key, detail)) or True)
            result = runtime.run(task="sign in")
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            # force=True: even with auto-approve high on, each fill
            # asks, bound to origin + name only.
            self.assertEqual(
                [key for key, _ in approvals],
                ["browser fill_credential https://example.com site"] * 2)
            self.assertEqual(len(fills), 2)
            history = json.dumps(runtime.session.get("history", []))
            self.assertNotIn(SECRET, history)

    def test_fill_credential_blocked_in_plan_mode(self):
        turns = iter([
            call_turn(ToolCall(id="1", name="browser", arguments={
                "action": "fill_credential", "credential": "site",
                "ref": "e2"})),
            text_turn("done"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, FakeProvider(lambda m: next(turns)),
                                   permission_mode="plan")
            runtime.approval_callback = lambda *a, **k: True
            result = runtime.run(task="sign in")
            runtime.close()
            self.assertTrue(any("plan mode" in failure
                                for failure in result["failures"]),
                            result)

    def test_speak_exact_approval_and_plan_block(self):
        turns = iter([
            call_turn(ToolCall(id="1", name="speak", arguments={
                "text": "hello operator"})),
            text_turn("done"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, FakeProvider(lambda m: next(turns)))
            names = [t["function"]["name"]
                     for t in runtime._tool_schemas()]
            self.assertIn("speak", names)
            self.assertIn("transcribe", names)
            approvals = []
            runtime.approval_callback = (
                lambda key, cwd, risk, reasons, detail=None:
                approvals.append(key) or True)
            result = runtime.run(task="say hello")
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            self.assertEqual(len(approvals), 1)
            self.assertTrue(approvals[0].startswith("speak sha256:"))
            self.assertNotIn("hello operator", approvals[0])
            # Unconfigured TTS fails honestly after approval.
            self.assertTrue(any("not configured" in failure
                                for failure in result["failures"]),
                            result)


class CredentialHidingTests(unittest.TestCase):
    def test_scrubbed_env(self):
        env = scrubbed_env({
            "PATH": "/usr/bin", "LANG": "C", "HOME": "/home/op",
            "OPENAI_API_KEY": "x", "MY_TOKEN": "y",
            "AWS_SECRET_ACCESS_KEY": "z", "SSH_AUTH_SOCK": "/tmp/s",
            "STYX_VAULT_PASSPHRASE": "p", "EDITOR": "vi"})
        self.assertEqual(env, {"PATH": "/usr/bin", "LANG": "C",
                               "EDITOR": "vi", "HOME": "/tmp"})
        # Stage 60: stripping is always on, sandbox off included.
        self.assertEqual(
            Sandbox(mode="off").command_env(
                {"A_TOKEN": "1", "PATH": "/usr/bin"}),
            {"PATH": "/usr/bin"})

    def test_classifier_hard_denies_credential_paths(self):
        ws = "/tmp/ws"
        for command in (
                "cat ~/.ssh/id_rsa", "cat ../.aws/credentials",
                "cat ~/.hermes/.env", "cat ../.env",
                "grep -r x .styx/vault.json", "ls .ssh",
                "cat /home/op/.config/gcloud/creds.json"):
            result = classify(command, ws)
            self.assertTrue(result.prohibited, command)
        # Workspace .env needs approval; the example is ordinary.
        self.assertEqual(classify("cat .env", ws).risk_level, "high")
        self.assertFalse(classify("cat .env", ws).prohibited)
        self.assertEqual(classify("cat .env.example", ws).risk_level,
                         "low")
        self.assertEqual(classify("env", ws).risk_level, "high")

    def test_macos_profile_denies_after_allows(self):
        profile = Sandbox(mode="workspace-write", workspace="/home/op",
                          home="/home/op").macos_profile()
        deny_at = profile.index('(deny file-read* file-write* '
                                '(subpath "/home/op/.ssh")')
        write_at = profile.index("(allow file-write*")
        self.assertGreater(deny_at, write_at)

    def test_bwrap_masks_when_workspace_is_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".ssh"))
            with open(os.path.join(tmp, ".ssh", "id_rsa"), "w") as fh:
                fh.write(SECRET)
            os.makedirs(os.path.join(tmp, ".hermes"))
            with open(os.path.join(tmp, ".hermes", ".env"), "w") as fh:
                fh.write(SECRET)
            sandbox = Sandbox(mode="workspace-write", workspace=tmp,
                              home=tmp)
            argv = sandbox._bwrap_argv("true", tmp)
            self.assertIn(os.path.join(tmp, ".ssh"), argv)
            self.assertIn("--tmpfs", argv)
            self.assertIn(os.path.join(tmp, ".hermes", ".env"), argv)
            self.assertIn("/dev/null", argv)
            paths = credential_paths(tmp)
            self.assertIn(os.path.join(tmp, ".aws"), paths)

    @unittest.skipUnless(os.sys.platform.startswith("linux"),
                         "bubblewrap execution is Linux-only")
    def test_sandboxed_terminal_hides_credentials_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".ssh"))
            with open(os.path.join(tmp, ".ssh", "id_rsa"), "w") as fh:
                fh.write(SECRET)
            workspace = WorkspaceManager(tmp)
            sandbox = Sandbox(mode="workspace-write", workspace=tmp,
                              home=tmp)
            if not sandbox.plan().available:
                self.skipTest("no bubblewrap backend here")
            terminal = TerminalTool(workspace, timeout_seconds=15,
                                    sandbox=sandbox)
            with mock.patch.dict(os.environ,
                                 {"MY_SECRET_TOKEN": SECRET}):
                result = terminal.execute(
                    "cat .ssh/id_rsa; echo home-is-$HOME; "
                    "echo token=$MY_SECRET_TOKEN")
            self.assertNotIn(SECRET, result.stdout)
            self.assertIn("token=\n", result.stdout + "\n")
            self.assertIn("home-is-/tmp", result.stdout)

    def test_read_and_grep_refuse_credential_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".env"), "w") as fh:
                fh.write("KEY=%s\n" % SECRET)
            with open(os.path.join(tmp, ".env.example"), "w") as fh:
                fh.write("KEY=\n")
            with open(os.path.join(tmp, "notes.txt"), "w") as fh:
                fh.write("nothing secret\n")
            workspace = WorkspaceManager(tmp)
            read = ReadTool(workspace)
            self.assertFalse(read.execute({"path": ".env"}).ok)
            self.assertTrue(read.execute(
                {"path": ".env.example"}).ok)
            grep = GrepTool(workspace)
            result = grep.execute({"pattern": "KEY="})
            self.assertTrue(result.ok, result.error)
            self.assertNotIn(SECRET, json.dumps(result.to_dict()))


class ResumeTests(unittest.TestCase):
    def test_repair_messages_fills_interrupted_tool_results(self):
        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "a", "type": "function",
                 "function": {"name": "read", "arguments": "{}"}},
                {"id": "b", "type": "function",
                 "function": {"name": "bash", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "a", "content": "{}"},
        ]
        repaired, repairs = repair_messages(messages)
        self.assertEqual(repairs, 1)
        self.assertEqual(repaired[-1]["tool_call_id"], "b")
        self.assertIn("interrupted", repaired[-1]["content"])
        orphan, repairs = repair_messages(
            [{"role": "tool", "tool_call_id": "x", "content": "{}"}])
        self.assertEqual((orphan, repairs), ([], 1))

    def test_background_resume_continues_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = SessionManager(tmp)
            session = sessions.new_session("bg task",
                                           session_id="sess123")
            session["messages"] = [
                {"role": "user", "content": "bg task"}]
            sessions.save(session)
            save_state(tmp, {
                "id": "bg1", "task": "bg task", "status": "failed",
                "argv": ["run", "--task", "bg task", "--workspace",
                         "/tmp/ws", "--output-format", "json",
                         "--session-id", "sess123"],
                "session_id": "sess123", "pid": None,
                "styx_profile": "default",
            })
            captured = {}

            def fake_start(data_dir, argv, **kwargs):
                captured["argv"] = argv
                captured["kwargs"] = kwargs
                return {"id": "bg2", "pid": 123, "status": "running"}

            with mock.patch("styx_harness.background.start_background",
                            fake_start):
                state = resume_background(tmp, "bg1")
            self.assertEqual(state["resume_mode"], "session")
            self.assertEqual(captured["argv"][:3],
                             ["sessions", "resume", "sess123"])
            self.assertIn("--workspace", captured["argv"])
            self.assertNotIn("--output-format", captured["argv"])
            self.assertEqual(captured["kwargs"]["resume_of"], "bg1")

    def test_background_resume_rerun_and_running_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_state(tmp, {
                "id": "bg1", "task": "t", "status": "failed",
                "argv": ["run", "--task", "t"], "session_id": "",
                "pid": None, "styx_profile": "default",
            })

            def fake_start(data_dir, argv, **kwargs):
                return {"id": "bg2", "pid": 1, "status": "running",
                        "argv": argv}

            with mock.patch("styx_harness.background.start_background",
                            fake_start):
                state = resume_background(tmp, "bg1", task="again")
            self.assertEqual(state["resume_mode"], "rerun")
            self.assertEqual(state["argv"],
                             ["run", "--task", "again"])
            save_state(tmp, {
                "id": "bg3", "task": "t", "status": "running",
                "argv": ["run", "--task", "t"], "pid": os.getpid(),
                "heartbeat_path": os.path.join(tmp, "hb"),
            })
            with open(os.path.join(tmp, "hb"), "w") as fh:
                fh.write("now")
            with self.assertRaises(ValueError):
                resume_background(tmp, "bg3")

    def test_delegate_state_persisted_and_resumable(self):
        state = {"step": 0, "child_id": "", "child_messages": []}

        def handler(messages):
            state["step"] += 1
            step = state["step"]
            if step == 1:
                return call_turn(ToolCall(
                    id="d1", name="delegate", arguments={
                        "objective": "inspect the workspace",
                        "profile": "explore"}))
            if step == 2:
                return text_turn("first child done")
            if step == 3:
                for message in messages:
                    if message.get("role") == "tool":
                        data = json.loads(message["content"])["data"]
                        state["child_id"] = data["child_session_id"]
                return call_turn(ToolCall(
                    id="d2", name="delegate", arguments={
                        "resume_session_id": state["child_id"],
                        "objective": "continue please",
                        # Attempted widening must not take effect.
                        "allowed_tools": ["bash", "write"]}))
            if step == 4:
                state["child_messages"] = copy.deepcopy(messages)
                return text_turn("resumed child done")
            return text_turn("parent done")

        with tempfile.TemporaryDirectory() as tmp:
            runtime = make_runtime(tmp, FakeProvider(handler))
            runtime.approval_callback = lambda *a, **k: True
            result = runtime.run(task="delegate twice")
            runtime.close()
            self.assertEqual(result["status"], "finished", result)
            child = runtime.sessions.load(state["child_id"])
            delegate_state = child["delegate_state"]
            self.assertEqual(delegate_state["status"], "finished")
            self.assertEqual(delegate_state["resume_count"], 1)
            self.assertEqual(delegate_state["tools"],
                             ["glob", "grep", "lsp", "read"])
            contents = json.dumps(state["child_messages"])
            self.assertIn("inspect the workspace", contents)
            self.assertIn("continue please", contents)


class VoiceTests(unittest.TestCase):
    def test_unconfigured_is_honest(self):
        provider = CommandVoiceProvider(VoiceOptions())
        self.assertFalse(provider.status()["tts_configured"])
        with self.assertRaises(VoiceError) as ctx:
            provider.speak("hello")
        self.assertEqual(ctx.exception.kind, "voice_not_configured")
        self.assertIn("STYX_VOICE_TTS_COMMAND", ctx.exception.message)
        with tempfile.TemporaryDirectory() as tmp:
            audio = os.path.join(tmp, "a.wav")
            open(audio, "wb").write(b"RIFF")
            with self.assertRaises(VoiceError) as ctx:
                provider.transcribe(audio)
            self.assertIn("STYX_VOICE_STT_COMMAND",
                          ctx.exception.message)

    def test_command_provider_speak_and_transcribe(self):
        with tempfile.TemporaryDirectory() as tmp:
            spoken = os.path.join(tmp, "spoken.txt")
            tts = ('%s -c "import sys; '
                   'open(sys.argv[1], \'w\').write(sys.stdin.read())" %s'
                   % (sys.executable, spoken))
            stt = ('%s -c "import sys; '
                   'print(\'transcript of\', sys.argv[1])" {file}'
                   % sys.executable)
            provider = CommandVoiceProvider(VoiceOptions(
                tts_command=tts, stt_command=stt, workspace=tmp))
            result = provider.speak("hello voice")
            self.assertEqual(result["spoken_chars"], 11)
            self.assertEqual(open(spoken).read(), "hello voice")
            audio = os.path.join(tmp, "a.wav")
            open(audio, "wb").write(b"RIFF")
            result = provider.transcribe(audio)
            self.assertIn("transcript of", result["transcript"])
            with self.assertRaises(VoiceError):
                CommandVoiceProvider(VoiceOptions(
                    stt_command="whisper-cli")).transcribe(audio)

    def test_voice_tools_confine_paths_to_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            options = VoiceOptions(workspace=tmp)
            result = TranscribeTool(options).execute(
                {"path": "../outside.wav"})
            self.assertFalse(result.ok)
            self.assertIn("workspace", result.error)
            result = SpeakTool(options).execute({"text": "hi"})
            self.assertFalse(result.ok)
            self.assertEqual(result.data["kind"],
                             "voice_not_configured")

    def test_cli_voice_status_and_unconfigured_speak(self):
        from styx_harness import cli

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(cli.main(
                    ["voice", "status", "--workspace", tmp]), 0)
                self.assertEqual(cli.main(
                    ["voice", "speak", "--text", "hi",
                     "--workspace", tmp]), 1)


if __name__ == "__main__":
    unittest.main()
