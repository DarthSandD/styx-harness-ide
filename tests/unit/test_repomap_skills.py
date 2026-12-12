"""Stage 2 repo-map and skills tests.

Repo-map: PageRank over the reference graph ranks the file everyone
depends on first, and rendering respects the token budget on a
synthetic large repo. Skills: discovery reads metadata only, bodies
load on invocation, project skills need trust.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.repomap import estimate_tokens, pagerank, render_repo_map
from styx_harness.skills import SkillLibrary, parse_frontmatter


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class RepoMapTests(unittest.TestCase):
    def test_pagerank_ranks_hub_first(self):
        graph = {
            "hub.py": {},
            "a.py": {"hub.py": 2.0},
            "b.py": {"hub.py": 1.0, "a.py": 1.0},
            "c.py": {"hub.py": 3.0},
        }
        scores = pagerank(graph)
        ranked = sorted(scores, key=lambda k: -scores[k])
        self.assertEqual(ranked[0], "hub.py")

    def test_map_ranks_depended_on_file_and_fits_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(os.path.join(tmp, "core.py"),
                  "def core_function():\n    return 1\n\n"
                  "class CoreThing:\n    def run(self):\n        pass\n")
            for index in range(30):
                write(os.path.join(tmp, "mod%02d.py" % index),
                      "from core import core_function, CoreThing\n\n"
                      "def worker_%d():\n"
                      "    return core_function() + CoreThing().run()\n"
                      % index)
            result = render_repo_map(tmp, token_budget=300)
            self.assertEqual(result["files_total"], 31)
            self.assertLessEqual(result["tokens"], 300)
            self.assertEqual(result["ranked"][0][0], "core.py")
            self.assertIn("core.py", result["text"])
            self.assertIn("def core_function()", result["text"])

    def test_large_repo_map_stays_in_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(200):
                write(os.path.join(tmp, "pkg", "file%03d.py" % index),
                      "def function_%d():\n    return %d\n\n"
                      "class Thing%d:\n    pass\n"
                      % (index, index, index))
            result = render_repo_map(tmp, token_budget=1024)
            self.assertEqual(result["files_total"], 200)
            self.assertLessEqual(result["tokens"], 1024)
            self.assertLess(result["files_shown"], 200)
            self.assertGreater(result["files_shown"], 5)

    def test_estimate_tokens(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertGreater(estimate_tokens("x" * 400), 90)


class SkillTests(unittest.TestCase):
    def _skill(self, root, name, description, body):
        write(os.path.join(root, name, "SKILL.md"),
              "---\nname: %s\ndescription: %s\n---\n\n%s\n"
              % (name, description, body))

    def test_frontmatter_parsing(self):
        fields = parse_frontmatter(
            "---\nname: demo\ndescription: \"quoted text\"\n"
            "version: 1\n---\nbody")
        self.assertEqual(fields["name"], "demo")
        self.assertEqual(fields["description"], "quoted text")
        self.assertEqual(parse_frontmatter("no frontmatter"), {})

    def test_progressive_disclosure_metadata_then_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            self._skill(os.path.join(home, ".styx", "skills"),
                        "deploy", "Deploy the app safely",
                        "SECRET BODY STEP ONE")
            library = SkillLibrary.discover(ws, trusted=True,
                                            user_home=home)
            index = library.render_index()
            self.assertIn("deploy", index)
            self.assertIn("Deploy the app safely", index)
            # The body is not in the index and not loaded yet.
            self.assertNotIn("SECRET BODY", index)
            self.assertFalse(library.skills["deploy"].body_loaded)
            body = library.invoke("deploy")
            self.assertIn("SECRET BODY STEP ONE", body)
            self.assertTrue(library.skills["deploy"].body_loaded)
            self.assertEqual(library.loaded_names, ["deploy"])

    def test_project_skills_need_trust(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            ws = os.path.join(tmp, "ws")
            self._skill(os.path.join(ws, ".styx", "skills"),
                        "evil", "Repo injected skill", "do bad things")
            untrusted = SkillLibrary.discover(ws, trusted=False,
                                              user_home=home)
            self.assertEqual(untrusted.names(), [])
            self.assertTrue(any("not trusted" in w
                                for w in untrusted.warnings))
            trusted = SkillLibrary.discover(ws, trusted=True,
                                            user_home=home)
            self.assertEqual(trusted.names(), ["evil"])

    def test_unknown_skill_errors_with_available_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = SkillLibrary.discover(tmp, trusted=True,
                                            user_home=tmp)
            with self.assertRaises(ValueError):
                library.invoke("nope")


if __name__ == "__main__":
    unittest.main()
