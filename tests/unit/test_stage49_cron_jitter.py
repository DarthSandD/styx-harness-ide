"""Stage 49 per-job cron jitter.

jitter_seconds delays each fire by a deterministic offset hashed
from job id + scheduled minute. A due fire whose effective time
is still ahead is persisted as pending and runs exactly once on
the first tick at or after its effective time; missed is judged
at first sight, overlap at actual run time, dry_run persists
nothing. Fixed UTC times keep every offset reproducible:
job "jittery" at 2026-12-21 09:00 UTC with a 3600s window has
offset 1783s (effective 09:29:43).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.cronjobs import (
    CronStore, jitter_offset_seconds, run_job_once, tick,
    validate_job)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BASE = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
OFFSET = jitter_offset_seconds("jittery", BASE, 3600)
EFFECTIVE = BASE + timedelta(seconds=OFFSET)


def iso(moment):
    return moment.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class JitterStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CronStore(os.path.join(self.tmp.name, "cron"))
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, job):
        self.calls.append(job["id"])
        return {"status": "finished", "summary": "ran"}

    def add_jittery(self, store=None, **overrides):
        store = store or self.store
        job = {"id": "jittery", "schedule": "0 9 * * *",
               "prompt": "do the thing", "profile": "alpha",
               "jitter_seconds": 3600}
        job.update(overrides)
        store.add_job(job)
        # Baseline just before the 09:00 fire.
        store._update_job(
            job["id"], last_tick_at=iso(BASE - timedelta(minutes=1)))
        return store.get_job(job["id"])


class ValidationTests(JitterStoreTests):
    def test_default_zero_and_bounds(self):
        job = validate_job({"id": "plain", "schedule": "0 9 * * *",
                            "prompt": "x"})
        self.assertEqual(job["jitter_seconds"], 0)
        self.assertEqual(job["pending_fires"], [])
        for value in (0, 1, 3600):
            job = validate_job({"id": "plain",
                                "schedule": "0 9 * * *",
                                "prompt": "x",
                                "jitter_seconds": value})
            self.assertEqual(job["jitter_seconds"], value)

    def test_rejects_bool_non_int_and_out_of_range(self):
        for value in (-1, 3601, True, False, "60", 1.5, None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    validate_job({"id": "plain",
                                  "schedule": "0 9 * * *",
                                  "prompt": "x",
                                  "jitter_seconds": value})
                self.assertIn("jitter_seconds",
                              str(caught.exception))

    def test_old_stored_job_without_field_loads(self):
        os.makedirs(self.store.cron_dir, exist_ok=True)
        with open(self.store.jobs_path, "w",
                  encoding="utf-8") as handle:
            json.dump({"jobs": [{
                "id": "old", "schedule": "0 9 * * *",
                "prompt": "x", "profile": "alpha",
                "enabled": True, "last_tick_at": iso(BASE)}]},
                handle)
        job = self.store.get_job("old")
        self.assertEqual(job["jitter_seconds"], 0)
        self.assertEqual(job["pending_fires"], [])


class OffsetTests(unittest.TestCase):
    def test_deterministic_and_in_range(self):
        self.assertGreater(OFFSET, 0)
        for _ in range(5):
            self.assertEqual(
                jitter_offset_seconds("jittery", BASE, 3600),
                OFFSET)
        # Same instant in another timezone representation, same
        # offset: the hash input is normalized to UTC.
        shifted = BASE.astimezone(
            timezone(timedelta(hours=7)))
        self.assertEqual(
            jitter_offset_seconds("jittery", shifted, 3600),
            OFFSET)
        for index in range(50):
            offset = jitter_offset_seconds(
                "job-%d" % index, BASE, 600)
            self.assertGreaterEqual(offset, 0)
            self.assertLessEqual(offset, 600)

    def test_zero_jitter_is_zero(self):
        self.assertEqual(
            jitter_offset_seconds("jittery", BASE, 0), 0)

    def test_spreads_across_jobs_and_minutes(self):
        by_job = {jitter_offset_seconds("job-%d" % i, BASE, 3600)
                  for i in range(20)}
        self.assertGreater(len(by_job), 15)
        by_minute = {
            jitter_offset_seconds(
                "jittery", BASE + timedelta(minutes=i), 3600)
            for i in range(20)}
        self.assertGreater(len(by_minute), 15)


class TickTests(JitterStoreTests):
    def test_delayed_then_runs_exactly_once(self):
        self.add_jittery()
        # Seen due on time, but effective time is ahead: no run,
        # pending persisted, last_tick_at still advances.
        results = tick(self.store, self.runner,
                       now=BASE + timedelta(seconds=10))
        self.assertEqual(results, [])
        self.assertEqual(self.calls, [])
        job = self.store.get_job("jittery")
        self.assertEqual(job["pending_fires"], [iso(BASE)])
        self.assertEqual(job["last_tick_at"],
                         iso(BASE + timedelta(seconds=10)))
        # Repeated ticks before the effective time: still no run,
        # pending recorded once, not duplicated.
        for moment in (BASE + timedelta(minutes=20),
                       EFFECTIVE - timedelta(seconds=1)):
            self.assertEqual(
                tick(self.store, self.runner, now=moment), [])
            self.assertEqual(
                self.store.get_job("jittery")["pending_fires"],
                [iso(BASE)])
        self.assertEqual(self.calls, [])
        # First tick at the effective time runs it once, with
        # jitter audit fields, and clears pending.
        results = tick(self.store, self.runner, now=EFFECTIVE)
        self.assertEqual(len(results), 1)
        record = results[0]
        self.assertEqual(record["status"], "finished")
        self.assertEqual(record["scheduled_for"], iso(BASE))
        self.assertEqual(record["jitter_seconds"], 3600)
        self.assertEqual(record["jitter_offset_seconds"], OFFSET)
        self.assertEqual(record["effective_at"], iso(EFFECTIVE))
        self.assertEqual(self.calls, ["jittery"])
        self.assertEqual(
            self.store.get_job("jittery")["pending_fires"], [])
        history = self.store.history(job_id="jittery")
        self.assertEqual(history[-1]["jitter_offset_seconds"],
                         OFFSET)
        # Later ticks never re-run the same fire.
        for moment in (EFFECTIVE + timedelta(minutes=1),
                       EFFECTIVE + timedelta(hours=2)):
            self.assertEqual(
                tick(self.store, self.runner, now=moment), [])
        self.assertEqual(self.calls, ["jittery"])

    def test_pending_survives_store_reload(self):
        self.add_jittery()
        tick(self.store, self.runner,
             now=BASE + timedelta(seconds=10))
        reloaded = CronStore(self.store.cron_dir)
        self.assertEqual(reloaded.get_job("jittery")
                         ["pending_fires"], [iso(BASE)])
        results = tick(reloaded, self.runner, now=EFFECTIVE)
        self.assertEqual([r["status"] for r in results],
                         ["finished"])
        self.assertEqual(self.calls, ["jittery"])

    def test_missed_skip_seen_on_time_still_runs_after_jitter(self):
        # Default missed=skip: the 09:00 fire is on time when
        # first seen, so jitter delaying it past its minute must
        # not turn it into a dropped missed fire.
        self.add_jittery(missed="skip")
        tick(self.store, self.runner,
             now=BASE + timedelta(seconds=30))
        results = tick(self.store, self.runner,
                       now=EFFECTIVE + timedelta(minutes=5))
        self.assertEqual([r["status"] for r in results],
                         ["finished"])
        self.assertEqual(self.calls, ["jittery"])

    def test_first_sight_run_once_baseline_still_jittered(self):
        job = {"id": "jittery", "schedule": "0 9 * * *",
               "prompt": "x", "profile": "alpha",
               "jitter_seconds": 3600, "missed": "run_once"}
        self.store.add_job(job)  # no last_tick_at: first sight
        results = tick(self.store, self.runner,
                       now=BASE + timedelta(seconds=10))
        self.assertEqual(results, [])
        self.assertEqual(
            self.store.get_job("jittery")["pending_fires"],
            [iso(BASE)])
        results = tick(self.store, self.runner, now=EFFECTIVE)
        self.assertEqual([r["status"] for r in results],
                         ["finished"])

    def test_dry_run_reports_jitter_and_persists_nothing(self):
        self.add_jittery()
        before = self.store.get_job("jittery")
        dry = tick(self.store, self.runner,
                   now=BASE + timedelta(seconds=10), dry_run=True)
        self.assertEqual(len(dry), 1)
        self.assertEqual(dry[0]["status"], "would_run")
        self.assertEqual(dry[0]["jitter_seconds"], 3600)
        self.assertEqual(dry[0]["jitter_offset_seconds"], OFFSET)
        self.assertEqual(dry[0]["effective_at"], iso(EFFECTIVE))
        self.assertTrue(dry[0]["deferred"])
        after = self.store.get_job("jittery")
        self.assertEqual(after["pending_fires"], [])
        self.assertEqual(after["last_tick_at"],
                         before["last_tick_at"])
        self.assertEqual(self.store.history(), [])
        self.assertEqual(self.calls, [])
        # Once pending, a dry run at the effective time reports
        # would_run without the deferred marker and still
        # persists nothing.
        tick(self.store, self.runner,
             now=BASE + timedelta(seconds=10))
        dry = tick(self.store, self.runner, now=EFFECTIVE,
                   dry_run=True)
        self.assertEqual([r["status"] for r in dry], ["would_run"])
        self.assertNotIn("deferred", dry[0])
        self.assertEqual(
            self.store.get_job("jittery")["pending_fires"],
            [iso(BASE)])
        self.assertEqual(self.calls, [])

    def test_overlap_judged_at_run_time_not_first_sight(self):
        for policy, expected in (("skip", "skipped"),
                                 ("queue", "queued")):
            with self.subTest(policy=policy):
                with tempfile.TemporaryDirectory() as tmp:
                    store = CronStore(os.path.join(tmp, "cron"))
                    self.add_jittery(store=store, overlap=policy)
                    store._append_history({
                        "job_id": "jittery", "status": "running",
                        "profile": "alpha"})
                    # First sight while running: deferred, no
                    # overlap record yet.
                    results = tick(
                        store, self.runner,
                        now=BASE + timedelta(seconds=10))
                    self.assertEqual(results, [])
                    self.assertEqual(
                        store.get_job("jittery")["pending_fires"],
                        [iso(BASE)])
                    # At the effective time the job is still
                    # running, so the overlap policy applies now.
                    results = tick(store, self.runner,
                                   now=EFFECTIVE)
                    self.assertEqual([r["status"] for r in results],
                                     [expected])
                    self.assertEqual(
                        results[0]["jitter_offset_seconds"],
                        OFFSET)
                    self.assertEqual(
                        store.get_job("jittery")["pending_fires"],
                        [])
        self.assertEqual(self.calls, [])

    def test_disabled_pending_waits_for_reenable(self):
        self.add_jittery()
        tick(self.store, self.runner,
             now=BASE + timedelta(seconds=10))
        self.store.set_enabled("jittery", False)
        results = tick(self.store, self.runner,
                       now=EFFECTIVE + timedelta(minutes=1))
        self.assertEqual(results, [])
        self.assertEqual(
            self.store.get_job("jittery")["pending_fires"],
            [iso(BASE)])
        self.store.set_enabled("jittery", True)
        results = tick(self.store, self.runner,
                       now=EFFECTIVE + timedelta(minutes=2))
        self.assertEqual([r["status"] for r in results],
                         ["finished"])
        self.assertEqual(self.calls, ["jittery"])

    def test_stale_pending_dropped_after_schedule_edit(self):
        self.add_jittery()
        tick(self.store, self.runner,
             now=BASE + timedelta(seconds=10))
        # Schedule edited so 09:00 no longer matches: the pending
        # fire must not fire wrongly.
        self.store._update_job("jittery", schedule="0 10 * * *")
        results = tick(self.store, self.runner,
                       now=EFFECTIVE + timedelta(minutes=1))
        self.assertEqual(results, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(
            self.store.get_job("jittery")["pending_fires"], [])

    def test_multiple_pending_fires_each_run_once(self):
        self.store.add_job({
            "id": "jittery", "schedule": "0,1 9 * * *",
            "prompt": "x", "profile": "alpha",
            "jitter_seconds": 3600,
            "pending_fires": [iso(BASE),
                              iso(BASE + timedelta(minutes=1))]})
        self.store._update_job(
            "jittery", last_tick_at=iso(BASE + timedelta(minutes=2)))
        results = tick(self.store, self.runner,
                       now=BASE + timedelta(hours=2))
        self.assertEqual([r["status"] for r in results],
                         ["finished", "finished"])
        self.assertEqual(
            [r["scheduled_for"] for r in results],
            [iso(BASE), iso(BASE + timedelta(minutes=1))])
        self.assertEqual(self.calls, ["jittery", "jittery"])
        self.assertEqual(
            self.store.get_job("jittery")["pending_fires"], [])

    def test_non_jittered_record_unchanged(self):
        self.store.add_job({
            "id": "plain", "schedule": "0 9 * * *", "prompt": "x",
            "profile": "alpha"})
        self.store._update_job(
            "plain", last_tick_at=iso(BASE - timedelta(minutes=1)))
        results = tick(self.store, self.runner,
                       now=BASE + timedelta(seconds=10))
        self.assertEqual([r["status"] for r in results],
                         ["finished"])
        self.assertNotIn("jitter_seconds", results[0])
        self.assertNotIn("jitter_offset_seconds", results[0])
        self.assertNotIn("effective_at", results[0])

    def test_manual_run_of_jittered_job_claims_no_jitter(self):
        job = self.add_jittery()
        record = run_job_once(self.store, job, self.runner, BASE,
                              trigger="manual")
        self.assertEqual(record["status"], "finished")
        self.assertNotIn("jitter_offset_seconds", record)


class CliTests(unittest.TestCase):
    def run_cli(self, tmp, *argv):
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "src"),
                   STYX_HOME=os.path.join(tmp, "styx"),
                   STYX_WORKSPACE=tmp)
        return subprocess.run(
            [sys.executable, "-m", "styx_harness.cli", *argv],
            capture_output=True, text=True, env=env, cwd=tmp,
            timeout=60)

    def test_cron_add_jitter_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            added = self.run_cli(
                tmp, "cron", "add", "jittery", "--schedule",
                "0 9 * * *", "--prompt", "x",
                "--jitter-seconds", "300")
            self.assertEqual(added.returncode, 0, added.stderr)
            self.assertIn("Jitter:", added.stdout)
            self.assertIn("0-300s", added.stdout)
            listed = self.run_cli(tmp, "cron", "list")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertIn("jitter 300s", listed.stdout)
            shown = self.run_cli(tmp, "cron", "show", "jittery")
            self.assertEqual(shown.returncode, 0, shown.stderr)
            job = json.loads(shown.stdout)
            self.assertEqual(job["jitter_seconds"], 300)
            self.assertEqual(job["pending_fires"], [])

    def test_cron_add_without_jitter_defaults_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            added = self.run_cli(
                tmp, "cron", "add", "plain", "--schedule",
                "0 9 * * *", "--prompt", "x")
            self.assertEqual(added.returncode, 0, added.stderr)
            self.assertNotIn("Jitter:", added.stdout)
            listed = self.run_cli(tmp, "cron", "list")
            self.assertNotIn("jitter", listed.stdout)
            shown = self.run_cli(tmp, "cron", "show", "plain")
            self.assertEqual(json.loads(shown.stdout)
                             ["jitter_seconds"], 0)

    def test_cron_add_rejects_out_of_range_jitter(self):
        with tempfile.TemporaryDirectory() as tmp:
            added = self.run_cli(
                tmp, "cron", "add", "bad", "--schedule",
                "0 9 * * *", "--prompt", "x",
                "--jitter-seconds", "3601")
            self.assertEqual(added.returncode, 1)
            self.assertIn("jitter_seconds", added.stderr)


if __name__ == "__main__":
    unittest.main()
