"""Checkpoint shadow-git and sandbox dial tests."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness import checkpoints as checkpoints_module
from styx_harness import sandbox as sandbox_module
from styx_harness.checkpoints import CheckpointError, CheckpointManager
from styx_harness.sandbox import MODES, Sandbox, SandboxUnavailable

HAS_GIT = shutil.which("git") is not None
HAS_BWRAP = sys.platform.startswith("linux") and shutil.which("bwrap") is not None


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


@unittest.skipUnless(HAS_GIT, "git not on PATH")
class TestCheckpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = os.path.join(self.tmp.name, "ws")
        self.data = os.path.join(self.tmp.name, "data")
        os.makedirs(self.ws)
        self.manager = CheckpointManager(self.ws, self.data)

    def test_snapshot_list_restore_round_trip(self):
        write(os.path.join(self.ws, "a.txt"), "original\n")
        first = self.manager.snapshot("first")
        self.assertIsNotNone(first)
        self.assertEqual(len(first.id), 40)
        self.assertEqual(first.label, "first")
        self.assertEqual(first.files, 1)
        self.assertIn("T", first.created_at)
        self.assertEqual(self.manager.last_error, "")

        write(os.path.join(self.ws, "a.txt"), "changed\n")
        write(os.path.join(self.ws, "sub", "b.txt"), "new\n")
        second = self.manager.snapshot("second")
        self.assertEqual(second.files, 2)

        listed = self.manager.list()
        self.assertEqual([cp.id for cp in listed], [second.id, first.id])
        self.assertEqual([cp.label for cp in listed], ["second", "first"])

        result = self.manager.restore(first.id)
        self.assertEqual(result["restored"], first.id)
        self.assertEqual(result["deleted"], ["sub/b.txt"])
        self.assertEqual(read(os.path.join(self.ws, "a.txt")), "original\n")
        self.assertFalse(os.path.exists(os.path.join(self.ws, "sub", "b.txt")))
        # The emptied directory is pruned, later checkpoints stay listed.
        self.assertFalse(os.path.exists(os.path.join(self.ws, "sub")))
        self.assertEqual([cp.id for cp in self.manager.list()],
                         [second.id, first.id])

        # Restoring forward again brings the later state back.
        self.manager.restore(second.id)
        self.assertEqual(read(os.path.join(self.ws, "a.txt")), "changed\n")
        self.assertEqual(read(os.path.join(self.ws, "sub", "b.txt")), "new\n")

    def test_restore_keeps_never_snapshotted_files(self):
        write(os.path.join(self.ws, "a.txt"), "one\n")
        first = self.manager.snapshot()
        write(os.path.join(self.ws, "a.txt"), "two\n")
        self.manager.snapshot()
        # Created after the latest snapshot: restore must not delete it.
        write(os.path.join(self.ws, "scratch.txt"), "keep me\n")
        result = self.manager.restore(first.id)
        self.assertEqual(result["deleted"], [])
        self.assertEqual(read(os.path.join(self.ws, "scratch.txt")), "keep me\n")
        self.assertEqual(read(os.path.join(self.ws, "a.txt")), "one\n")

    def test_snapshot_after_restore_builds_on_restored_state(self):
        write(os.path.join(self.ws, "a.txt"), "one\n")
        first = self.manager.snapshot("one")
        write(os.path.join(self.ws, "b.txt"), "bee\n")
        self.manager.snapshot("two")
        self.manager.restore(first.id)
        third = self.manager.snapshot("three")
        self.assertEqual(third.files, 1)
        self.assertEqual([cp.label for cp in self.manager.list()],
                         ["three", "two", "one"])

    def test_restore_unknown_id_raises(self):
        write(os.path.join(self.ws, "a.txt"), "one\n")
        self.manager.snapshot()
        with self.assertRaises(CheckpointError):
            self.manager.restore("0" * 40)
        with self.assertRaises(CheckpointError):
            self.manager.restore("not-a-checkpoint")

    def test_list_empty_before_any_snapshot(self):
        self.assertEqual(self.manager.list(), [])

    def test_gitignore_respected(self):
        write(os.path.join(self.ws, ".gitignore"), "*.log\n")
        write(os.path.join(self.ws, "a.txt"), "one\n")
        write(os.path.join(self.ws, "debug.log"), "junk\n")
        first = self.manager.snapshot()
        self.assertEqual(first.files, 2)
        write(os.path.join(self.ws, "a.txt"), "two\n")
        self.manager.snapshot()
        result = self.manager.restore(first.id)
        self.assertEqual(result["deleted"], [])
        self.assertEqual(read(os.path.join(self.ws, "debug.log")), "junk\n")

    def test_data_dir_inside_workspace_excluded(self):
        data_inside = os.path.join(self.ws, ".styx-data")
        manager = CheckpointManager(self.ws, data_inside)
        write(os.path.join(self.ws, "a.txt"), "one\n")
        write(os.path.join(data_inside, "state.txt"), "secret\n")
        first = manager.snapshot()
        self.assertEqual(first.files, 1)
        write(os.path.join(self.ws, "a.txt"), "two\n")
        manager.snapshot()
        manager.restore(first.id)
        self.assertEqual(read(os.path.join(self.ws, "a.txt")), "one\n")
        self.assertEqual(
            read(os.path.join(data_inside, "state.txt")), "secret\n")
        self.assertEqual(len(manager.list()), 2)

    def test_workspace_own_git_untouched(self):
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull)
        subprocess.run(["git", "init", "-q", "-b", "main", self.ws],
                       check=True, env=env, capture_output=True)
        write(os.path.join(self.ws, "a.txt"), "committed\n")
        subprocess.run(["git", "-C", self.ws, "add", "-A"],
                       check=True, env=env, capture_output=True)
        subprocess.run(
            ["git", "-C", self.ws, "-c", "user.name=T",
             "-c", "user.email=t@example.com", "commit", "-qm", "real"],
            check=True, env=env, capture_output=True)
        head_before = read(os.path.join(self.ws, ".git", "HEAD"))

        first = self.manager.snapshot("shadow one")
        # Only a.txt is tracked; the workspace .git contents are skipped.
        self.assertEqual(first.files, 1)
        write(os.path.join(self.ws, "a.txt"), "changed\n")
        self.manager.snapshot("shadow two")
        self.manager.restore(first.id)
        self.assertEqual(read(os.path.join(self.ws, "a.txt")), "committed\n")
        self.assertEqual(read(os.path.join(self.ws, ".git", "HEAD")),
                         head_before)
        log = subprocess.run(
            ["git", "-C", self.ws, "log", "--oneline"],
            check=True, env=env, capture_output=True, text=True)
        self.assertEqual(len(log.stdout.strip().splitlines()), 1)

    def test_restore_deletes_symlink_itself_not_target(self):
        outside = os.path.join(self.tmp.name, "outside.txt")
        write(outside, "outside\n")
        write(os.path.join(self.ws, "a.txt"), "one\n")
        first = self.manager.snapshot()
        try:
            os.symlink(outside, os.path.join(self.ws, "link.txt"))
        except OSError:
            self.skipTest("symlinks not available")
        self.manager.snapshot()
        result = self.manager.restore(first.id)
        self.assertEqual(result["deleted"], ["link.txt"])
        self.assertFalse(os.path.lexists(os.path.join(self.ws, "link.txt")))
        self.assertEqual(read(outside), "outside\n")

    def test_git_unavailable(self):
        with mock.patch.object(checkpoints_module.shutil, "which",
                               return_value=None):
            self.assertFalse(self.manager.available())
            self.assertIsNone(self.manager.snapshot())
            self.assertTrue(self.manager.last_error)
            self.assertEqual(self.manager.list(), [])


class TestSandboxPlans(unittest.TestCase):
    def test_modes_constant(self):
        self.assertEqual(MODES, ("off", "workspace-write", "read-only"))

    def test_invalid_mode_raises(self):
        with self.assertRaises(ValueError):
            Sandbox(mode="everything")

    def test_off_mode_is_plain_shell(self):
        sandbox = Sandbox(mode="off", workspace="/tmp")
        plan = sandbox.plan()
        self.assertEqual(plan.backend, "none")
        self.assertTrue(plan.available)
        self.assertIn("off", plan.label)
        self.assertEqual(sandbox.wrap("echo hi", "/tmp"),
                         ["sh", "-c", "echo hi"])
        self.assertEqual(sandbox.describe(), plan.label)

    def test_missing_backend_label_and_required(self):
        with mock.patch.object(sandbox_module.shutil, "which",
                               return_value=None):
            sandbox = Sandbox(mode="workspace-write", workspace="/tmp")
            plan = sandbox.plan()
            self.assertEqual(plan.backend, "none")
            self.assertFalse(plan.available)
            self.assertIn("no sandbox backend", plan.label)
            self.assertIn("unsandboxed", plan.label)
            # Not required: plain shell, caller labels it via the plan.
            self.assertEqual(sandbox.wrap("echo hi", "/tmp"),
                             ["sh", "-c", "echo hi"])

            strict = Sandbox(mode="read-only", workspace="/tmp",
                             required=True)
            with self.assertRaises(SandboxUnavailable):
                strict.wrap("echo hi", "/tmp")

    def test_plan_is_cached(self):
        with mock.patch.object(sandbox_module.shutil, "which",
                               return_value=None):
            sandbox = Sandbox(mode="workspace-write", workspace="/tmp")
            first = sandbox.plan()
            self.assertIs(sandbox.plan(), first)

    def test_macos_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            # SBPL profiles carry POSIX paths on any host OS.
            escaped = ws.replace(os.sep, "/")
            if len(escaped) > 2 and escaped[1] == ":":
                escaped = escaped[2:]
            profile = Sandbox(mode="workspace-write",
                              workspace=ws).macos_profile()
            self.assertIn(escaped, profile)
            self.assertIn("(deny network*)", profile)
            self.assertIn(
                f'(allow file-write* (subpath "{escaped}")', profile)

            read_only = Sandbox(mode="read-only",
                                workspace=ws).macos_profile()
            self.assertIn(ws, read_only)
            self.assertIn("(deny network*)", read_only)
            self.assertNotIn(
                f'(allow file-write* (subpath "{escaped}")',
                read_only)

            networked = Sandbox(mode="workspace-write", workspace=ws,
                                allow_network=True).macos_profile()
            self.assertIn("(allow network*)", networked)
            self.assertNotIn("(deny network*)", networked)

    def test_sandbox_exec_wrap_when_forced_darwin(self):
        def fake_which(name):
            return "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None

        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(sandbox_module.shutil, "which",
                                  side_effect=fake_which):
            sandbox = Sandbox(mode="workspace-write", workspace="/tmp/ws")
            plan = sandbox.plan()
            self.assertEqual(plan.backend, "sandbox-exec")
            self.assertTrue(plan.available)
            argv = sandbox.wrap("echo hi", "/tmp/ws")
            self.assertEqual(argv[0], "sandbox-exec")
            self.assertEqual(argv[1], "-p")
            self.assertEqual(argv[3:], ["sh", "-c", "echo hi"])
            self.assertIn("/tmp/ws", argv[2])


@unittest.skipUnless(HAS_BWRAP, "bubblewrap not available on this platform")
class TestSandboxBubblewrapExecution(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.ws)

    def run_wrapped(self, sandbox, command):
        argv = sandbox.wrap(command, self.ws)
        return subprocess.run(argv, cwd=self.ws, capture_output=True,
                              text=True, timeout=30)

    def test_workspace_write_plan_and_argv(self):
        sandbox = Sandbox(mode="workspace-write", workspace=self.ws)
        plan = sandbox.plan()
        self.assertEqual(plan.backend, "bubblewrap")
        self.assertTrue(plan.available)
        self.assertIn("bubblewrap", plan.label)
        argv = sandbox.wrap("true", self.ws)
        self.assertEqual(argv[0], "bwrap")
        self.assertIn("--die-with-parent", argv)
        self.assertIn("--unshare-pid", argv)
        self.assertIn("--unshare-ipc", argv)
        self.assertIn("--unshare-uts", argv)
        self.assertIn("--unshare-net", argv)
        self.assertIn("--tmpfs", argv)
        self.assertIn("--bind", argv)
        self.assertEqual(argv[-3:], ["sh", "-c", "true"])
        # A fresh proc mount is preferred; the read-only host /proc bind
        # is the documented fallback when the probe fails.
        self.assertTrue("--proc" in argv or "/proc" in argv)

        networked = Sandbox(mode="workspace-write", workspace=self.ws,
                            allow_network=True)
        self.assertNotIn("--unshare-net", networked.wrap("true", self.ws))

    def test_workspace_write_execution(self):
        sandbox = Sandbox(mode="workspace-write", workspace=self.ws)
        outside = os.path.join(self.tmp.name, "outside.txt")
        result = self.run_wrapped(
            sandbox,
            "echo inside > in.txt; "
            f"echo escaped > {outside}; "
            "echo nope > /etc/styx-sandbox-nope")
        # Writing inside the workspace really lands there.
        self.assertEqual(read(os.path.join(self.ws, "in.txt")), "inside\n")
        # Writing outside either fails or lands in the private /tmp and
        # never appears on the real filesystem.
        self.assertFalse(os.path.exists(outside))
        self.assertFalse(os.path.exists("/etc/styx-sandbox-nope"))
        self.assertNotEqual(result.returncode, 0)

    def test_read_only_execution(self):
        write(os.path.join(self.ws, "a.txt"), "readable\n")
        sandbox = Sandbox(mode="read-only", workspace=self.ws)
        self.assertEqual(sandbox.plan().backend, "bubblewrap")
        argv = sandbox.wrap("true", self.ws)
        self.assertIn("--ro-bind", argv)

        result = self.run_wrapped(sandbox, "cat a.txt")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "readable\n")

        result = self.run_wrapped(sandbox, "echo nope > ro.txt")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.ws, "ro.txt")))

        # /tmp stays writable in read-only mode.
        result = self.run_wrapped(sandbox, "echo tmp-ok > /tmp/styx-tmp.txt "
                                           "&& cat /tmp/styx-tmp.txt")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "tmp-ok\n")


if __name__ == "__main__":
    unittest.main()
