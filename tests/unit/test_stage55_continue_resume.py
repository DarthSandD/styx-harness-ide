"""Stage 55: --continue / --resume and desktop settings sync.

REPL/TUI/run gain Claude Code style continuation: ``-c/--continue``
resumes the most recent session in this workspace, ``-r/--resume
[id]`` resumes by id or picks from recent sessions, and
``--session-id`` naming an existing session restores its
conversation instead of overwriting the record with a blank one.

Desktop: settings controls sync from the saved record on load and
open, closing without saving reverts all of them, and Save cannot
clobber a saved theme/mode with the HTML defaults.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.sessions.manager import SessionManager

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def run_cli(args, cwd, stdin=""):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(REPO, "src")
    env["NO_COLOR"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "styx_harness.cli"] + args,
        cwd=cwd, env=env, input=stdin, capture_output=True,
        text=True, timeout=120)


def seed_session(data, session_id, task, workspace, updated,
                 messages=None):
    manager = SessionManager(data)
    session = manager.new_session(task, session_id=session_id)
    session["workspace"] = workspace
    session["messages"] = messages or [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": task},
        {"role": "assistant", "content": "first answer"},
    ]
    manager.save(session)
    # save() stamps updated_at=now; rewrite for ordering tests.
    path = manager.path_for(session_id)
    with open(path, encoding="utf-8") as handle:
        record = json.load(handle)
    record["updated_at"] = updated
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    return record


class RecentSessionsTest(unittest.TestCase):
    def test_recent_orders_and_filters_by_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = os.path.join(tmp, "data")
            ws = os.path.join(tmp, "ws")
            other = os.path.join(tmp, "other")
            os.makedirs(ws)
            os.makedirs(other)
            seed_session(data, "old111", "old", ws,
                         "2026-12-20T00:00:00+00:00")
            seed_session(data, "new222", "new", ws,
                         "2026-12-22T00:00:00+00:00")
            seed_session(data, "oth333", "other ws", other,
                         "2026-12-23T00:00:00+00:00")
            manager = SessionManager(data)
            recent = manager.recent(workspace=ws)
            self.assertEqual([s["id"] for s in recent],
                             ["new222", "old111"])

    def test_recent_skips_corrupt_and_prefers_stamped(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = os.path.join(tmp, "data")
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            seed_session(data, "leg111", "legacy", "",
                         "2026-12-23T00:00:00+00:00")
            seed_session(data, "sta222", "stamped", ws,
                         "2026-12-20T00:00:00+00:00")
            with open(os.path.join(data, "sessions", "bad.json"),
                      "w", encoding="utf-8") as handle:
                handle.write("{not json")
            recent = SessionManager(data).recent(workspace=ws)
            self.assertEqual([s["id"] for s in recent],
                             ["sta222", "leg111"])


class ContinueResumeCliTest(unittest.TestCase):
    def _setup(self, tmp):
        ws = os.path.join(tmp, "ws")
        data = os.path.join(tmp, "data")
        os.makedirs(ws)
        return ws, data

    def _base(self, ws, data):
        return ["--workspace", ws, "--provider", "mock",
                "--data-dir", data]

    def test_repl_continue_restores_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, data = self._setup(tmp)
            seed_session(data, "abc123", "remember the plan", ws,
                         "2026-12-22T00:00:00+00:00")
            proc = run_cli(
                ["repl", "--continue"] + self._base(ws, data), tmp,
                stdin="/exit\n")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Resumed session abc123", proc.stdout)
            record = SessionManager(data).load("abc123")
            contents = [m.get("content")
                        for m in record.get("messages", [])]
            self.assertIn("remember the plan", contents)
            self.assertIn("first answer", contents)

    def test_repl_session_id_existing_is_not_wiped_on_quit(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, data = self._setup(tmp)
            seed_session(data, "keep42", "keep me", ws,
                         "2026-12-22T00:00:00+00:00")
            proc = run_cli(
                ["repl", "--session-id", "keep42"]
                + self._base(ws, data), tmp, stdin="/exit\n")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Resumed session keep42", proc.stdout)
            record = SessionManager(data).load("keep42")
            self.assertEqual(len(record.get("messages", [])), 3)

    def test_repl_resume_by_id_and_picker(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, data = self._setup(tmp)
            seed_session(data, "one111", "first task", ws,
                         "2026-12-21T00:00:00+00:00")
            seed_session(data, "two222", "second task", ws,
                         "2026-12-22T00:00:00+00:00")
            by_id = run_cli(
                ["repl", "--resume", "one111"]
                + self._base(ws, data), tmp, stdin="/exit\n")
            self.assertEqual(by_id.returncode, 0, by_id.stderr)
            self.assertIn("Resumed session one111", by_id.stdout)
            picker = run_cli(
                ["repl", "--resume"] + self._base(ws, data), tmp,
                stdin="2\n/exit\n")
            self.assertEqual(picker.returncode, 0, picker.stderr)
            self.assertIn("Recent sessions:", picker.stdout)
            # Resuming one111 above made it the most recent, so
            # picker entry 2 is two222.
            self.assertIn("Resumed session two222", picker.stdout)

    def test_continue_without_session_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, data = self._setup(tmp)
            proc = run_cli(
                ["repl", "--continue"] + self._base(ws, data), tmp,
                stdin="")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("no previous session", proc.stderr)

    def test_continue_resume_conflict_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, data = self._setup(tmp)
            seed_session(data, "abc123", "task", ws,
                         "2026-12-22T00:00:00+00:00")
            proc = run_cli(
                ["repl", "--continue", "--resume", "abc123"]
                + self._base(ws, data), tmp, stdin="")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("cannot be combined", proc.stderr)
            proc = run_cli(
                ["repl", "--resume", "missing9"]
                + self._base(ws, data), tmp, stdin="")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("cannot load session missing9",
                          proc.stderr)

    def test_run_continue_appends_to_same_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, data = self._setup(tmp)
            seed_session(data, "run777", "original task", ws,
                         "2026-12-22T00:00:00+00:00")
            proc = run_cli(
                ["run", "--task", "follow up", "--continue"]
                + self._base(ws, data), tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            record = SessionManager(data).load("run777")
            contents = [str(m.get("content"))
                        for m in record.get("messages", [])]
            self.assertIn("original task", contents)
            self.assertIn("follow up", contents)
            # Windows may stamp the 8.3 short form of the temp
            # path; resolve() expands it on both sides.
            from pathlib import Path
            self.assertEqual(
                Path(record.get("workspace", "")).resolve(),
                Path(ws).resolve())


class DesktopSettingsSyncTest(unittest.TestCase):
    def _read(self, name):
        with open(os.path.join(REPO, "desktop", name),
                  encoding="utf-8") as handle:
            return handle.read()

    def test_settings_controls_sync_from_saved_record(self):
        js = self._read("app.js")
        self.assertIn("function syncSettingsControls", js)
        self.assertIn('getElementById("theme-select")', js)
        self.assertIn('getElementById("mode-select")', js)
        self.assertIn("applyTheme(s.theme)", js)
        # Close without saving reverts every control.
        self.assertIn(
            "if (savedSettings) syncSettingsControls(savedSettings)",
            js)
        # Opening settings reloads from the server first.
        self.assertIn('on("open-settings-top"', js)
        # Plan exit restores the previous mode, not hardcoded ask.
        self.assertIn("prePlanMode", js)
        self.assertNotIn('entering ? "plan" : "ask"', js)

    def test_settings_modal_finish(self):
        html = self._read("index.html")
        css = self._read("style.css")
        self.assertIn('aria-modal="true"', html)
        self.assertIn("settings-actions", html)
        self.assertIn(".modal-box { border-radius: 16px; }", css)
        self.assertIn("#settings-status:empty", css)


if __name__ == "__main__":
    unittest.main()
