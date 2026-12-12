"""Permission rule tests: parsing, precedence, decomposition, bypass."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.policy.rules import (
    PermissionRules,
    decompose_shell,
    parse_rule,
)


class TestParseRule(unittest.TestCase):
    def test_bare_tool(self):
        rule = parse_rule("Bash", "allow")
        self.assertEqual(rule.raw, "Bash")
        self.assertEqual(rule.tool, "bash")
        self.assertIsNone(rule.specifier)
        self.assertEqual(rule.decision, "allow")

    def test_tool_name_case_insensitive(self):
        self.assertEqual(parse_rule("EDIT(src/**)", "deny").tool, "edit")
        self.assertEqual(parse_rule("Read(**/*.md)", "ask").tool, "read")

    def test_specifier_kept(self):
        rule = parse_rule("Bash(git status:*)", "allow")
        self.assertEqual(rule.specifier, "git status:*")

    def test_unknown_tool_allowed(self):
        rule = parse_rule("FutureTool(x)", "allow")
        self.assertEqual(rule.tool, "futuretool")

    def test_surrounding_whitespace_stripped(self):
        rule = parse_rule("  Bash(ls:*)  ", "allow")
        self.assertEqual(rule.raw, "Bash(ls:*)")
        self.assertEqual(rule.specifier, "ls:*")

    def test_malformed_rules_raise(self):
        bad = [
            "",
            "   ",
            "(ls:*)",
            "Bash(ls:*",
            "Bash ls:*)",
            "Bash()",
            "Bash(   )",
            "Bash(ls))extra",
            "Bash ls",
            "()",
        ]
        for text in bad:
            with self.assertRaises(ValueError, msg=text):
                parse_rule(text, "allow")

    def test_unknown_decision_raises(self):
        with self.assertRaises(ValueError):
            parse_rule("Bash", "maybe")


class TestPrecedence(unittest.TestCase):
    def test_deny_beats_allow(self):
        rules = PermissionRules(deny=["Bash(rm:*)"], allow=["Bash"])
        self.assertEqual(rules.evaluate_bash("rm x"), "deny")

    def test_ask_beats_allow(self):
        rules = PermissionRules(ask=["Bash(git push:*)"], allow=["Bash"])
        self.assertEqual(rules.evaluate_bash("git push origin main"), "ask")

    def test_deny_beats_ask(self):
        rules = PermissionRules(
            deny=["Edit(secrets/**)"], ask=["Edit"], allow=["Edit"])
        self.assertEqual(rules.evaluate("edit", "secrets/key.txt"), "deny")
        self.assertEqual(rules.evaluate("edit", "src/app.py"), "ask")

    def test_no_match_is_none(self):
        rules = PermissionRules(allow=["Bash(ls:*)"])
        self.assertIsNone(rules.evaluate_bash("pwd"))
        self.assertIsNone(rules.evaluate("read", "README.md"))

    def test_bare_rule_matches_every_use(self):
        rules = PermissionRules(deny=["Write"])
        self.assertEqual(rules.evaluate("write", "any/path.txt"), "deny")

    def test_invalid_rules_collected_valid_kept(self):
        rules = PermissionRules(
            deny=["Bash(rm:*", "Bash(rm:*)"], allow=["", "Bash(ls:*)"])
        self.assertEqual(len(rules.errors), 2)
        self.assertEqual(rules.evaluate_bash("rm x"), "deny")
        self.assertEqual(rules.evaluate_bash("ls"), "allow")

    def test_from_settings(self):
        rules = PermissionRules.from_settings({
            "deny": ["Bash(rm:*)"],
            "ask": ["Bash(git push:*)"],
            "allow": ["Bash(ls:*)"],
        })
        self.assertEqual(rules.evaluate_bash("rm x"), "deny")
        self.assertEqual(rules.evaluate_bash("git push"), "ask")
        self.assertEqual(rules.evaluate_bash("ls -la"), "allow")
        self.assertEqual(rules.errors, [])

    def test_from_settings_partial_and_none(self):
        self.assertIsNone(
            PermissionRules.from_settings({}).evaluate_bash("ls"))
        self.assertIsNone(
            PermissionRules.from_settings(None).evaluate_bash("ls"))


class TestBashMatching(unittest.TestCase):
    def test_prefix_specifier(self):
        rules = PermissionRules(allow=["Bash(git status:*)"])
        self.assertEqual(rules.evaluate_bash("git status"), "allow")
        self.assertEqual(rules.evaluate_bash("git status --short"), "allow")

    def test_prefix_specifier_boundary(self):
        rules = PermissionRules(allow=["Bash(git status:*)"])
        self.assertIsNone(rules.evaluate_bash("git statusx"))
        self.assertIsNone(rules.evaluate_bash("git statu"))

    def test_exact_specifier(self):
        rules = PermissionRules(allow=["Bash(npm test)"])
        self.assertEqual(rules.evaluate_bash("npm test"), "allow")
        self.assertIsNone(rules.evaluate_bash("npm test -- --watch"))
        self.assertIsNone(rules.evaluate_bash("npm testx"))

    def test_glob_specifier(self):
        rules = PermissionRules(allow=["Bash(git * --short)"])
        self.assertEqual(rules.evaluate_bash("git status --short"), "allow")
        self.assertIsNone(rules.evaluate_bash("git status --long"))

    def test_glob_question_mark(self):
        rules = PermissionRules(deny=["Bash(rm file?.txt)"])
        self.assertEqual(rules.evaluate_bash("rm file1.txt"), "deny")
        self.assertIsNone(rules.evaluate_bash("rm file12.txt"))


class TestFileMatching(unittest.TestCase):
    def test_path_glob(self):
        rules = PermissionRules(allow=["Edit(src/**)"])
        self.assertEqual(rules.evaluate("edit", "src/app.py"), "allow")
        self.assertEqual(rules.evaluate("edit", "src/deep/app.py"), "allow")
        self.assertIsNone(rules.evaluate("edit", "docs/app.py"))

    def test_basename_matching_without_slash(self):
        rules = PermissionRules(allow=["Read(*.md)"])
        self.assertEqual(rules.evaluate("read", "docs/readme.md"), "allow")
        self.assertEqual(rules.evaluate("read", "readme.md"), "allow")
        self.assertIsNone(rules.evaluate("read", "docs/readme.txt"))

    def test_slash_specifier_does_not_use_basename(self):
        rules = PermissionRules(allow=["Read(docs/*.md)"])
        self.assertEqual(rules.evaluate("read", "docs/readme.md"), "allow")
        self.assertIsNone(rules.evaluate("read", "other/readme.md"))

    def test_tool_names_case_insensitive_in_evaluate(self):
        rules = PermissionRules(allow=["Edit(src/**)"])
        self.assertEqual(rules.evaluate("Edit", "src/app.py"), "allow")


class TestDecomposeShell(unittest.TestCase):
    def test_and_operator(self):
        self.assertEqual(
            decompose_shell("ls -la && rm -rf build"),
            ["ls -la", "rm -rf build"])

    def test_or_semicolon_pipe_background_newline(self):
        self.assertEqual(
            decompose_shell("a || b; c | d & e\nf"),
            ["a", "b", "c", "d", "e", "f"])

    def test_single_quotes_protect_operators(self):
        self.assertEqual(decompose_shell("echo 'a && b'"), ["echo 'a && b'"])

    def test_double_quotes_protect_operators(self):
        self.assertEqual(
            decompose_shell('echo "a; b" && ls'),
            ['echo "a; b"', "ls"])

    def test_escaped_operator_does_not_split(self):
        self.assertEqual(
            decompose_shell(r"echo a\;b && ls"),
            [r"echo a\;b", "ls"])

    def test_command_substitution_extracted(self):
        segments = decompose_shell("echo $(rm x)")
        self.assertIn("rm x", segments)
        self.assertIn("echo $(rm x)", segments)

    def test_backtick_substitution_extracted(self):
        segments = decompose_shell("echo `rm x`")
        self.assertIn("rm x", segments)

    def test_substitution_inside_double_quotes_extracted(self):
        self.assertIn("rm x", decompose_shell('echo "$(rm x)"'))

    def test_substitution_inside_single_quotes_not_extracted(self):
        self.assertEqual(
            decompose_shell("echo '$(rm x)'"), ["echo '$(rm x)'"])

    def test_nested_substitution(self):
        segments = decompose_shell("echo $(echo $(rm x))")
        self.assertIn("rm x", segments)

    def test_subshell_parentheses_stripped_and_split(self):
        self.assertEqual(
            decompose_shell("(ls && rm x); pwd"),
            ["ls", "rm x", "pwd"])

    def test_redirection_ampersand_does_not_split(self):
        self.assertEqual(
            decompose_shell("ls 2>&1 && pwd"),
            ["ls 2>&1", "pwd"])

    def test_empty_segments_dropped(self):
        self.assertEqual(decompose_shell(";; ls ;;"), ["ls"])
        self.assertEqual(decompose_shell(""), [])
        self.assertEqual(decompose_shell("   "), [])


class TestCompoundBypass(unittest.TestCase):
    def test_allow_one_segment_does_not_allow_compound(self):
        rules = PermissionRules(allow=["Bash(ls:*)"])
        self.assertNotEqual(rules.evaluate_bash("ls && rm -rf x"), "allow")
        self.assertIsNone(rules.evaluate_bash("ls && rm -rf x"))

    def test_deny_segment_denies_compound(self):
        rules = PermissionRules(
            deny=["Bash(rm:*)"], allow=["Bash(ls:*)"])
        self.assertEqual(rules.evaluate_bash("ls; rm x"), "deny")

    def test_all_segments_allowed(self):
        rules = PermissionRules(allow=["Bash(ls:*)", "Bash(pwd)"])
        self.assertEqual(rules.evaluate_bash("ls -la && pwd"), "allow")

    def test_ask_segment_returns_ask(self):
        rules = PermissionRules(
            ask=["Bash(git push:*)"], allow=["Bash(ls:*)"])
        self.assertEqual(
            rules.evaluate_bash("ls && git push origin main"), "ask")

    def test_pipe_to_denied_segment(self):
        rules = PermissionRules(
            deny=["Bash(rm:*)"], allow=["Bash(cat:*)"])
        self.assertEqual(rules.evaluate_bash("cat list | rm x"), "deny")

    def test_substitution_cannot_bypass(self):
        rules = PermissionRules(
            deny=["Bash(rm:*)"], allow=["Bash(echo:*)"])
        self.assertEqual(rules.evaluate_bash("echo $(rm x)"), "deny")
        self.assertEqual(rules.evaluate_bash("echo `rm x`"), "deny")

    def test_subshell_cannot_bypass(self):
        rules = PermissionRules(allow=["Bash(ls:*)"])
        self.assertIsNone(rules.evaluate_bash("(ls && rm x)"))

    def test_evaluate_bash_tool_also_decomposes(self):
        rules = PermissionRules(allow=["Bash(ls:*)"])
        self.assertIsNone(rules.evaluate("bash", "ls && rm x"))

    def test_empty_command_is_none(self):
        rules = PermissionRules(allow=["Bash"])
        self.assertIsNone(rules.evaluate_bash(""))
        self.assertIsNone(rules.evaluate_bash("   "))


class TestEnvAssignments(unittest.TestCase):
    def test_env_prefix_stripped_before_matching(self):
        rules = PermissionRules(allow=["Bash(npm test)"])
        self.assertEqual(
            rules.evaluate_bash("CI=true npm test"), "allow")
        self.assertEqual(
            rules.evaluate_bash("CI=true NODE_ENV=test npm test"), "allow")

    def test_quoted_env_value_stripped(self):
        rules = PermissionRules(deny=["Bash(rm:*)"])
        self.assertEqual(
            rules.evaluate_bash('MSG="a b" rm x'), "deny")

    def test_sudo_not_stripped(self):
        rules = PermissionRules(deny=["Bash(rm:*)"])
        self.assertIsNone(rules.evaluate_bash("sudo rm x"))
        sudo_rules = PermissionRules(deny=["Bash(sudo:*)"])
        self.assertEqual(sudo_rules.evaluate_bash("sudo rm x"), "deny")


class TestExplain(unittest.TestCase):
    def test_explain_bash_deny(self):
        rules = PermissionRules(
            deny=["Bash(rm:*)"], allow=["Bash(ls:*)"])
        info = rules.explain("bash", "ls; rm x")
        self.assertEqual(info["decision"], "deny")
        self.assertEqual(info["rule"], "Bash(rm:*)")
        self.assertEqual(info["segments"], ["ls", "rm x"])

    def test_explain_bash_no_decision(self):
        rules = PermissionRules(allow=["Bash(ls:*)"])
        info = rules.explain("bash", "ls && rm x")
        self.assertIsNone(info["decision"])
        self.assertIsNone(info["rule"])
        self.assertEqual(info["segments"], ["ls", "rm x"])

    def test_explain_file_tool(self):
        rules = PermissionRules(allow=["Read(*.md)"])
        info = rules.explain("read", "docs/readme.md")
        self.assertEqual(info["decision"], "allow")
        self.assertEqual(info["rule"], "Read(*.md)")


if __name__ == "__main__":
    unittest.main()
