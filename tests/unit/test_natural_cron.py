"""Stage 34 natural-language cron schedules.

The parser is a deterministic grammar (no model call): supported
forms canonicalize to five-field cron, everything else is a clear
ValueError with examples. Job creation stores the canonical form
in "schedule" and the original words in "schedule_text"; plain
cron is unchanged. The CLI adds `styx cron parse` and accepts
natural language in `styx cron add --schedule`.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.cronjobs import (
    CronSchedule, CronStore, parse_natural_schedule, validate_job)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class ParseTests(unittest.TestCase):
    def assertParses(self, cases):
        for text, expected in cases.items():
            with self.subTest(text=text):
                result = parse_natural_schedule(text)
                self.assertEqual(result, expected)
                CronSchedule(result)  # canonical form is strict cron

    def test_interval_forms(self):
        self.assertParses({
            "every minute": "* * * * *",
            "every 1 minute": "* * * * *",
            "every 15 minutes": "*/15 * * * *",
            "every 59 minutes": "*/59 * * * *",
            "hourly": "0 * * * *",
            "every hour": "0 * * * *",
            "every 6 hours": "0 */6 * * *",
            "every 23 hours": "0 */23 * * *",
        })

    def test_daily_forms_and_times(self):
        self.assertParses({
            "daily": "0 0 * * *",
            "every day": "0 0 * * *",
            "every day at 9am": "0 9 * * *",
            "daily at 09:00": "0 9 * * *",
            "every day at 9:30 pm": "30 21 * * *",
            "daily at noon": "0 12 * * *",
            "daily at midnight": "0 0 * * *",
            "every day at 12am": "0 0 * * *",
            "every day at 12pm": "0 12 * * *",
            "every day at 23:45": "45 23 * * *",
            # Bare hour is documented as 24-hour HH:00 local time.
            "every day at 9": "0 9 * * *",
            "Every Day At 9AM": "0 9 * * *",
        })

    def test_weekday_weekend_and_day_lists(self):
        self.assertParses({
            "weekdays at 9": "0 9 * * 1-5",
            "every weekday at 9am": "0 9 * * 1-5",
            "weekends at 10:30": "30 10 * * 0,6",
            "every weekend at 8am": "0 8 * * 0,6",
            "every monday at 9": "0 9 * * 1",
            "mondays and fridays at 9": "0 9 * * 1,5",
            "every mon,wed,fri at 9": "0 9 * * 1,3,5",
            "every tuesday and thursday at 18:15": "15 18 * * 2,4",
            "sundays at noon": "0 12 * * 0",
            "weekly": "0 0 * * 0",
            "weekly on tuesday at 8": "0 8 * * 2",
            "every week on fri at 17:00": "0 17 * * 5",
        })

    def test_monthly_forms(self):
        self.assertParses({
            "monthly": "0 0 1 * *",
            "monthly on the 1st at 9": "0 9 1 * *",
            "monthly on day 15 at 9:30am": "30 9 15 * *",
            "every month on the 1st at 9": "0 9 1 * *",
            "on day 15 of every month at 9": "0 9 15 * *",
            "on the 31st of every month at 23:59": "59 23 31 * *",
        })

    def test_aliases(self):
        self.assertParses({
            "@daily": "0 0 * * *",
            "@midnight": "0 0 * * *",
            "@hourly": "0 * * * *",
            "@weekly": "0 0 * * 0",
            "@monthly": "0 0 1 * *",
        })

    def test_rejects_with_examples(self):
        bad = [
            "", "sometimes", "every now and then", "whenever",
            "tomorrow at 9", "today at 9", "next monday at 9",
            "every other day at 9", "banana", "every funday at 9",
            "every day at 25:00", "every day at 9:99",
            "every day at 13pm", "every day at banana",
            "every 0 minutes", "every 60 minutes",
            "every 90 minutes", "every 0 hours", "every 24 hours",
            "monthly on the 32nd at 9", "monthly on day 0 at 9",
            "every 15 minutes on weekdays",
        ]
        for text in bad:
            with self.subTest(text=text):
                with self.assertRaises(ValueError) as caught:
                    parse_natural_schedule(text)
                self.assertIn("examples:", str(caught.exception))

    def test_one_shot_and_vague_reasons_are_named(self):
        with self.assertRaises(ValueError) as caught:
            parse_natural_schedule("tomorrow at 9")
        self.assertIn("one-shot", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            parse_natural_schedule("sometimes")
        self.assertIn("vague", str(caught.exception))


class ValidateJobTests(unittest.TestCase):
    def test_natural_language_canonicalizes_with_schedule_text(self):
        job = validate_job({
            "id": "standup", "schedule": "every weekday at 9am",
            "prompt": "summarize"})
        self.assertEqual(job["schedule"], "0 9 * * 1-5")
        self.assertEqual(job["schedule_text"], "every weekday at 9am")

    def test_plain_cron_unchanged_without_schedule_text(self):
        job = validate_job({
            "id": "plain", "schedule": "0 9 * * 1", "prompt": "x"})
        self.assertEqual(job["schedule"], "0 9 * * 1")
        self.assertNotIn("schedule_text", job)

    def test_stored_natural_job_survives_revalidation(self):
        stored = validate_job({
            "id": "standup", "schedule": "mondays at 9",
            "prompt": "x"})
        again = validate_job(dict(stored))
        self.assertEqual(again["schedule"], "0 9 * * 1")
        self.assertEqual(again["schedule_text"], "mondays at 9")

    def test_bad_cron_shaped_schedule_keeps_cron_error(self):
        with self.assertRaises(ValueError) as caught:
            validate_job({
                "id": "bad", "schedule": "99 * * * *", "prompt": "x"})
        self.assertIn("minute value out of range",
                      str(caught.exception))

    def test_unsupported_schedule_rejected(self):
        with self.assertRaises(ValueError) as caught:
            validate_job({
                "id": "bad", "schedule": "sometimes", "prompt": "x"})
        self.assertIn("examples:", str(caught.exception))

    def test_store_round_trip_keeps_schedule_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CronStore(os.path.join(tmp, "cron"))
            store.add_job({
                "id": "standup", "schedule": "weekdays at 09:00",
                "prompt": "x"})
            loaded = CronStore(store.cron_dir).get_job("standup")
            self.assertEqual(loaded["schedule"], "0 9 * * 1-5")
            self.assertEqual(loaded["schedule_text"],
                             "weekdays at 09:00")
            with open(store.jobs_path, encoding="utf-8") as handle:
                raw = json.load(handle)["jobs"][0]
            self.assertEqual(raw["schedule"], "0 9 * * 1-5")


class CliTests(unittest.TestCase):
    def run_cli(self, tmp, *argv):
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "src"),
                   STYX_HOME=os.path.join(tmp, "styx"),
                   STYX_WORKSPACE=tmp)
        return subprocess.run(
            [sys.executable, "-m", "styx_harness.cli", *argv],
            capture_output=True, text=True, env=env, cwd=tmp,
            timeout=60)

    def test_cron_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            parsed = self.run_cli(
                tmp, "cron", "parse", "every weekday at 9am")
            self.assertEqual(parsed.returncode, 0, parsed.stderr)
            self.assertIn("schedule: 0 9 * * 1-5", parsed.stdout)
            self.assertIn('from: "every weekday at 9am"',
                          parsed.stdout)
            self.assertIn("next fire:", parsed.stdout)
            plain = self.run_cli(tmp, "cron", "parse", "0 9 * * 1")
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertIn("schedule: 0 9 * * 1", plain.stdout)
            bad = self.run_cli(tmp, "cron", "parse", "sometimes")
            self.assertEqual(bad.returncode, 1)
            self.assertIn("examples:", bad.stderr)

    def test_cron_add_natural_language_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            added = self.run_cli(
                tmp, "cron", "add", "standup", "--schedule",
                "every weekday at 9am", "--prompt", "standup notes")
            self.assertEqual(added.returncode, 0, added.stderr)
            self.assertIn("schedule 0 9 * * 1-5", added.stdout)
            self.assertIn('Schedule text: "every weekday at 9am"',
                          added.stdout)
            listed = self.run_cli(tmp, "cron", "list")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertIn("0 9 * * 1-5", listed.stdout)
            self.assertIn('"every weekday at 9am"', listed.stdout)
            shown = self.run_cli(tmp, "cron", "show", "standup")
            job = json.loads(shown.stdout)
            self.assertEqual(job["schedule"], "0 9 * * 1-5")
            self.assertEqual(job["schedule_text"],
                             "every weekday at 9am")

    def test_cron_add_plain_cron_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            added = self.run_cli(
                tmp, "cron", "add", "weekly-job", "--schedule",
                "0 9 * * 1", "--prompt", "weekly")
            self.assertEqual(added.returncode, 0, added.stderr)
            self.assertIn("schedule 0 9 * * 1", added.stdout)
            self.assertNotIn("Schedule text:", added.stdout)

    def test_cron_parse_bad_cron_keeps_cron_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_cli(tmp, "cron", "parse", "99 * * * *")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("out of range", result.stderr)


class ReviewFixTests(unittest.TestCase):
    def test_dotted_meridiem_forms(self):
        self.assertEqual(parse_natural_schedule("every day at 9 a.m."),
                         "0 9 * * *")
        self.assertEqual(parse_natural_schedule("daily at 9:30 p.m."),
                         "30 21 * * *")
        self.assertEqual(parse_natural_schedule("daily at 9 a.m"),
                         "0 9 * * *")

    def test_mismatched_schedule_text_is_dropped(self):
        job = validate_job({
            "id": "x", "schedule": "0 9 * * 1",
            "schedule_text": "every day at 9\nFAKE \x1b[31mred",
            "prompt": "p"})
        self.assertNotIn("schedule_text", job)

    def test_matching_schedule_text_collapsed_and_kept(self):
        job = validate_job({
            "id": "x", "schedule": "0 9 * * 1-5",
            "schedule_text": "every   weekday\nat 9am",
            "prompt": "p"})
        self.assertEqual(job["schedule_text"], "every weekday at 9am")


if __name__ == "__main__":
    unittest.main()
