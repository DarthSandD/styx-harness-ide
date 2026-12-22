"""Stage 56: sandbox filesystem ask paths (CC 2.1.354 parity)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.config import StyxConfig, apply_config_dict
from styx_harness.sandbox import (
    Sandbox, _posix_path, load_always_approved, parse_ask_paths,
    record_always_approved)
from styx_harness.settings import load_settings

HAS_BWRAP = sys.platform.startswith("linux") and shutil.which("bwrap")


class AskBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = os.path.join(self.tmp.name, "ws")
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(os.path.join(self.ws, "notes"))
        os.makedirs(self.home)
        with open(os.path.join(self.ws, "notes", "a.txt"), "w") as fh:
            fh.write("secret-ish\n")


class TestParse(AskBase):
    def test_string_and_object_entries(self):
        entries, warnings = parse_ask_paths(
            ["notes",
             {"path": "~/Reports", "access": "write",
              "reason": "quarterly", "yesLasts": "always"},
             "/abs/path/"],
            workspace=self.ws, home=self.home)
        self.assertEqual(warnings, [])
        self.assertEqual(entries[0].path, os.path.join(self.ws, "notes"))
        self.assertEqual(entries[0].access, "read")
        self.assertEqual(entries[0].yes_lasts, "session")
        self.assertEqual(entries[1].path,
                         os.path.join(self.home, "Reports"))
        self.assertEqual(entries[1].access, "write")
        self.assertEqual(entries[1].reason, "quarterly")
        self.assertEqual(entries[1].yes_lasts, "always")
        self.assertEqual(entries[2].path,
                         os.path.abspath("/abs/path"))

    def test_malformed_entries_warn_and_skip(self):
        entries, warnings = parse_ask_paths(
            [{"path": "x", "access": "execute"},
             {"path": "y", "yesLasts": "forever"},
             {"access": "read"}, 42, ""],
            workspace=self.ws, home=self.home)
        self.assertEqual(entries, [])
        self.assertEqual(len(warnings), 5)

    def test_duplicates_collapse(self):
        entries, _ = parse_ask_paths(
            ["notes", "./notes", os.path.join(self.ws, "notes")],
            workspace=self.ws, home=self.home)
        self.assertEqual(len(entries), 1)


class TestEnforcement(AskBase):
    def sandbox(self, entries, approved=(), mode="workspace-write"):
        parsed, warnings = parse_ask_paths(
            entries, workspace=self.ws, home=self.home)
        self.assertEqual(warnings, [])
        return Sandbox(mode=mode, workspace=self.ws, home=self.home,
                       ask_paths=parsed, approved_ask_paths=approved)

    def test_pending_inside_workspace_masked_in_argv(self):
        box = self.sandbox(["notes"])
        argv = box._ask_path_args()
        self.assertIn("--tmpfs", argv)
        self.assertIn(os.path.join(self.ws, "notes"), argv)

    def test_write_only_pending_remounted_read_only(self):
        box = self.sandbox([{"path": "notes", "access": "write"}])
        argv = box._ask_path_args()
        self.assertEqual(argv[:1], ["--ro-bind"])
        self.assertNotIn("--tmpfs", argv)

    def test_approved_inside_workspace_needs_no_mask(self):
        target = os.path.join(self.ws, "notes")
        box = self.sandbox(["notes"], approved=[target])
        self.assertEqual(box._ask_path_args(), [])
        self.assertEqual(box.pending_ask_paths(), [])

    def test_approved_outside_bound_in_pending_outside_absent(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        pending = self.sandbox([outside])
        self.assertEqual(pending._ask_path_args(), [])
        approved = self.sandbox([outside], approved=[outside])
        self.assertEqual(approved._ask_path_args(),
                         ["--bind", outside, outside])
        readonly = self.sandbox([outside], approved=[outside],
                                mode="read-only")
        self.assertEqual(readonly._ask_path_args(),
                         ["--ro-bind", outside, outside])

    def test_credential_mask_wins_over_approved_ask(self):
        ssh = os.path.join(self.home, ".ssh")
        os.makedirs(ssh)
        box = Sandbox(mode="workspace-write", workspace=self.home,
                      home=self.home,
                      ask_paths=parse_ask_paths(
                          [ssh], workspace=self.home,
                          home=self.home)[0],
                      approved_ask_paths=[ssh])
        argv = box._bwrap_argv("true", self.home)
        # Credential tmpfs mask is present even though approved.
        self.assertIn(ssh, argv)
        self.assertIn("--tmpfs", argv)

    def test_macos_profile_pending_deny_and_credential_last(self):
        box = self.sandbox(["notes"])
        profile = box.macos_profile()
        notes = _posix_path(os.path.join(self.ws, "notes"))
        self.assertIn('(deny file-read* file-write* (subpath "%s")'
                      % notes, profile)
        ssh = _posix_path(os.path.join(self.home, ".ssh"))
        self.assertLess(profile.index(notes), profile.index(ssh))

    def test_macos_profile_write_only_and_approved(self):
        box = self.sandbox([{"path": "notes", "access": "write"}])
        self.assertIn("(deny file-write*", box.macos_profile())
        target = os.path.join(self.ws, "notes")
        approved = self.sandbox(["notes"], approved=[target])
        target = _posix_path(target)
        profile = approved.macos_profile()
        self.assertIn('(allow file-read* (subpath "%s")' % target,
                      profile)
        self.assertNotIn('(deny file-read* file-write* (subpath "%s")'
                         % target, profile)

    def test_command_detection_forms(self):
        box = self.sandbox(["notes", "~/Reports"])
        self.assertEqual(
            [e.path for e in box.ask_paths_in_command("cat notes/a.txt")],
            [os.path.join(self.ws, "notes")])
        self.assertEqual(
            len(box.ask_paths_in_command("ls ~/Reports")), 1)
        self.assertEqual(box.ask_paths_in_command("ls src"), [])
        box.approve_ask_path(os.path.join(self.ws, "notes"))
        self.assertEqual(box.ask_paths_in_command("cat notes/a.txt"), [])

    def test_off_mode_has_no_pending(self):
        box = self.sandbox(["notes"], mode="off")
        self.assertEqual(box.pending_ask_paths(), [])
        self.assertEqual(box.ask_paths_in_command("cat notes/a.txt"), [])

    @unittest.skipUnless(HAS_BWRAP, "bubblewrap not on PATH")
    def test_real_bwrap_masks_pending_and_opens_approved(self):
        import subprocess

        box = self.sandbox(["notes"])
        argv = box.wrap("cat notes/a.txt", self.ws)
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=30)
        self.assertNotIn("secret-ish", result.stdout)
        box.approve_ask_path(os.path.join(self.ws, "notes"))
        argv = box.wrap("cat notes/a.txt", self.ws)
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=30)
        self.assertIn("secret-ish", result.stdout)


class TestPersistenceAndConfig(AskBase):
    def test_always_approved_round_trip(self):
        data = os.path.join(self.tmp.name, "data")
        self.assertEqual(load_always_approved(data), [])
        self.assertTrue(record_always_approved(data, os.path.abspath("/x/y")))
        self.assertTrue(record_always_approved(data, os.path.abspath("/x/y")))
        self.assertEqual(load_always_approved(data),
                         [os.path.abspath("/x/y")])
        with open(os.path.join(data, "sandbox-ask-allow.json"),
                  "w") as fh:
            fh.write("not json")
        self.assertEqual(load_always_approved(data), [])

    def test_config_shapes(self):
        config = StyxConfig()
        apply_config_dict(config, {"sandbox": {
            "mode": "workspace-write",
            "filesystem": {"ask": ["~/Notes"]}}})
        self.assertEqual(config.sandbox, "workspace-write")
        self.assertEqual(config.sandbox_ask_paths, ["~/Notes"])
        apply_config_dict(config, {"sandboxAskPaths": ["/a"]})
        self.assertEqual(config.sandbox_ask_paths, ["/a"])

    def test_untrusted_workspace_cannot_list_ask_paths(self):
        styx_dir = os.path.join(self.ws, ".styx")
        os.makedirs(styx_dir)
        with open(os.path.join(styx_dir, "settings.json"), "w") as fh:
            json.dump({"sandbox_ask_paths": ["/etc"],
                       "sandbox": {"filesystem": {"ask": ["/etc"]}}}, fh)
        loaded = load_settings(
            self.ws, trust_workspace=False,
            styx_home=os.path.join(self.tmp.name, "styx-home"))
        self.assertNotIn("sandbox_ask_paths", loaded.values)
        self.assertNotIn("sandbox", loaded.values)
        trusted = load_settings(
            self.ws, trust_workspace=True,
            styx_home=os.path.join(self.tmp.name, "styx-home"))
        self.assertEqual(trusted.values["sandbox_ask_paths"], ["/etc"])


class TestRuntimeGate(AskBase):
    def make_runtime(self, approval_callback=None):
        from styx_harness.agent.runtime import AgentRuntime
        from styx_harness.logging.audit import AuditLogger
        from styx_harness.memory.json_store import JsonMemoryStore
        from styx_harness.policy.approvals import ApprovalManager
        from styx_harness.policy.engine import PolicyEngine
        from styx_harness.sessions.manager import SessionManager
        from styx_harness.tools.terminal import TerminalTool
        from styx_harness.workspace.manager import WorkspaceManager

        data = os.path.join(self.tmp.name, "data")
        config = StyxConfig(workspace=self.ws, data_dir=data,
                            provider="fake", model="fake",
                            sandbox="workspace-write",
                            sandbox_ask_paths=[
                                {"path": "notes", "reason": "diary",
                                 "yesLasts": "always"}])
        workspace = WorkspaceManager(self.ws)
        parsed, _ = parse_ask_paths(config.sandbox_ask_paths,
                                    workspace=self.ws, home=self.home)
        sandbox = Sandbox(mode="workspace-write", workspace=self.ws,
                          home=self.home, ask_paths=parsed)
        terminal = TerminalTool(workspace, timeout_seconds=5.0,
                                sandbox=sandbox)
        approvals = ApprovalManager(auto_approve_low=True)
        policy = PolicyEngine(workspace.root, approvals)
        sessions = SessionManager(data)
        session = sessions.new_session("ask gate test")
        runtime = AgentRuntime(
            config, object(), workspace, terminal, policy, sessions,
            JsonMemoryStore(os.path.join(data, "memory.json")),
            AuditLogger(os.path.join(data, "audit.jsonl")), session)
        if approval_callback is not None:
            runtime.approval_callback = approval_callback
        return runtime, data

    def call(self):
        return {"id": "t1", "name": "bash",
                "arguments": {"command": "cat notes/a.txt"}}

    def test_headless_blocks_naming_path(self):
        runtime, _ = self.make_runtime()
        allowed, outcome, error = runtime._sandbox_ask_gate(
            self.call(), "cat notes/a.txt")
        self.assertFalse(allowed)
        self.assertEqual(outcome, "blocked")
        self.assertIn("notes", error)

    def test_approval_lifts_and_persists_always(self):
        asked = []
        runtime, data = self.make_runtime(
            approval_callback=lambda *a: asked.append(a) or True)
        allowed, _, _ = runtime._sandbox_ask_gate(
            self.call(), "cat notes/a.txt")
        self.assertTrue(allowed)
        self.assertIn("diary", asked[0][3])
        self.assertEqual(runtime.terminal.sandbox.pending_ask_paths(), [])
        self.assertEqual(load_always_approved(data),
                         [os.path.join(self.ws, "notes")])
        # Second command naming it does not prompt again.
        allowed, _, _ = runtime._sandbox_ask_gate(
            self.call(), "cat notes/a.txt")
        self.assertTrue(allowed)
        self.assertEqual(len(asked), 1)

    def test_rejection_blocks(self):
        runtime, _ = self.make_runtime(
            approval_callback=lambda *a: False)
        allowed, outcome, _ = runtime._sandbox_ask_gate(
            self.call(), "cat notes/a.txt")
        self.assertFalse(allowed)
        self.assertEqual(outcome, "rejected")


if __name__ == "__main__":
    unittest.main()
