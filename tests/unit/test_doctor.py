"""Stage 15 doctor: `styx doctor` setup diagnostics.

Covers the contract: a healthy offline (mock) setup exits 0 even
with warnings for optional subsystems, invalid settings JSON fails
with exit 1, a missing provider key only warns, secret values never
appear in human or JSON output, the --json shape is stable, one
broken check cannot crash the report, and a required-but-missing
sandbox backend fails. Doctor is read-only: it creates nothing.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness import __version__, cli, doctor
from styx_harness.config import StyxConfig
from styx_harness.events.store import EventStore

SENTINEL = "doctor-sentinel-secret-value-9f3a"


def clean_env(tmp, extra=None):
    env = {"PATH": os.environ.get("PATH", ""),
           "HOME": tmp,
           "STYX_HOME": os.path.join(tmp, "home")}
    env.update(extra or {})
    return env


def run_cli_doctor(tmp, extra_env=None, provider="mock", as_json=False):
    ws = os.path.join(tmp, "ws")
    os.makedirs(ws, exist_ok=True)
    argv = ["doctor", "--workspace", ws,
            "--data-dir", os.path.join(tmp, "data"),
            "--provider", provider]
    if as_json:
        argv.append("--json")
    stdout = io.StringIO()
    stderr = io.StringIO()
    with mock.patch.dict(os.environ, clean_env(tmp, extra_env),
                         clear=True):
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def make_config(tmp, **overrides):
    ws = os.path.join(tmp, "ws")
    os.makedirs(ws, exist_ok=True)
    config = StyxConfig(workspace=ws,
                        data_dir=os.path.join(tmp, "data"),
                        provider="mock")
    config.styx_home = os.path.join(tmp, "home")
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def by_name(checks):
    return {entry["name"]: entry for entry in checks}


class DoctorCliTests(unittest.TestCase):
    def test_healthy_mock_env_exits_zero_and_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli_doctor(tmp)
            self.assertEqual(code, 0, out + err)
            self.assertIn("[ok]", out)
            self.assertIn("summary:", out)
            self.assertIn("0 fail", out)
            # Warnings (untrusted workspace, no gateway/voice) are
            # honest but must not fail the command.
            self.assertIn("[warn]", out)
            # Read-only: neither the profile home nor the data dir
            # was created as a side effect.
            self.assertFalse(os.path.exists(os.path.join(tmp, "home")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "data")))

    def test_invalid_settings_json_fails_exit_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".styx"))
            bad = os.path.join(ws, ".styx", "settings.json")
            with open(bad, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            code, out, err = run_cli_doctor(tmp)
            self.assertEqual(code, 1, out + err)
            self.assertIn("[FAIL]", out)
            self.assertIn(bad, out)
            code, out, err = run_cli_doctor(tmp, as_json=True)
            self.assertEqual(code, 1, out + err)
            report = json.loads(out)
            settings = by_name(report["checks"])["settings"]
            self.assertEqual(settings["status"], "fail")
            self.assertIn(bad, settings["detail"])
            self.assertGreaterEqual(report["summary"]["fail"], 1)

    def test_missing_provider_key_warns_not_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli_doctor(
                tmp, provider="styx_router", as_json=True)
            self.assertEqual(code, 0, out + err)
            report = json.loads(out)
            provider = by_name(report["checks"])["provider"]
            self.assertEqual(provider["status"], "warn")
            self.assertIn("STYX_API_KEY", provider["detail"])
            self.assertIn("absent", provider["detail"])
            self.assertIn("STYX_API_KEY", provider["fix"])
            self.assertEqual(report["summary"]["fail"], 0)

    def test_secret_values_never_appear_in_output(self):
        extra = {"STYX_API_KEY": SENTINEL,
                 "ANTHROPIC_API_KEY": SENTINEL,
                 "STYX_TELEGRAM_TOKEN": SENTINEL,
                 "STYX_EMAIL_PASSWORD": SENTINEL}
        with tempfile.TemporaryDirectory() as tmp:
            for as_json in (False, True):
                code, out, err = run_cli_doctor(
                    tmp, extra_env=extra, provider="styx_router",
                    as_json=as_json)
                self.assertEqual(code, 0, out + err)
                self.assertNotIn(SENTINEL, out)
                self.assertNotIn(SENTINEL, err)
            # Names and presence are reported instead.
            code, out, _err = run_cli_doctor(
                tmp, extra_env=extra, provider="styx_router")
            self.assertIn("STYX_API_KEY present", out)
            self.assertIn("STYX_TELEGRAM_TOKEN", out)

    def test_json_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli_doctor(tmp, as_json=True)
            self.assertEqual(code, 0, out + err)
            report = json.loads(out)
            self.assertEqual(set(report),
                             {"checks", "summary", "version"})
            self.assertEqual(report["version"], __version__)
            self.assertEqual(set(report["summary"]),
                             {"ok", "warn", "fail"})
            self.assertEqual(
                sum(report["summary"].values()),
                len(report["checks"]))
            for entry in report["checks"]:
                self.assertEqual(
                    set(entry), {"name", "status", "detail", "fix"})
                self.assertIn(entry["status"], ("ok", "warn", "fail"))
            names = [entry["name"] for entry in report["checks"]]
            for expected in ("python", "styx_version", "workspace",
                             "styx_home", "data_dir", "settings",
                             "workspace_trust", "provider", "event_db",
                             "sandbox", "browser", "git", "gateway",
                             "voice", "memory_files", "mcp"):
                self.assertIn(expected, names)


class DoctorCheckTests(unittest.TestCase):
    def test_one_broken_check_does_not_crash_doctor(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(tmp)
            with mock.patch.dict(os.environ, clean_env(tmp),
                                 clear=True), \
                    mock.patch.object(
                        doctor, "check_git",
                        side_effect=RuntimeError("boom")):
                checks = doctor.run_doctor(config)
            entries = by_name(checks)
            self.assertEqual(entries["git"]["status"], "fail")
            self.assertIn("boom", entries["git"]["detail"])
            # Every other check still ran.
            self.assertEqual(len(checks), len(doctor.CHECK_NAMES))
            self.assertEqual(entries["python"]["status"], "ok")
            self.assertEqual(doctor.summarize(checks)["fail"], 1)

    def test_sandbox_required_and_unavailable_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(tmp, sandbox="workspace-write",
                                 sandbox_required=True)
            with mock.patch("shutil.which", return_value=None):
                entry = doctor.check_sandbox(config)
            self.assertEqual(entry["status"], "fail")
            self.assertIn("sandbox", entry["detail"])
            # Same absence without the requirement only warns.
            config.sandbox_required = False
            with mock.patch("shutil.which", return_value=None):
                entry = doctor.check_sandbox(config)
            self.assertEqual(entry["status"], "warn")
            self.assertTrue(entry["fix"])

    def test_unknown_provider_and_missing_workspace_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(tmp, provider="nope")
            self.assertEqual(doctor.check_provider(config)["status"],
                             "fail")
            config.workspace = os.path.join(tmp, "missing")
            entry = doctor.check_workspace(config)
            self.assertEqual(entry["status"], "fail")
            self.assertIn("--workspace", entry["fix"])

    def test_event_db_absent_valid_and_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(tmp)
            entry = doctor.check_event_db(config)
            self.assertEqual(entry["status"], "ok")
            self.assertIn("created on first run", entry["detail"])
            store = EventStore(os.path.join(config.data_dir,
                                            "events.sqlite3"))
            store.append("s1", "session_started", {"task": "hi"})
            store.append("s1", "finished", {"summary": "done"})
            entry = doctor.check_event_db(config)
            self.assertEqual(entry["status"], "ok", entry)
            self.assertIn("hash chain verified over 2 event(s)",
                          entry["detail"])
            with open(os.path.join(config.data_dir, "events.sqlite3"),
                      "wb") as handle:
                handle.write(b"this is not a sqlite database" * 8)
            entry = doctor.check_event_db(config)
            self.assertEqual(entry["status"], "fail", entry)

    def test_memory_over_cap_and_mcp_problem_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(tmp)
            memory_dir = os.path.join(config.styx_home, "memory")
            os.makedirs(memory_dir)
            with open(os.path.join(memory_dir, "MEMORY.md"), "w",
                      encoding="utf-8") as handle:
                handle.write("x" * 2201)
            entry = doctor.check_memory_files(config)
            self.assertEqual(entry["status"], "warn")
            self.assertIn("2201/2200", entry["detail"])
            with open(os.path.join(config.styx_home, "settings.json"),
                      "w", encoding="utf-8") as handle:
                json.dump({"mcpServers": {"broken": {}}}, handle)
            entry = doctor.check_mcp(config)
            self.assertEqual(entry["status"], "warn")
            self.assertIn("broken", entry["detail"])

    def test_untrusted_workspace_warns_with_trust_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(tmp)
            entry = doctor.check_workspace_trust(config)
            self.assertEqual(entry["status"], "warn")
            self.assertIn("styx trust", entry["fix"])


if __name__ == "__main__":
    unittest.main()
