"""Stage 51: shared projects across isolated profiles.

A project registers one existing directory under a name, owned by
one profile, optionally shared with named profiles or all of
them. Visibility is the whole grant: trust and approvals still
apply when the directory is opened. Unshared projects do not leak
their existence, only the owner shares/unshares/removes, and a
corrupt registry is a loud error, never a silent wipe.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.desktop.state import AppState
from styx_harness.desktop import server as server_module
from styx_harness.projects import ProjectRegistryError, ProjectStore

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.base = os.path.join(self.tmp, "styx")
        self.proj = os.path.join(self.tmp, "proj")
        os.makedirs(self.proj)
        self.store = ProjectStore(self.base)

    def add_demo(self, **kw):
        return self.store.add("demo", self.proj, owner="alpha", **kw)


class TestStoreVisibility(StoreCase):
    def test_add_and_list_owner_visibility(self):
        added = self.add_demo(description="Demo project")
        self.assertEqual(added["access"], "owner")
        self.assertTrue(added["path_exists"])
        self.assertEqual(added["path"], os.path.abspath(self.proj))
        self.assertEqual(added["shared_with"], [])
        listed = self.store.list_for("alpha")
        self.assertEqual([p["name"] for p in listed], ["demo"])
        self.assertEqual(listed[0]["description"], "Demo project")
        self.assertEqual(listed[0]["owner"], "alpha")
        self.assertTrue(listed[0]["created_at"].endswith("Z"))
        self.assertEqual(listed[0]["created_at"],
                         listed[0]["updated_at"])

    def test_other_profile_cannot_see_unshared(self):
        self.add_demo()
        self.assertEqual(self.store.list_for("beta"), [])
        with self.assertRaises(ValueError) as hidden:
            self.store.get("demo", "beta")
        with self.assertRaises(ValueError) as missing:
            self.store.get("nope", "beta")
        # Same shape: existence of an unshared project never leaks.
        self.assertEqual(str(hidden.exception),
                         "project 'demo' not found")
        self.assertEqual(str(missing.exception),
                         "project 'nope' not found")

    def test_share_grants_and_unshare_revokes(self):
        self.add_demo()
        shared = self.store.share("demo", "alpha", ["beta"])
        self.assertEqual(shared["shared_with"], ["beta"])
        seen = self.store.list_for("beta")
        self.assertEqual([p["name"] for p in seen], ["demo"])
        self.assertEqual(seen[0]["access"], "shared")
        self.assertEqual(self.store.get("demo", "beta")["owner"],
                         "alpha")
        self.store.unshare("demo", "alpha", ["beta"])
        self.assertEqual(self.store.list_for("beta"), [])
        with self.assertRaises(ValueError):
            self.store.get("demo", "beta")

    def test_share_all_visibility(self):
        self.add_demo(shared_with=["*"])
        for profile in ("beta", "gamma", "default"):
            seen = self.store.list_for(profile)
            self.assertEqual([p["name"] for p in seen], ["demo"])
            self.assertEqual(seen[0]["access"], "all")
        # Owner access wins over the all-profiles grant.
        self.assertEqual(self.store.list_for("alpha")[0]["access"],
                         "owner")

    def test_unshare_specific_while_all_is_an_error(self):
        self.add_demo(shared_with=["*"])
        with self.assertRaises(ValueError) as ctx:
            self.store.unshare("demo", "alpha", ["beta"])
        self.assertIn("all profiles", str(ctx.exception))
        # The failed unshare changed nothing.
        self.assertEqual(self.store.get("demo", "beta")["access"],
                         "all")
        cleared = self.store.unshare("demo", "alpha", ["*"])
        self.assertEqual(cleared["shared_with"], [])
        self.assertEqual(self.store.list_for("beta"), [])

    def test_share_normalizes_owner_dupes_and_order(self):
        added = self.add_demo(shared_with=["gamma", "alpha", "beta",
                                           "beta"])
        self.assertEqual(added["shared_with"], ["beta", "gamma"])
        again = self.store.share("demo", "alpha", ["alpha", "beta"])
        self.assertEqual(again["shared_with"], ["beta", "gamma"])
        self.assertGreater(again["updated_at"], added["updated_at"])


class TestStoreRules(StoreCase):
    def test_owner_only_share_unshare_remove(self):
        self.add_demo(shared_with=["beta"])
        for verb in (lambda: self.store.share("demo", "beta",
                                              ["gamma"]),
                     lambda: self.store.unshare("demo", "beta",
                                                ["beta"]),
                     lambda: self.store.remove("demo", "beta")):
            with self.assertRaises(ValueError) as ctx:
                verb()
            self.assertIn("only the owner (alpha)",
                          str(ctx.exception))
        # A profile that cannot see it learns nothing at all.
        with self.assertRaises(ValueError) as ctx:
            self.store.remove("demo", "gamma")
        self.assertEqual(str(ctx.exception),
                         "project 'demo' not found")
        removed = self.store.remove("demo", "alpha")
        self.assertEqual(removed["name"], "demo")
        self.assertEqual(self.store.list_for("alpha"), [])
        self.assertTrue(os.path.isdir(self.proj))

    def test_duplicate_name_rejected(self):
        self.add_demo()
        with self.assertRaises(ValueError) as ctx:
            self.store.add("demo", self.proj, owner="beta")
        self.assertIn("already exists", str(ctx.exception))
        self.assertEqual(self.store.get("demo", "alpha")["owner"],
                         "alpha")

    def test_invalid_name_path_and_profiles_rejected(self):
        for bad_name in ("", "Demo", "-demo", "has space", "a/b"):
            with self.assertRaises(ValueError):
                self.store.add(bad_name, self.proj, owner="alpha")
        with self.assertRaises(ValueError):
            self.store.add("demo", os.path.join(self.tmp, "missing"),
                           owner="alpha")
        a_file = os.path.join(self.tmp, "file.txt")
        with open(a_file, "w", encoding="utf-8") as handle:
            handle.write("x")
        with self.assertRaises(ValueError):
            self.store.add("demo", a_file, owner="alpha")
        with self.assertRaises(ValueError):
            self.store.add("demo", self.proj, owner="Bad Owner")
        with self.assertRaises(ValueError):
            self.add_demo(shared_with=["Bad Name"])
        self.assertEqual(self.store.list_for("alpha"), [])

    def test_persistence_across_store_instances(self):
        self.add_demo(shared_with=["beta"])
        fresh = ProjectStore(self.base)
        seen = fresh.list_for("beta")
        self.assertEqual([p["name"] for p in seen], ["demo"])
        with open(os.path.join(self.base, "projects.json"),
                  encoding="utf-8") as handle:
            registry = json.load(handle)
        self.assertEqual(registry["version"], 1)
        self.assertEqual(
            registry["projects"]["demo"]["shared_with"], ["beta"])
        # Atomic write leaves no tmp file behind.
        self.assertFalse(os.path.exists(
            os.path.join(self.base, "projects.json.tmp")))

    def test_base_resolution_mirrors_profile_store(self):
        with mock.patch.dict(os.environ, {"STYX_HOME": self.base}):
            self.assertEqual(ProjectStore().base,
                             os.path.abspath(self.base))
            self.assertEqual(ProjectStore().registry_path,
                             os.path.join(os.path.abspath(self.base),
                                          "projects.json"))

    def test_corrupt_registry_errors_and_is_never_wiped(self):
        os.makedirs(self.base)
        registry_path = os.path.join(self.base, "projects.json")
        with open(registry_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(ProjectRegistryError) as ctx:
            self.store.list_for("alpha")
        self.assertIn(registry_path, str(ctx.exception))
        with self.assertRaises(ProjectRegistryError):
            self.add_demo()
        with open(registry_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")

    def test_missing_path_is_reported_not_hidden(self):
        self.add_demo(shared_with=["beta"])
        shutil.rmtree(self.proj)
        seen = self.store.list_for("beta")
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0]["path_exists"])


class CliTests(unittest.TestCase):
    def run_cli(self, tmp, *argv):
        env = dict(os.environ, PYTHONPATH=os.path.join(REPO, "src"),
                   STYX_HOME=os.path.join(tmp, "styx"))
        env.pop("STYX_PROFILE", None)
        return subprocess.run(
            [sys.executable, "-m", "styx_harness.cli", *argv],
            capture_output=True, text=True, env=env, cwd=tmp,
            timeout=60)

    def test_cli_add_list_share_remove_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = os.path.join(tmp, "proj")
            os.makedirs(proj)
            added = self.run_cli(tmp, "--profile", "alpha", "project",
                                 "add", "demo", proj,
                                 "--description", "Demo project")
            self.assertEqual(added.returncode, 0, added.stderr)
            self.assertIn("Added project demo", added.stdout)
            self.assertIn("owner: alpha", added.stdout)

            hidden = self.run_cli(tmp, "--profile", "beta",
                                  "project", "list")
            self.assertEqual(hidden.returncode, 0, hidden.stderr)
            self.assertIn("no projects visible to profile beta",
                          hidden.stdout)
            shown_hidden = self.run_cli(tmp, "--profile", "beta",
                                        "project", "show", "demo")
            self.assertNotEqual(shown_hidden.returncode, 0)
            self.assertIn("not found", shown_hidden.stderr)

            shared = self.run_cli(tmp, "--profile", "alpha",
                                  "project", "share", "demo", "beta")
            self.assertEqual(shared.returncode, 0, shared.stderr)
            listed = self.run_cli(tmp, "--profile", "beta",
                                  "project", "list")
            self.assertIn("demo", listed.stdout)
            self.assertIn("owner alpha", listed.stdout)
            self.assertIn("access shared", listed.stdout)
            self.assertIn("shared_with beta", listed.stdout)

            refused = self.run_cli(tmp, "--profile", "alpha",
                                   "project", "remove", "demo")
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("--yes", refused.stderr)
            still = self.run_cli(tmp, "--profile", "beta",
                                 "project", "list")
            self.assertIn("demo", still.stdout)

            removed = self.run_cli(tmp, "--profile", "alpha",
                                   "project", "remove", "demo",
                                   "--yes")
            self.assertEqual(removed.returncode, 0, removed.stderr)
            self.assertIn("Removed project demo", removed.stdout)
            self.assertTrue(os.path.isdir(proj))
            empty = self.run_cli(tmp, "--profile", "alpha",
                                 "project", "list")
            self.assertIn("no projects visible", empty.stdout)

    def test_cli_errors_exit_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = os.path.join(tmp, "proj")
            os.makedirs(proj)
            bad_path = self.run_cli(tmp, "project", "add", "demo",
                                    os.path.join(tmp, "missing"))
            self.assertNotEqual(bad_path.returncode, 0)
            self.assertIn("not an existing directory",
                          bad_path.stderr)
            ok = self.run_cli(tmp, "--profile", "alpha", "project",
                              "add", "demo", proj, "--all")
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("* (all profiles)", ok.stdout)
            dupe = self.run_cli(tmp, "project", "add", "demo", proj)
            self.assertNotEqual(dupe.returncode, 0)
            both = self.run_cli(tmp, "--profile", "alpha", "project",
                                "share", "demo", "beta", "--all")
            self.assertNotEqual(both.returncode, 0)
            narrow = self.run_cli(tmp, "--profile", "alpha",
                                  "project", "unshare", "demo",
                                  "beta")
            self.assertNotEqual(narrow.returncode, 0)
            self.assertIn("all profiles", narrow.stderr)


def http_get(url):
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class DesktopProjectsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = os.path.join(self.tmp, "ws")
        os.makedirs(self.ws)
        self.home = os.path.join(self.tmp, "home")
        self._old_home = os.environ.get("STYX_HOME")
        os.environ["STYX_HOME"] = self.home
        self.addCleanup(self._restore_home)
        store = ProjectStore(self.home)
        for name in ("shared-one", "private-one", "open-one"):
            path = os.path.join(self.tmp, name)
            os.makedirs(path)
            shared = {"shared-one": ["beta"], "private-one": [],
                      "open-one": ["*"]}[name]
            store.add(name, path, owner="alpha", shared_with=shared)
        server_module.STATE = AppState(
            self.ws, os.path.join(self.tmp, "data"))
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), server_module.Handler)
        self.base = "http://127.0.0.1:%d/api" % (
            self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _restore_home(self):
        if self._old_home is None:
            os.environ.pop("STYX_HOME", None)
        else:
            os.environ["STYX_HOME"] = self._old_home

    def _stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)

    def test_api_projects_filters_by_selected_profile(self):
        server_module.STATE.profile_name = "beta"
        code, data = http_get(self.base + "/projects")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["current"], "beta")
        by_name = {p["name"]: p for p in data["projects"]}
        self.assertEqual(sorted(by_name), ["open-one", "shared-one"])
        self.assertEqual(by_name["shared-one"]["access"], "shared")
        self.assertEqual(by_name["open-one"]["access"], "all")
        self.assertTrue(by_name["shared-one"]["path_exists"])

        server_module.STATE.profile_name = "alpha"
        code, data = http_get(self.base + "/projects")
        self.assertEqual(code, 200, data)
        self.assertEqual(
            sorted(p["name"] for p in data["projects"]),
            ["open-one", "private-one", "shared-one"])
        self.assertTrue(all(p["access"] == "owner"
                            for p in data["projects"]))

        server_module.STATE.profile_name = "gamma"
        code, data = http_get(self.base + "/projects")
        self.assertEqual([p["name"] for p in data["projects"]],
                         ["open-one"])

    def test_renderer_wiring(self):
        with open(os.path.join(REPO, "desktop", "index.html"),
                  encoding="utf-8") as handle:
            index = handle.read()
        with open(os.path.join(REPO, "desktop", "app.js"),
                  encoding="utf-8") as handle:
            app = handle.read()
        self.assertIn('id="project-list"', index)
        self.assertIn("Projects", index)
        self.assertIn('api("/projects")', app)
        self.assertIn("loadProjects", app)
        # Click-to-open reuses the existing workspace-open path.
        self.assertIn('api("/workspace/open"', app)


if __name__ == "__main__":
    unittest.main()
