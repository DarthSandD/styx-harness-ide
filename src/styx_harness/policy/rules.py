"""Permission rules with deny over ask over allow precedence.

A rule names a tool and optionally a specifier in parentheses:

    Bash                  every bash command
    Bash(git status:*)    bash commands starting with "git status"
    Bash(npm test)        exactly "npm test"
    Edit(src/**)          edits under src/
    Read(**/*.md)         reads of markdown files
    WebFetch(example.com) fetches from exactly that host
    WebFetch(*.example.com) fetches from subdomains of example.com
    WebFetch(https://example.com/docs/*) fetches matching URLs
    WebSearch(python *)   searches whose query matches the pattern
    mcp__github__create_pull_request(repo:acme*)
                          MCP calls whose "repo" argument matches
    mcp__github__create_pull_request
                          every call of that one MCP tool
    mcp__github           every tool on that MCP server

MCP parameter rules (the ``param:glob`` specifier) are deny and ask
only, matching Claude Code: an allow rule with a parameter
specifier is a parse error, so a parameter pattern can restrict a
call but never pre-authorize one. Server and tool names in an MCP
rule match exactly (case-sensitive, underscores kept, so distinct
servers never cross-match) and may contain ``*``/``?`` wildcards in
deny/ask rules; an allow rule must name one exact server (and tool,
if given), never a wildcard. The parameter value glob is lexical
and case-sensitive. The legacy ``mcp_call(tool_name)`` form still
matches by tool name alone, on any server, and merges with MCP
rules under the same precedence.

Tool names are canonicalized by lowercasing and dropping underscores
and hyphens, so WebFetch, web_fetch, and webfetch name the same
tool. The subject for web_fetch is the full URL; a bare specifier
matches the host, a specifier with a scheme or slash matches the
URL as a glob. The subject for web_search is the query text,
matched case-insensitively as a glob.

Rules are grouped by decision. When several rules match the same tool
use, deny wins over ask, and ask wins over allow. If no rule matches,
the result is None and the caller falls back to its default policy
(typically asking the user).

Compound shell commands are fail-closed. A bash command is decomposed
into its subcommands (split on &&, ||, ;, |, &, and newlines, with
command substitutions extracted as extra segments) and every segment
is evaluated on its own. The compound command is allowed only when
every segment is allowed, so an allow rule for one segment never
authorizes a compound command containing an unmatched or denied
segment. For example, allowing Bash(ls:*) does not allow
"ls && rm -rf x": the rm segment matches no allow rule, so the whole
command is not allowed, and a deny rule for rm makes it denied.
"""

import fnmatch
import json
import re
import urllib.parse
from dataclasses import dataclass
from typing import Optional

DECISIONS = ("deny", "ask", "allow")

_TOOL_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")
_ENV_NAME_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*=")
_GLOB_CHARS = "*?["
# Shell syntax words that prefix a command but are not commands
# themselves. Stripping them lets rules match the real command in
# constructs such as "if ls; then rm x; fi". Command wrappers such
# as sudo, exec, and command are deliberately not stripped: a rule
# about them must still see them, and "sudo rm x" must not silently
# become "rm x" for matching purposes.
_SHELL_KEYWORDS = frozenset(
    ["if", "then", "elif", "else", "fi", "while", "until", "do", "done",
     "for", "case", "esac", "select", "!"]
)


@dataclass
class Rule:
    """One parsed permission rule.

    ``mcp_server``/``mcp_tool`` are set only for ``mcp__server`` /
    ``mcp__server__tool`` rules; ``mcp_tool`` is None for a
    server-wide rule. They keep the original underscores that
    canonical tool names drop.
    """

    raw: str
    tool: str
    specifier: Optional[str]
    decision: str
    mcp_server: Optional[str] = None
    mcp_tool: Optional[str] = None


_MCP_NAME_RE = re.compile(r"^[A-Za-z0-9*?][A-Za-z0-9_.*?-]*$")
_MCP_PARAM_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


def parse_rule(text, decision):
    """Parse one rule string for the given decision.

    Tool names are case-insensitive and normalized to lowercase.
    Unknown tool names are accepted so rules can be written for
    future tools. Raises ValueError on malformed input: empty text,
    empty or invalid tool name, empty specifier, unbalanced
    parentheses, or an unknown decision.
    """
    if decision not in DECISIONS:
        raise ValueError("unknown decision: %r" % (decision,))
    if not isinstance(text, str):
        raise ValueError("rule must be a string: %r" % (text,))
    raw = text.strip()
    if not raw:
        raise ValueError("empty rule")
    if "\n" in raw or "\r" in raw:
        raise ValueError("rule must be a single line: %r" % (text,))

    if "(" in raw:
        open_idx = raw.index("(")
        tool = raw[:open_idx].strip()
        if not raw.endswith(")"):
            raise ValueError("unbalanced parentheses in rule: %r" % (text,))
        specifier = raw[open_idx + 1:-1].strip()
        if not specifier:
            raise ValueError("empty specifier in rule: %r" % (text,))
        depth = 0
        for ch in specifier:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    raise ValueError(
                        "unbalanced parentheses in rule: %r" % (text,))
        if depth != 0:
            raise ValueError("unbalanced parentheses in rule: %r" % (text,))
    elif ")" in raw:
        raise ValueError("unbalanced parentheses in rule: %r" % (text,))
    else:
        tool = raw
        specifier = None

    if not tool:
        raise ValueError("empty tool name in rule: %r" % (text,))
    if not _TOOL_RE.match(tool) and not (
            tool.lower().startswith("mcp__")
            and _TOOL_RE.match(tool.replace("*", "x").replace("?", "x"))):
        raise ValueError("invalid tool name in rule: %r" % (text,))
    mcp_server = None
    mcp_tool = None
    if tool.lower().startswith("mcp__"):
        parts = tool.split("__")
        # parts[0] is "mcp"; the tool name may itself contain "__".
        mcp_server = parts[1] if len(parts) > 1 else ""
        mcp_tool = "__".join(parts[2:]) if len(parts) > 2 else None
        if not _MCP_NAME_RE.match(mcp_server):
            raise ValueError(
                "invalid MCP server name in rule: %r" % (text,))
        if mcp_tool is not None and not _MCP_NAME_RE.match(mcp_tool):
            raise ValueError(
                "invalid MCP tool name in rule: %r" % (text,))
        if specifier is not None:
            param, sep, pattern = specifier.partition(":")
            if not sep or not _MCP_PARAM_RE.match(param.strip()) \
                    or not pattern.strip():
                raise ValueError(
                    "MCP rule specifier must be param:glob, "
                    "e.g. mcp__github__create_pull_request(repo:acme*): "
                    "%r" % (text,))
            if decision == "allow":
                raise ValueError(
                    "MCP parameter rules are deny/ask only; an allow "
                    "rule cannot pre-authorize by parameter: %r"
                    % (text,))
            if len(pattern.strip()) > 512:
                raise ValueError(
                    "MCP parameter pattern too long in rule: %r"
                    % (text,))
        if decision == "allow" and (
                any(ch in mcp_server for ch in "*?")
                or (mcp_tool is not None
                    and any(ch in mcp_tool for ch in "*?"))):
            raise ValueError(
                "an MCP allow rule must name one exact server/tool, "
                "not a wildcard: %r" % (text,))
    elif canonical_tool_name(tool) == "mcpcall" \
            and specifier is not None and ":" in specifier:
        # mcp_call(repo:acme*) would silently never match a tool
        # name; point at the grammar that does what was meant.
        raise ValueError(
            "parameter rules use the mcp__server__tool(param:glob) "
            "form, not mcp_call(param:glob): %r" % (text,))
    return Rule(raw=raw, tool=canonical_tool_name(tool),
                specifier=specifier, decision=decision,
                mcp_server=mcp_server, mcp_tool=mcp_tool)


def canonical_tool_name(name):
    """Lowercase, underscores and hyphens dropped: web_fetch == WebFetch."""
    return (name or "").strip().lower().replace("_", "").replace("-", "")


def _find_closing_paren(text, open_idx):
    """Index of the paren matching text[open_idx], or None.

    Respects single and double quotes, backslash escapes, and
    backtick substitutions (parentheses inside backticks do not
    count toward nesting).
    """
    depth = 0
    in_single = False
    in_double = False
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if in_double:
            if ch == '"':
                in_double = False
            elif ch == "`":
                end = _find_closing_backtick(text, i)
                i = n if end is None else end + 1
                continue
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            end = _find_closing_backtick(text, i)
            i = n if end is None else end + 1
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _find_closing_backtick(text, open_idx):
    """Index of the backtick closing the one at open_idx, or None."""
    i = open_idx + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            return i
        i += 1
    return None


def _split_top_level(command):
    """Split on top-level operators.

    Returns a list of (segment_text, inner_commands) pairs, where
    inner_commands are the command substitutions found inside that
    segment. Operators inside quotes or parentheses do not split.
    """
    parts = []
    buf = []
    inners = []
    in_single = False
    in_double = False
    paren_depth = 0
    i = 0
    n = len(command)

    def flush():
        parts.append(("".join(buf), list(inners)))
        del buf[:]
        del inners[:]

    while i < n:
        ch = command[i]
        nxt = command[i + 1] if i + 1 < n else ""

        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue

        if ch == "\\":
            buf.append(ch)
            if nxt:
                buf.append(nxt)
                i += 2
            else:
                i += 1
            continue

        # Command substitution runs inside double quotes too, but
        # never inside single quotes (handled above).
        if ch == "$" and nxt == "(":
            if command.startswith("$((", i):
                # Arithmetic expansion, not a command. Copy verbatim.
                close = _find_closing_paren(command, i + 1)
                end = n if close is None else close + 1
                buf.append(command[i:end])
                i = end
                continue
            close = _find_closing_paren(command, i + 1)
            if close is None:
                inners.append(command[i + 2:])
                buf.append(command[i:])
                i = n
            else:
                inners.append(command[i + 2:close])
                buf.append(command[i:close + 1])
                i = close + 1
            continue
        if ch == "`":
            close = _find_closing_backtick(command, i)
            if close is None:
                inners.append(command[i + 1:])
                buf.append(command[i:])
                i = n
            else:
                inners.append(command[i + 1:close])
                buf.append(command[i:close + 1])
                i = close + 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue

        # Process substitution <(cmd) and >(cmd) also runs a command.
        if ch in "<>" and nxt == "(":
            close = _find_closing_paren(command, i + 1)
            if close is None:
                inners.append(command[i + 2:])
                buf.append(command[i:])
                i = n
            else:
                inners.append(command[i + 2:close])
                buf.append(command[i:close + 1])
                i = close + 1
            continue

        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
            buf.append(ch)
            i += 1
            continue

        if paren_depth == 0:
            # A # at the start of a word begins a comment that runs
            # to the end of the line. The newline itself is still a
            # separator and is processed on the next iteration.
            if ch == "#" and (not buf or buf[-1] in " \t"):
                while i < n and command[i] != "\n":
                    i += 1
                continue
            if ch in ";\n":
                flush()
                i += 1
                continue
            if ch == "&" and nxt == "&":
                flush()
                i += 2
                continue
            if ch == "|" and nxt == "|":
                flush()
                i += 2
                continue
            if ch == "|":
                flush()
                i += 2 if nxt == "&" else 1
                continue
            if ch == "&":
                # Not an operator when part of a redirection:
                # 2>&1, <&0, &>file, >&2.
                prev = buf[-1] if buf else ""
                if prev in "<>" or nxt == ">":
                    buf.append(ch)
                    i += 1
                    continue
                flush()
                i += 1
                continue

        buf.append(ch)
        i += 1

    flush()
    return parts


def _strip_shell_keywords(segment):
    """Drop leading shell syntax words and brace-group markers."""
    s = segment.strip()
    while s:
        if s == "{" or s == "}":
            return ""
        if s.startswith("{ ") or s.startswith("{\t"):
            s = s[2:].strip()
            continue
        if s.endswith(" }"):
            s = s[:-2].strip()
            continue
        word, sep, rest = s.partition(" ")
        if not sep:
            word, sep, rest = s.partition("\t")
        if word in _SHELL_KEYWORDS:
            s = rest.strip()
            continue
        break
    return s


def _emit_segment(segment, inners, out):
    """Clean one raw segment and append it plus its inner commands."""
    s = _strip_shell_keywords(segment)
    if s:
        # A segment fully wrapped in parentheses is a subshell:
        # decompose its contents so operators inside still split.
        if s.startswith("(") and s.endswith(")"):
            close = _find_closing_paren(s, 0)
            if close == len(s) - 1:
                out.extend(decompose_shell(s[1:-1]))
                return
        # Unbalanced parentheses left over from a subshell fragment
        # such as "(ls && rm x": strip them and decompose the rest
        # so the inner operators still split (fail-closed).
        if s.startswith("(") and s.count("(") > s.count(")"):
            out.extend(decompose_shell(s.lstrip("(").strip()))
            return
        while s.endswith(")") and s.count(")") > s.count("("):
            s = s[:-1].strip()
        s = _strip_shell_keywords(s)
    if s:
        out.append(s)
    for inner in inners:
        out.extend(decompose_shell(inner))


def decompose_shell(command):
    """Split a shell command into its subcommands.

    Splits at top-level &&, ||, ;, |, &, and newlines, respecting
    single quotes, double quotes, and backslash escapes. Inner
    commands from $(...) and backtick substitutions (and process
    substitutions) are included as additional segments after the
    segment that contains them. Surrounding parentheses are stripped
    from segments and empty segments are dropped.

    Examples:
        "ls -la && rm -rf build" -> ["ls -la", "rm -rf build"]
        "echo 'a && b'"          -> ["echo 'a && b'"]
        "echo $(rm x)"           -> ["echo $(rm x)", "rm x"]
    """
    if not isinstance(command, str) or not command.strip():
        return []
    segments = []
    for segment, inners in _split_top_level(command):
        _emit_segment(segment, inners, segments)
    return segments


def _strip_env_assignments(segment):
    """Remove leading VAR=value assignments from a segment.

    Values may be quoted or contain command substitutions with
    spaces. Returns "" when the segment is only assignments.
    A leading sudo or other wrapper is not removed.
    """
    s = segment.strip()
    while True:
        match = _ENV_NAME_RE.match(s)
        if not match:
            return s
        i = match.end()
        n = len(s)
        in_single = False
        in_double = False
        paren_depth = 0
        while i < n:
            ch = s[i]
            if in_single:
                if ch == "'":
                    in_single = False
                i += 1
                continue
            if ch == "\\":
                i += 2
                continue
            if in_double:
                if ch == '"':
                    in_double = False
                i += 1
                continue
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "`":
                close = _find_closing_backtick(s, i)
                i = n if close is None else close + 1
                continue
            elif ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth > 0:
                    paren_depth -= 1
            elif ch in " \t" and paren_depth == 0:
                break
            i += 1
        rest = s[i:].strip()
        if not rest:
            return ""
        s = rest


def _normalize_command(text):
    """Collapse whitespace runs for stable command comparison."""
    return " ".join((text or "").split())


def _bash_specifier_matches(specifier, segment):
    command = _normalize_command(segment)
    spec = _normalize_command(specifier)
    if spec.endswith(":*"):
        prefix = spec[:-2].strip()
        if not prefix:
            return True
        return command == prefix or command.startswith(prefix + " ")
    if any(ch in spec for ch in _GLOB_CHARS):
        return fnmatch.fnmatchcase(command, spec)
    return command == spec


def _normalize_path(path):
    p = (path or "").replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def _file_specifier_matches(specifier, path):
    spec = _normalize_path(specifier)
    target = _normalize_path(path)
    # Note: fnmatch * also matches "/", so src/** and src/* both
    # match nested paths such as src/deep/app.py. That is accepted
    # here; specifiers are prefixes in practice, not strict globs.
    if fnmatch.fnmatchcase(target, spec):
        return True
    if "/" not in spec:
        basename = target.rsplit("/", 1)[-1]
        return fnmatch.fnmatchcase(basename, spec)
    return False


def _web_fetch_specifier_matches(specifier, url):
    spec = specifier.strip()
    if spec.lower().startswith("domain:"):
        spec = spec[len("domain:"):].strip()
    if "://" in spec or "/" in spec:
        return fnmatch.fnmatchcase(url or "", spec)
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    if not host:
        # Subject was already a bare host.
        host = (url or "").strip().lower()
    return fnmatch.fnmatchcase(host, spec.lower())


def _web_search_specifier_matches(specifier, query):
    return fnmatch.fnmatchcase((query or "").lower(),
                               specifier.strip().lower())


def _rule_matches(rule, tool_name, subject):
    if rule.mcp_server is not None:
        # MCP rules only match through evaluate_mcp; never let a
        # parameter specifier fall through to file-glob matching.
        return False
    if rule.tool != canonical_tool_name(tool_name):
        return False
    if rule.specifier is None:
        return True
    if rule.tool == "bash":
        return _bash_specifier_matches(rule.specifier, subject or "")
    if rule.tool == "webfetch":
        return _web_fetch_specifier_matches(rule.specifier, subject or "")
    if rule.tool == "websearch":
        return _web_search_specifier_matches(rule.specifier, subject or "")
    return _file_specifier_matches(rule.specifier, subject or "")


def _param_value_matches(pattern, value, _depth=0):
    """Glob one MCP argument value against a param pattern.

    Strings match as-is (case-sensitive); booleans and null use
    their JSON spellings; numbers their JSON form. A list matches
    when any element does, and an object matches on its canonical
    JSON or any nested value, so a deny rule cannot be dodged by
    wrapping the value in a container. Parameter rules are deny/ask
    only, so past the depth cap this returns True: an argument too
    nested to inspect restricts the call instead of slipping past.
    """
    if _depth > 8:
        return True
    if isinstance(value, str):
        return fnmatch.fnmatchcase(value, pattern)
    if isinstance(value, bool):
        return fnmatch.fnmatchcase("true" if value else "false", pattern)
    if value is None:
        return fnmatch.fnmatchcase("null", pattern)
    if isinstance(value, (int, float)):
        return fnmatch.fnmatchcase(json.dumps(value), pattern)
    if isinstance(value, (list, tuple)):
        return any(_param_value_matches(pattern, item, _depth + 1)
                   for item in value)
    if isinstance(value, dict):
        try:
            canonical = json.dumps(value, sort_keys=True,
                                   separators=(",", ":"))
        except Exception:
            canonical = ""
        if canonical and fnmatch.fnmatchcase(canonical, pattern):
            return True
        return any(_param_value_matches(pattern, item, _depth + 1)
                   for item in value.values())
    return fnmatch.fnmatchcase(str(value), pattern)


def _mcp_rule_matches(rule, server, tool, arguments):
    if rule.mcp_server is None:
        return False
    if not fnmatch.fnmatchcase(server or "", rule.mcp_server):
        return False
    if rule.mcp_tool is not None and not fnmatch.fnmatchcase(
            tool or "", rule.mcp_tool):
        return False
    if rule.specifier is None:
        return True
    param, _sep, pattern = rule.specifier.partition(":")
    param = param.strip()
    pattern = pattern.strip()
    if not isinstance(arguments, dict) or param not in arguments:
        return False
    return _param_value_matches(pattern, arguments[param])


class PermissionRules:
    """Deny, ask, and allow rule lists with fixed precedence."""

    def __init__(self, deny=None, ask=None, allow=None):
        self.errors = []
        self.deny = self._parse_list(deny, "deny")
        self.ask = self._parse_list(ask, "ask")
        self.allow = self._parse_list(allow, "allow")

    def _parse_list(self, items, decision):
        if items is None:
            return []
        if isinstance(items, str):
            items = [items]
        rules = []
        for item in items:
            try:
                rules.append(parse_rule(item, decision))
            except ValueError as exc:
                self.errors.append(
                    "invalid %s rule %r: %s" % (decision, item, exc))
        return rules

    @classmethod
    def from_settings(cls, permissions_dict):
        """Build from a settings dict with deny/ask/allow lists."""
        if permissions_dict is None:
            return cls()
        if not isinstance(permissions_dict, dict):
            raise ValueError(
                "permissions settings must be a dict: %r"
                % (permissions_dict,))
        return cls(
            deny=permissions_dict.get("deny"),
            ask=permissions_dict.get("ask"),
            allow=permissions_dict.get("allow"),
        )

    def _match(self, tool_name, subject):
        """First matching rule under deny, then ask, then allow."""
        tool = canonical_tool_name(tool_name)
        for rules in (self.deny, self.ask, self.allow):
            for rule in rules:
                if _rule_matches(rule, tool, subject):
                    return rule.decision, rule
        return None, None

    def evaluate(self, tool_name, subject):
        """Decision for one tool use, or None when no rule matches.

        Subject is the command for bash and the path for file tools.
        Bash commands go through decompose-and-check-every-segment,
        so this entry point is just as fail-closed as evaluate_bash.
        """
        if canonical_tool_name(tool_name) == "bash":
            return self.evaluate_bash(subject or "")
        decision, _rule = self._match(tool_name, subject)
        return decision

    def _evaluate_bash_detail(self, command):
        segments = decompose_shell(command or "")
        if not segments:
            return None, None, []
        results = []
        for segment in segments:
            stripped = _strip_env_assignments(segment)
            if not stripped:
                # Pure assignment segment: runs no command itself.
                # Any substitution inside it was already extracted
                # as its own segment by decompose_shell.
                continue
            results.append(self._match("bash", stripped))
        if not results:
            return None, None, segments
        for decision, rule in results:
            if decision == "deny":
                return "deny", rule, segments
        if all(decision == "allow" for decision, _rule in results):
            return "allow", results[0][1], segments
        for decision, rule in results:
            if decision == "ask":
                return "ask", rule, segments
        return None, None, segments

    def evaluate_bash(self, command):
        """Decision for a possibly compound bash command, or None.

        The command is decomposed first. Any denied segment denies
        the whole command. The command is allowed only when every
        segment is allowed. Otherwise any ask segment yields ask,
        and anything else yields None. Leading VAR=value environment
        assignments are stripped from each segment before matching;
        sudo is not stripped. An empty command yields None.
        """
        decision, _rule, _segments = self._evaluate_bash_detail(command)
        return decision

    def explain(self, tool_name, subject):
        """Decision plus the raw rule that produced it.

        Returns {"decision": ..., "rule": raw or None,
        "segments": [...]}. Segments are the decomposed subcommands
        for bash and an empty list for other tools. When the overall
        decision is None the rule is None, even if some segment of a
        compound command matched an allow rule on its own.
        """
        if canonical_tool_name(tool_name) == "bash":
            decision, rule, segments = self._evaluate_bash_detail(
                subject or "")
            return {
                "decision": decision,
                "rule": rule.raw if rule is not None else None,
                "segments": segments,
            }
        decision, rule = self._match(tool_name, subject)
        return {
            "decision": decision,
            "rule": rule.raw if rule is not None else None,
            "segments": [],
        }

    def _match_mcp(self, server, tool, arguments):
        """First matching rule under deny, then ask, then allow.

        Both grammars compete in one precedence order: legacy
        ``mcp_call(tool_name)`` rules and ``mcp__server__tool``
        rules (whole-tool, server-wide, and parameter rules), so a
        parameter ask beats a legacy allow and a parameter deny
        beats everything.
        """
        for rules in (self.deny, self.ask, self.allow):
            for rule in rules:
                if _mcp_rule_matches(rule, server, tool, arguments):
                    return rule.decision, rule
                if rule.mcp_server is None and _rule_matches(
                        rule, "mcp_call", tool or ""):
                    return rule.decision, rule
        return None, None

    def evaluate_mcp(self, server, tool, arguments):
        """Decision for one MCP call, or None when no rule matches."""
        decision, _rule = self._match_mcp(server, tool, arguments)
        return decision

    def explain_mcp(self, server, tool, arguments):
        """Decision plus the raw rule that produced it, for MCP."""
        decision, rule = self._match_mcp(server, tool, arguments)
        return {
            "decision": decision,
            "rule": rule.raw if rule is not None else None,
            "segments": [],
        }
