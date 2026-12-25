"""Stability stage: reproduced data-loss defects, one test each.

Mechanisms proven before the fix:
- Corrupt JSON stores (teams/cron/gateway/trust/goals/todos) loaded
  as empty and the next save silently overwrote the only copy.
- EventStore.append did SELECT prev_hash and INSERT on separate
  short-lived connections, so concurrent processes forked the hash
  chain (duplicate prev_hash), and runtime swallowed append errors.
- make_runtime treated a corrupt session file like a missing one
  and overwrote it with a blank record; list_sessions crashed on
  the first corrupt file.
- Vault add was load-modify-save with a per-pid tmp name and no
  inter-process lock, so concurrent adds lost entries.
"""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


def quarantines(directory, prefix):
    return sorted(name for name in os.listdir(directory)
                  if name.startswith(prefix + ".corrupt-"))


def run_workers(script, arg_lists):
    """Start all workers at once; return list of (rc, stderr)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC
    procs = [subprocess.Popen(
        [sys.executable, "-c", script] + args,
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True) for args in arg_lists]
    results = []
    for proc in procs:
        _out, err = proc.communicate(timeout=300)
        results.append((proc.returncode, err))
    return results


class CorruptStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def write_corrupt(self, path, payload=b"{not json!!"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(payload)
        return payload

    def assert_quarantined(self, path, payload, stderr_text):
        directory, name = os.path.dirname(path), os.path.basename(path)
        found = quarantines(directory, name)
        self.assertEqual(len(found), 1, os.listdir(directory))
        with open(os.path.join(directory, found[0]), "rb") as handle:
            self.assertEqual(handle.read(), payload)
        # Loud warning naming both the store and the quarantine.
        self.assertIn(path, stderr_text)
        self.assertIn(found[0], stderr_text)

    def test_teams_corrupt_quarantined_not_wiped(self):
        from styx_harness.teams import TeamStore
        store = TeamStore(self.dir)
        payload = self.write_corrupt(store.path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            store.join("alpha", "alice", "sess-1")
        self.assert_quarantined(store.path, payload, err.getvalue())
        self.assertEqual([t["team"] for t in store.list_teams()],
                         ["alpha"])

    def test_cron_corrupt_quarantined_not_wiped(self):
        from styx_harness.cronjobs import CronStore
        store = CronStore(os.path.join(self.dir, "cron"))
        payload = self.write_corrupt(store.jobs_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(store.load_jobs(), [])
            store.add_job({"id": "daily", "schedule": "0 9 * * *",
                           "prompt": "hi"})
        self.assert_quarantined(store.jobs_path, payload, err.getvalue())
        self.assertEqual([j["id"] for j in store.load_jobs()], ["daily"])

    def test_cron_unparseable_job_dict_preserved_verbatim(self):
        from styx_harness.cronjobs import CronStore
        store = CronStore(os.path.join(self.dir, "cron"))
        bad = {"id": "Bad ID!", "schedule": "whenever",
               "prompt": "keep me", "custom_field": {"x": [1, 2]}}
        os.makedirs(store.cron_dir, exist_ok=True)
        with open(store.jobs_path, "w", encoding="utf-8") as handle:
            json.dump({"jobs": [bad]}, handle)
        self.assertEqual(store.load_jobs(), [])
        store.add_job({"id": "daily", "schedule": "0 9 * * *",
                       "prompt": "hi"})
        with open(store.jobs_path, encoding="utf-8") as handle:
            saved = json.load(handle)["jobs"]
        self.assertIn(bad, saved)  # verbatim, not dropped on save
        self.assertEqual([j["id"] for j in store.load_jobs()], ["daily"])
        # A later save from a fresh instance still preserves it.
        CronStore(store.cron_dir).set_enabled("daily", False)
        with open(store.jobs_path, encoding="utf-8") as handle:
            self.assertIn(bad, json.load(handle)["jobs"])

    def test_gateway_allowlist_and_sessions_corrupt_quarantined(self):
        from styx_harness.gateway import GatewayStore, Principal
        store = GatewayStore(os.path.join(self.dir, "gateway"))
        payload = self.write_corrupt(store.allowlist_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(store.principals(), [])
            store.add_principal(Principal("telegram", "42"))
        self.assert_quarantined(store.allowlist_path, payload,
                                err.getvalue())
        self.assertEqual(len(store.principals()), 1)

        payload = self.write_corrupt(store.sessions_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(store.chat_session("telegram", "7"), {})
            store.bind_chat_session("telegram", "7", "sess-9", "default")
        self.assert_quarantined(store.sessions_path, payload,
                                err.getvalue())
        self.assertEqual(
            store.chat_session("telegram", "7")["session_id"], "sess-9")

    def test_trust_store_corrupt_quarantined_not_wiped(self):
        from styx_harness.settings import add_trust, is_trusted
        path = os.path.join(self.dir, "trusted.json")
        payload = self.write_corrupt(path)
        workspace = os.path.join(self.dir, "ws")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertFalse(is_trusted(workspace,
                                        trust_store_path=path))
            add_trust(workspace, trust_store_path=path)
        self.assert_quarantined(path, payload, err.getvalue())
        self.assertTrue(is_trusted(workspace, trust_store_path=path))

    def test_stack_goals_and_todos_corrupt_quarantined(self):
        from styx_harness.stack import GoalStore, TodoStore
        goals = GoalStore(self.dir)
        payload = self.write_corrupt(goals.path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(goals.load(), [])
            goals.create("ship it")
        self.assert_quarantined(goals.path, payload, err.getvalue())
        self.assertEqual(len(goals.load()), 1)

        todos = TodoStore(self.dir, "sess-1")
        payload = self.write_corrupt(todos.path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(todos.load(), [])
            todos.save([{"text": "one", "status": "pending"}])
        self.assert_quarantined(todos.path, payload, err.getvalue())
        self.assertEqual(len(todos.load()), 1)

    def test_missing_store_is_empty_without_quarantine(self):
        from styx_harness.teams import TeamStore
        store = TeamStore(self.dir)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(store.list_teams(), [])
        self.assertEqual(err.getvalue(), "")
        self.assertFalse(os.path.exists(store.path))


class EventChainConcurrencyTests(unittest.TestCase):
    def test_concurrent_processes_do_not_fork_chain(self):
        from styx_harness.events.store import EventStore
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "events.sqlite3")
            EventStore(db).close()
            script = (
                "import sys\n"
                "from styx_harness.events.store import EventStore\n"
                "store = EventStore(sys.argv[1])\n"
                "for i in range(25):\n"
                "    store.append('s1', 'tick', {'worker': sys.argv[2],"
                " 'i': i})\n")
            results = run_workers(
                script, [[db, str(w)] for w in range(4)])
            for rc, err in results:
                self.assertEqual(rc, 0, err)
            store = EventStore(db)
            events = store.list_events("s1")
            self.assertEqual(len(events), 100)
            prev_hashes = [e["prev_hash"] for e in events]
            self.assertEqual(len(set(prev_hashes)), 100,
                             "duplicate prev_hash: chain forked")
            self.assertTrue(store.verify_chain("s1"))

    def test_append_failure_surfaced_once_and_turn_survives(self):
        from styx_harness.agent.runtime import AgentRuntime

        class BrokenStore:
            def append(self, *args, **kwargs):
                raise RuntimeError("disk on fire")

        runtime = object.__new__(AgentRuntime)
        runtime.event_store = BrokenStore()
        runtime.session = {"id": "sess-1"}
        runtime._event_count = 0
        runtime._recent_event_ids = []
        runtime._event_last_hash = ""
        emitted = []
        runtime.event_callback = emitted.append
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            runtime._append_event("tick", {})   # must not raise
            runtime._append_event("tick", {})
        surfaced = [e for e in emitted
                    if e.get("type") == "event_log_error"]
        self.assertEqual(len(surfaced), 1)
        self.assertIn("disk on fire", surfaced[0].get("error", ""))
        self.assertEqual(err.getvalue().count("disk on fire"), 1)


class SessionCorruptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.join(self.tmp.name, "data")

    def test_load_distinguishes_missing_from_corrupt(self):
        from styx_harness.sessions.manager import (
            SessionCorruptError, SessionManager, SessionNotFoundError)
        manager = SessionManager(self.data)
        with self.assertRaises(SessionNotFoundError):
            manager.load("nope123")
        with self.assertRaises(FileNotFoundError):
            manager.load("nope123")
        path = manager.path_for("bad123")
        with open(path, "wb") as handle:
            handle.write(b"{broken")
        with self.assertRaises(SessionCorruptError) as caught:
            manager.load("bad123")
        self.assertIn(path, str(caught.exception))

    def test_list_sessions_skips_and_reports_corrupt(self):
        from styx_harness.sessions.manager import SessionManager
        manager = SessionManager(self.data)
        manager.new_session("good task", session_id="good123")
        with open(manager.path_for("bad123"), "wb") as handle:
            handle.write(b"{broken")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            listed = manager.list_sessions()
        self.assertEqual([s["id"] for s in listed], ["good123"])
        self.assertIn("bad123", err.getvalue())

    def _config(self, session_id):
        from styx_harness.config import StyxConfig
        config = StyxConfig(
            workspace=os.path.join(self.tmp.name, "ws"),
            data_dir=self.data,
            provider="mock",
            session_id=session_id,
            styx_home=os.path.join(self.tmp.name, "home"))
        return config

    def test_make_runtime_refuses_to_overwrite_corrupt_session(self):
        from styx_harness import cli
        from styx_harness.sessions.manager import SessionManager
        manager = SessionManager(self.data)
        path = manager.path_for("bad123")
        payload = b"{broken session"
        with open(path, "wb") as handle:
            handle.write(payload)
        with self.assertRaises(Exception) as caught:
            cli.make_runtime(self._config("bad123"), "task",
                             [{"type": "finish", "summary": "x"}],
                             interactive=False)
        self.assertIn(path, str(caught.exception))
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), payload)  # not overwritten
        found = quarantines(os.path.dirname(path),
                            os.path.basename(path))
        self.assertEqual(len(found), 1)
        with open(os.path.join(os.path.dirname(path), found[0]),
                  "rb") as handle:
            self.assertEqual(handle.read(), payload)

    def test_make_runtime_creates_new_session_when_missing(self):
        from styx_harness import cli
        from styx_harness.sessions.manager import SessionManager
        runtime, _sessions, _memory = cli.make_runtime(
            self._config("fresh123"), "task",
            [{"type": "finish", "summary": "x"}], interactive=False)
        self.assertEqual(runtime.session["id"], "fresh123")
        loaded = SessionManager(self.data).load("fresh123")
        self.assertEqual(loaded["id"], "fresh123")


class VaultConcurrencyTests(unittest.TestCase):
    def test_concurrent_adds_all_survive(self):
        from styx_harness.vault import Vault
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            script = (
                "import sys\n"
                "from styx_harness.vault import Vault\n"
                "Vault(sys.argv[1], passphrase='pw-test-123').add(\n"
                "    sys.argv[2], 'https://example.com',\n"
                "    'secret-' + sys.argv[2])\n")
            names = ["cred-%d" % i for i in range(6)]
            results = run_workers(script, [[home, n] for n in names])
            for rc, err in results:
                self.assertEqual(rc, 0, err)
            vault = Vault(home, passphrase="pw-test-123")
            self.assertEqual(
                sorted(e["name"] for e in vault.list_entries()), names)
            for name in names:
                self.assertEqual(
                    vault.get(name, "https://example.com")["secret"],
                    "secret-" + name)
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(vault.path).st_mode)
                self.assertEqual(mode, 0o600)


if __name__ == "__main__":
    unittest.main()
