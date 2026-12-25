"""Stage 63 revoked-skills list tests (Hermes v1.1.0 delta).

A revoked name is blocked at discovery from every source
(case-insensitively), invoke explains the revocation, a corrupt
deny list fails closed instead of un-revoking everything, and the
CLI revoke/unrevoke/revoked actions manage the list on disk.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.skills import (SkillLibrary, load_revoked,
                                revoke_skill, revoked_path,
                                unrevoke_skill)


def write_skill(root, name, description="does things"):
    path = os.path.join(root, name)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "SKILL.md"), "w",
              encoding="utf-8") as handle:
        handle.write("---\nname: %s\ndescription: %s\n---\nbody of %s\n"
                     % (name, description, name))


class RevokedDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.ws)
        write_skill(os.path.join(self.home, "skills"), "good")
        write_skill(os.path.join(self.home, "skills"), "bad")

    def discover(self, **kw):
        return SkillLibrary.discover(self.ws, trusted=True,
                                     styx_home=self.home, **kw)

    def test_no_list_no_block(self):
        library = self.discover()
        self.assertEqual(library.names(), ["bad", "good"])
        self.assertEqual(library.revoked, {})
        self.assertEqual(library.revoked_error, "")

    def test_revoked_blocked_with_reason_and_warning(self):
        revoke_skill(self.home, "bad", reason="exfiltrates keys")
        library = self.discover()
        self.assertEqual(library.names(), ["good"])
        self.assertEqual(library.revoked_names(), ["bad"])
        self.assertTrue(any("Blocked revoked skill 'bad'" in w
                            and "exfiltrates keys" in w
                            for w in library.warnings))
        self.assertNotIn("bad", library.render_index())

    def test_invoke_revoked_explains(self):
        revoke_skill(self.home, "bad", reason="exfiltrates keys")
        library = self.discover()
        with self.assertRaises(ValueError) as ctx:
            library.invoke("bad")
        self.assertIn("revoked", str(ctx.exception))
        self.assertIn("exfiltrates keys", str(ctx.exception))
        self.assertIn("unrevoke", str(ctx.exception))

    def test_case_insensitive_match(self):
        revoke_skill(self.home, "BAD")
        library = self.discover()
        self.assertEqual(library.names(), ["good"])
        with self.assertRaises(ValueError):
            library.invoke("Bad")

    def test_project_copy_cannot_dodge_revocation(self):
        write_skill(os.path.join(self.ws, ".styx", "skills"), "bad")
        revoke_skill(self.home, "bad")
        library = self.discover()
        self.assertEqual(library.names(), ["good"])

    def test_revoked_name_not_present_still_listed(self):
        revoke_skill(self.home, "ghost", reason="pre-emptive")
        library = self.discover()
        self.assertEqual(library.names(), ["bad", "good"])
        self.assertEqual(library.revoked_names(), ["ghost"])
        with self.assertRaises(ValueError):
            library.invoke("ghost")

    def test_unrevoke_restores(self):
        revoke_skill(self.home, "bad")
        self.assertTrue(unrevoke_skill(self.home, "bad"))
        self.assertFalse(unrevoke_skill(self.home, "bad"))
        self.assertEqual(self.discover().names(), ["bad", "good"])

    def test_revoke_refresh_updates_reason(self):
        revoke_skill(self.home, "bad", reason="first")
        entry = revoke_skill(self.home, "bad", reason="second")
        self.assertEqual(entry["reason"], "second")
        entries, error = load_revoked(self.home)
        self.assertEqual(error, "")
        self.assertEqual(len(entries), 1)

    def test_hand_edited_shapes_accepted(self):
        os.makedirs(self.home, exist_ok=True)
        with open(revoked_path(self.home), "w",
                  encoding="utf-8") as handle:
            json.dump(["bad"], handle)
        self.assertEqual(self.discover().names(), ["good"])
        with open(revoked_path(self.home), "w",
                  encoding="utf-8") as handle:
            json.dump({"revoked": [{"name": "good"}]}, handle)
        self.assertEqual(self.discover().names(), ["bad"])

    def test_corrupt_list_fails_closed_and_keeps_file(self):
        os.makedirs(self.home, exist_ok=True)
        with open(revoked_path(self.home), "w",
                  encoding="utf-8") as handle:
            handle.write("{not json")
        library = self.discover()
        self.assertEqual(library.names(), [])
        self.assertIn("unreadable", library.revoked_error)
        self.assertTrue(any("Blocked all 2" in w
                            for w in library.warnings))
        # File left in place for repair, never quarantined away.
        self.assertTrue(os.path.isfile(revoked_path(self.home)))
        with self.assertRaises(ValueError):
            library.invoke("good")

    def test_wrong_shape_fails_closed(self):
        os.makedirs(self.home, exist_ok=True)
        with open(revoked_path(self.home), "w",
                  encoding="utf-8") as handle:
            json.dump({"revoked": [42]}, handle)
        library = self.discover()
        self.assertEqual(library.names(), [])
        self.assertIn("unexpected shape", library.revoked_error)

    def test_revoke_refuses_to_overwrite_corrupt_list(self):
        os.makedirs(self.home, exist_ok=True)
        with open(revoked_path(self.home), "w",
                  encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(ValueError):
            revoke_skill(self.home, "bad")
        with self.assertRaises(ValueError):
            unrevoke_skill(self.home, "bad")
        with open(revoked_path(self.home), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")

    def test_revoke_after_discover_blocks_live_invoke(self):
        library = self.discover()
        self.assertIn("body of bad", library.invoke("bad"))
        revoke_skill(self.home, "bad", reason="just found out")
        with self.assertRaises(ValueError) as ctx:
            library.invoke("bad")
        self.assertIn("just found out", str(ctx.exception))
        # And unrevoking live re-enables the same library object
        # only for skills still present in its snapshot.
        unrevoke_skill(self.home, "bad")
        self.assertIn("body of bad", library.invoke("bad"))

    def test_non_string_entry_name_fails_closed(self):
        os.makedirs(self.home, exist_ok=True)
        for raw in ({"revoked": [{"name": ["bad"]}]},
                    {"revoked": [{"name": True}]},
                    {"revoked": [{"name": "bad", "reason": 3}]}):
            with open(revoked_path(self.home), "w",
                      encoding="utf-8") as handle:
                json.dump(raw, handle)
            library = self.discover()
            self.assertEqual(library.names(), [], raw)
            self.assertIn("unexpected shape", library.revoked_error)

    def test_casefold_matching(self):
        write_skill(os.path.join(self.home, "skills"), "straße")
        revoke_skill(self.home, "STRASSE")
        library = self.discover()
        self.assertNotIn("straße", library.names())

    def test_re_revoke_without_reason_keeps_reason(self):
        revoke_skill(self.home, "bad", reason="first")
        entry = revoke_skill(self.home, "bad")
        self.assertEqual(entry["reason"], "first")

    def test_restore_and_consolidation_refuse_revoked(self):
        from styx_harness.learning import LearningStore

        store = LearningStore(os.path.join(self.tmp.name, "data"),
                              workspace=self.ws, trusted=True,
                              styx_home=self.home)
        archive = os.path.join(self.home, "skills", ".archive", "bad")
        os.makedirs(archive, exist_ok=True)
        with open(os.path.join(archive, "SKILL.md"), "w",
                  encoding="utf-8") as handle:
            handle.write("---\nname: bad\ndescription: x\n---\nbody\n")
        # Remove the live copy so restore would otherwise succeed.
        import shutil
        shutil.rmtree(os.path.join(self.home, "skills", "bad"))
        revoke_skill(self.home, "bad", reason="unsafe")
        with self.assertRaises(ValueError) as ctx:
            store.restore_skill("bad")
        self.assertIn("revoked", str(ctx.exception))
        self.assertTrue(os.path.isdir(archive))
        # Consolidation must not propose merging a revoked skill
        # into a loadable one (identical twins would otherwise pair).
        write_skill(os.path.join(self.home, "skills"), "twin-a",
                    description="same trigger words here")
        write_skill(os.path.join(self.home, "skills"), "twin-b",
                    description="same trigger words here")
        revoke_skill(self.home, "twin-b")
        proposals = store._propose_consolidations()
        for proposal in proposals:
            self.assertNotIn("twin-b", json.dumps(proposal))

    def test_marketplace_install_refuses_revoked(self):
        from styx_harness.marketplace import (MarketplaceError,
                                             artifact_checksum,
                                             install_entry, load_catalog)

        artifact = {"files": {"SKILL.md":
                              "---\nname: bad\ndescription: x\n"
                              "---\nbody\n"}}
        index = {"entries": [{
            "kind": "skill", "name": "bad", "version": "1.0.0",
            "description": "x", "publisher": "acme", "tags": [],
            "checksum": artifact_checksum(artifact),
            "artifact": artifact}]}
        index_path = os.path.join(self.tmp.name, "catalog.json")
        with open(index_path, "w", encoding="utf-8") as handle:
            json.dump(index, handle)
        entry = load_catalog([index_path]).entries[0]
        revoke_skill(self.home, "bad", reason="unsafe")
        with self.assertRaises(MarketplaceError) as ctx:
            install_entry(entry, self.home, approval="whatever")
        self.assertIn("revoked", str(ctx.exception))

    def test_empty_name_rejected(self):
        with self.assertRaises(ValueError):
            revoke_skill(self.home, "  ")
        with self.assertRaises(ValueError):
            unrevoke_skill(self.home, "")


class RevokedCliTests(unittest.TestCase):
    def run_cli(self, home, ws, action, name="", reason=""):
        from styx_harness.cli import build_parser, cmd_skills

        # STYX_HOME is the profile base; default profile home is
        # the base itself, so the revocation file lands in `home`.
        parsed = build_parser().parse_args(
            ["skills", action] + ([name] if name else [])
            + (["--reason", reason] if reason else [])
            + ["--workspace", ws,
               "--data-dir", os.path.join(ws, "data")])
        old = os.environ.get("STYX_HOME")
        os.environ["STYX_HOME"] = home
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cmd_skills(parsed)
        finally:
            if old is None:
                os.environ.pop("STYX_HOME", None)
            else:
                os.environ["STYX_HOME"] = old
        return code, out.getvalue(), err.getvalue()

    def test_cli_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            write_skill(os.path.join(home, "skills"), "bad")
            code, out, _ = self.run_cli(home, ws, "revoked")
            self.assertEqual((code, "no revoked" in out), (0, True))
            code, out, _ = self.run_cli(home, ws, "revoke", "bad",
                                        reason="unsafe")
            self.assertEqual(code, 0)
            self.assertIn("Revoked skill bad (unsafe)", out)
            code, out, _ = self.run_cli(home, ws, "revoked")
            self.assertEqual(code, 0)
            self.assertIn("bad", out)
            self.assertIn("unsafe", out)
            code, out, _ = self.run_cli(home, ws, "list")
            self.assertEqual(code, 0)
            self.assertIn("[revoked]", out)
            code, out, _ = self.run_cli(home, ws, "show", "bad")
            self.assertEqual(code, 1)
            code, out, _ = self.run_cli(home, ws, "unrevoke", "bad")
            self.assertEqual(code, 0)
            self.assertIn("Unrevoked skill bad", out)
            code, out, _ = self.run_cli(home, ws, "unrevoke", "bad")
            self.assertEqual(code, 0)
            self.assertIn("was not revoked", out)


if __name__ == "__main__":
    unittest.main()
