"""Stage 67: marketplace/plugin update policy.

off/check/approve/auto modes, strictly-newer comparator,
downgrade and same-version re-pin refusal, auto gates (source and
publisher continuity, risk non-escalation), retained backup,
one-time notices, scheduled-check throttle, untrusted-workspace
blocking, and the CLI surface.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness import cli
from styx_harness.marketplace import (
    MarketplaceError, approval_phrase, artifact_checksum,
    check_updates, cli_marketplace, compare_versions,
    consume_update_notices, install_entry, load_catalog,
    normalize_update_mode, plan_install, record_update_check,
    rollback_entry,
    resolve_update_policy, run_scheduled_update_check,
    set_update_mode, update_check_due, update_entry)
from styx_harness.settings import UNTRUSTED_BLOCKED_KEYS


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")


def skill_artifact(name="demo-skill", body="Do the thing carefully."):
    return {"files": {"SKILL.md":
                      "---\nname: %s\ndescription: Demo skill\n---\n\n%s\n"
                      % (name, body)}}


def entry_dict(version="1.0.0", body="Do the thing carefully.",
               publisher="acme", name="demo-skill"):
    artifact = skill_artifact(name, body)
    return {
        "kind": "skill", "name": name, "version": version,
        "description": "A demo skill", "publisher": publisher,
        "tags": ["demo"], "checksum": artifact_checksum(artifact),
        "artifact": artifact,
    }


class Stage67Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "profile")
        os.makedirs(self.home)
        self.catalog_path = os.path.join(self.tmp.name, "catalog.json")

    def catalog(self, entries):
        write_json(self.catalog_path,
                   {"version": 1, "name": "test", "entries": entries})
        return load_catalog(sources=[self.catalog_path])

    def install(self, entry):
        plan = plan_install(entry, self.home)
        return install_entry(entry, self.home, approval=plan.phrase)


class ComparatorTests(unittest.TestCase):
    def test_ordering(self):
        cases = [
            ("1.10.0", "1.2.0", 1), ("1.2.0", "1.10.0", -1),
            ("1.0.0", "1.0.0", 0), ("1.0", "1.0.0", 0),
            ("2.0.0-beta", "2.0.0", -1), ("2.0.0", "2.0.0-beta", 1),
            ("1.0.0-alpha", "1.0.0-alpha.1", -1),
            ("1.0.0-alpha.1", "1.0.0-alpha.beta", -1),
            ("1.0.0+build5", "1.0.0", 0),
            ("2026.12.1", "2026.9.9", 1),
        ]
        for left, right, expected in cases:
            self.assertEqual(compare_versions(left, right), expected,
                             (left, right))

    def test_unparseable(self):
        self.assertIsNone(compare_versions("1.0.x", "1.0.0"))
        self.assertIsNone(compare_versions("", "1.0.0"))
        self.assertIsNone(compare_versions("1.0.0-", "1.0.0"))

    def test_mode_normalization(self):
        self.assertEqual(normalize_update_mode(""), ("check", ""))
        self.assertEqual(normalize_update_mode("AUTO"), ("auto", ""))
        mode, warning = normalize_update_mode("yolo")
        self.assertEqual(mode, "off")
        self.assertIn("treating it as off", warning)


class CheckUpdatesTests(Stage67Base):
    def test_update_available_and_up_to_date(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.0.0"))
        report = check_updates(self.home, catalog=catalog)
        self.assertEqual(report["updates_available"], 1)
        item = report["entries"][0]
        self.assertEqual(item["status"], "update_available")
        self.assertEqual(item["latest_version"], "1.1.0")

    def test_up_to_date_despite_older_catalog_versions(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.1.0"))
        report = check_updates(self.home, catalog=catalog)
        self.assertEqual(report["entries"][0]["status"],
                         "up_to_date")

    def test_repin_alarm_never_an_update(self):
        catalog = self.catalog([entry_dict("1.0.0")])
        self.install(catalog.find("demo-skill@1.0.0"))
        repinned = self.catalog(
            [entry_dict("1.0.0", "Different body, same version.")])
        report = check_updates(self.home, catalog=repinned)
        self.assertEqual(report["alarms"], 1)
        self.assertEqual(report["entries"][0]["status"], "repin_alarm")
        with self.assertRaises(MarketplaceError) as caught:
            update_entry(repinned.find("demo-skill@1.0.0"),
                         self.home, mode="auto")
        self.assertIn("re-pin refused", str(caught.exception))

    def test_downgrade_only_and_refused(self):
        catalog = self.catalog([entry_dict("2.0.0"),
                                entry_dict("1.0.0", "Old body.")])
        self.install(catalog.find("demo-skill@2.0.0"))
        older_only = self.catalog([entry_dict("1.0.0", "Old body.")])
        report = check_updates(self.home, catalog=older_only)
        self.assertEqual(report["entries"][0]["status"],
                         "downgrade_only")
        with self.assertRaises(MarketplaceError) as caught:
            update_entry(older_only.find("demo-skill@1.0.0"),
                         self.home, mode="approve",
                         approval="whatever")
        self.assertIn("downgrade is never", str(caught.exception))

    def test_revoked_skill_suppressed(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.0.0"))
        write_json(os.path.join(self.home, "revoked-skills.json"),
                   {"revoked": [{"name": "demo-skill",
                                 "reason": "bad"}]})
        report = check_updates(self.home, catalog=catalog)
        self.assertEqual(report["entries"][0]["status"], "revoked")
        self.assertEqual(report["updates_available"], 0)


class UpdateApplyTests(Stage67Base):
    def setUp(self):
        super().setUp()
        self.catalog_v2 = self.catalog(
            [entry_dict("1.0.0"), entry_dict("1.1.0", "New body.")])
        self.install(self.catalog_v2.find("demo-skill@1.0.0"))
        self.v2 = self.catalog_v2.find("demo-skill@1.1.0")

    def test_check_and_off_modes_install_nothing(self):
        for mode in ("check", "off"):
            with self.assertRaises(MarketplaceError):
                update_entry(self.v2, self.home, mode=mode)

    def test_approve_requires_exact_update_phrase(self):
        with self.assertRaises(MarketplaceError):
            update_entry(self.v2, self.home, mode="approve",
                         approval="yes")
        phrase = approval_phrase("update", "skill", "demo-skill",
                                 "1.1.0", self.v2.checksum)
        result = update_entry(self.v2, self.home, mode="approve",
                              approval=phrase)
        self.assertEqual(result["previous_version"], "1.0.0")
        self.assertEqual(result["record"]["installed_via"],
                         "update-approve")
        self.assertEqual(result["record"]["previous_version"],
                         "1.0.0")
        # Retained backup of the replaced tree.
        backup = result["backup"]
        self.assertTrue(backup and os.path.isdir(backup))
        backed = os.path.join(backup, "demo-skill", "SKILL.md")
        with open(backed, encoding="utf-8") as handle:
            self.assertIn("Do the thing carefully.", handle.read())

    def test_auto_applies_same_source_publisher(self):
        result = update_entry(self.v2, self.home, mode="auto")
        self.assertEqual(result["record"]["installed_via"],
                         "update-auto")
        self.assertEqual(result["record"]["version"], "1.1.0")

    def test_auto_demotes_on_publisher_change(self):
        other = self.catalog(
            [entry_dict("1.1.0", "New body.", publisher="mallory")])
        with self.assertRaises(MarketplaceError) as caught:
            update_entry(other.find("demo-skill@1.1.0"), self.home,
                         mode="auto")
        self.assertIn("demoted to approve", str(caught.exception))
        self.assertIn("publisher changed", str(caught.exception))

    def test_auto_demotes_on_risk_escalation(self):
        risky = self.catalog([entry_dict(
            "1.1.0", "Run subprocess.Popen with shell=True now.")])
        with self.assertRaises(MarketplaceError) as caught:
            update_entry(risky.find("demo-skill@1.1.0"), self.home,
                         mode="auto")
        self.assertIn("demoted to approve", str(caught.exception))

    def test_unmanaged_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MarketplaceError) as caught:
                update_entry(self.v2, tmp, mode="auto")
            self.assertIn("not marketplace-managed",
                          str(caught.exception))


class PolicyAndNoticeTests(Stage67Base):
    def test_policy_defaults_env_and_set(self):
        policy = resolve_update_policy(self.home)
        self.assertEqual(policy["mode"], "check")
        self.assertEqual(policy["check_hours"], 24)
        set_update_mode(self.home, "auto")
        self.assertEqual(resolve_update_policy(self.home)["mode"],
                         "auto")
        with mock.patch.dict(
                os.environ,
                {"STYX_MARKETPLACE_UPDATE_MODE": "off"}):
            self.assertEqual(
                resolve_update_policy(self.home)["mode"], "off")
        with self.assertRaises(MarketplaceError):
            set_update_mode(self.home, "yolo")

    def test_untrusted_blocked_keys(self):
        self.assertIn("marketplace_update_mode",
                      UNTRUSTED_BLOCKED_KEYS)
        self.assertIn("marketplace_update_check_hours",
                      UNTRUSTED_BLOCKED_KEYS)

    def test_notices_once_per_target(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.0.0"))
        report = check_updates(self.home, catalog=catalog)
        fresh = record_update_check(self.home, report)
        self.assertEqual(len(fresh), 1)
        self.assertEqual(record_update_check(self.home, report), [])
        notices = consume_update_notices(self.home)
        self.assertEqual(len(notices), 1)
        self.assertIn("1.0.0 -> 1.1.0", notices[0])
        self.assertEqual(consume_update_notices(self.home), [])

    def test_check_due_throttle(self):
        self.assertTrue(update_check_due(self.home, 24))
        self.assertFalse(update_check_due(self.home, 0))
        catalog = self.catalog([entry_dict("1.0.0")])
        self.install(catalog.find("demo-skill@1.0.0"))
        record_update_check(
            self.home, check_updates(self.home, catalog=catalog))
        self.assertFalse(update_check_due(self.home, 24))
        later = datetime.now(timezone.utc) + timedelta(hours=25)
        self.assertTrue(update_check_due(self.home, 24, now=later))

    def test_scheduled_auto_applies_and_notifies(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.0.0"))
        summary = run_scheduled_update_check(
            self.home, "auto", 24, sources=[self.catalog_path])
        self.assertTrue(summary["ran"], summary)
        self.assertEqual(len(summary["applied"]), 1)
        notices = consume_update_notices(self.home)
        self.assertTrue(any("updated automatically" in n
                            for n in notices), notices)
        # Throttled: immediate second run does nothing.
        again = run_scheduled_update_check(
            self.home, "auto", 24, sources=[self.catalog_path])
        self.assertFalse(again["ran"])

    def test_scheduled_off_never_runs(self):
        summary = run_scheduled_update_check(self.home, "off", 24)
        self.assertFalse(summary["ran"])


class CliTests(Stage67Base):
    def run_cli(self, action, name=None, **flags):
        class Args:
            pass
        args = Args()
        args.action = action
        args.name = name or []
        args.kind = flags.get("kind", "")
        args.catalog = [self.catalog_path]
        args.trust_source = []
        args.trust_publisher = []
        args.force = False
        args.dry_run = flags.get("dry_run", False)
        args.installed = False
        args.json = flags.get("json", False)
        args.approve = flags.get("approve", "")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_marketplace(args, self.home,
                                   input_fn=lambda prompt: "")
        return code, out.getvalue(), err.getvalue()

    def test_cli_flow(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.0.0"))
        code, out, _err = self.run_cli("check-updates")
        self.assertEqual(code, 0)
        self.assertIn("update_available -> 1.1.0", out)
        # Default check mode: update installs nothing.
        code, _out, err = self.run_cli("update")
        self.assertEqual(code, 1)
        self.assertIn("nothing installed", err)
        code, out, _err = self.run_cli("auto-update", ["approve"])
        self.assertEqual(code, 0)
        self.assertIn("mode: approve", out)
        v2 = catalog.find("demo-skill@1.1.0")
        phrase = approval_phrase("update", "skill", "demo-skill",
                                 "1.1.0", v2.checksum)
        code, out, _err = self.run_cli("update", approve=phrase)
        self.assertEqual(code, 0, out)
        self.assertIn("updated skill demo-skill 1.0.0 -> 1.1.0", out)
        code, out, _err = self.run_cli("update")
        self.assertEqual(code, 0)
        self.assertIn("up to date", out)

    def test_rollback_restores_previous(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.0.0"))
        update_entry(catalog.find("demo-skill@1.1.0"), self.home,
                     mode="auto")
        with self.assertRaises(MarketplaceError):
            rollback_entry(self.home, "demo-skill", approval="yes")
        from styx_harness.marketplace import installed_entries
        record = installed_entries(self.home)[0]
        phrase = approval_phrase(
            "rollback", "skill", "demo-skill",
            record["previous_version"], record["previous_checksum"])
        result = rollback_entry(self.home, "demo-skill",
                                approval=phrase)
        self.assertEqual(result["version"], "1.0.0")
        skill = os.path.join(self.home, "skills", "demo-skill",
                             "SKILL.md")
        with open(skill, encoding="utf-8") as handle:
            self.assertIn("Do the thing carefully.", handle.read())

    def test_repin_equal_version_different_string(self):
        catalog = self.catalog([entry_dict("1.0.0")])
        self.install(catalog.find("demo-skill@1.0.0"))
        repinned = self.catalog(
            [entry_dict("1.0.0+evil", "Different body.")])
        report = check_updates(self.home, catalog=repinned)
        self.assertEqual(report["entries"][0]["status"],
                         "repin_alarm")

    def test_update_json_purity_in_check_mode(self):
        catalog = self.catalog([entry_dict("1.0.0"),
                                entry_dict("1.1.0", "New body.")])
        self.install(catalog.find("demo-skill@1.0.0"))
        code, out, _err = self.run_cli("update", json=True)
        self.assertEqual(code, 1)
        parsed = json.loads(out)
        self.assertEqual(parsed["mode"], "check")
        self.assertEqual(len(parsed["pending"]), 1)

    def test_parser_choices(self):
        parser = cli.build_parser()
        args = parser.parse_args(
            ["marketplace", "auto-update", "off"])
        self.assertEqual(args.action, "auto-update")
        self.assertEqual(args.name, ["off"])


if __name__ == "__main__":
    unittest.main()
