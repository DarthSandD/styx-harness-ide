"""Skills with SKILL.md progressive disclosure.

A skill is a directory containing SKILL.md with YAML frontmatter
(name, description) and a Markdown body of instructions. Discovery
reads only the frontmatter: the session prompt carries a compact
index of name plus description, never bodies. The body loads only
when the model invokes the skill tool for that name, which is the
progressive disclosure pattern that keeps a large skill library
cheap in context.

Skill directories, lowest precedence first (later wins on a name
clash): ~/.styx/skills, extra paths from settings (the `skills`
key, already dropped for untrusted workspaces by settings loading),
and <workspace>/.styx/skills when the workspace is trusted. An
untrusted repository cannot inject skills.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

MAX_SKILL_BODY_CHARS = 30000
MAX_INDEX_DESCRIPTION_CHARS = 200

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


@dataclass
class Skill:
    name: str
    description: str
    path: str
    source: str  # user, settings, project
    # Tools declared in frontmatter. A declaration grants nothing:
    # the runtime caps the effective set by parent permissions.
    declared_tools: list = field(default_factory=list)
    _body: str | None = field(default=None, repr=False)

    @property
    def body_loaded(self) -> bool:
        return self._body is not None

    def load_body(self) -> str:
        if self._body is None:
            try:
                with open(self.path, "r", encoding="utf-8",
                          errors="replace") as handle:
                    raw = handle.read(MAX_SKILL_BODY_CHARS + 4096)
            except OSError as exc:
                raise ValueError("cannot read skill %s: %s" % (self.name, exc))
            body = _FRONTMATTER_RE.sub("", raw, count=1)
            if len(body) > MAX_SKILL_BODY_CHARS:
                body = body[:MAX_SKILL_BODY_CHARS] + \
                    "\n[skill body truncated at %d chars]" % MAX_SKILL_BODY_CHARS
            self._body = body.strip()
        return self._body


def parse_frontmatter(text: str) -> dict:
    """Parse the small YAML subset skill frontmatter uses.

    Flat `key: value` pairs, quoted or plain, plus folded values on
    following indented lines. Anything richer is ignored rather than
    guessed at; name and description are all discovery needs.
    """
    match = _FRONTMATTER_RE.match(text or "")
    if not match:
        return {}
    fields: dict[str, str] = {}
    current_key = None
    for line in match.group(1).splitlines():
        if line[:1] in (" ", "\t") and current_key:
            fields[current_key] = (fields[current_key] + " " + line.strip()).strip()
            continue
        pair = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not pair:
            current_key = None
            continue
        current_key = pair.group(1).lower()
        value = pair.group(2).strip().strip('"').strip("'")
        fields[current_key] = value
    return fields


def _discover_in(root: str, source: str, into: dict, warnings: list) -> None:
    if not root or not os.path.isdir(root):
        return
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return
    for entry in entries:
        skill_md = os.path.join(root, entry, "SKILL.md")
        if not os.path.isfile(skill_md):
            continue
        try:
            with open(skill_md, "r", encoding="utf-8",
                      errors="replace") as handle:
                head = handle.read(8192)
        except OSError:
            continue
        fields = parse_frontmatter(head)
        name = (fields.get("name") or entry).strip()
        description = (fields.get("description") or "").strip()
        if not name:
            warnings.append("Skipped skill at %s: no name" % skill_md)
            continue
        if name in into and into[name].source != source:
            warnings.append(
                "Skill %r from %s overrides the %s copy"
                % (name, source, into[name].source))
        raw_tools = fields.get("tools") or fields.get(
            "allowed-tools") or fields.get("allowed_tools") or ""
        declared = [item.strip().strip("[]\"'")
                    for item in raw_tools.split(",") if item.strip()]
        into[name] = Skill(name=name, description=description,
                           path=skill_md, source=source,
                           declared_tools=declared)


class SkillLibrary:
    def __init__(self, skills: dict, warnings: list):
        self.skills = skills
        self.warnings = warnings
        self.loaded_names: list[str] = []

    @classmethod
    def discover(cls, workspace, trusted: bool, user_home=None,
                 extra_paths=None) -> "SkillLibrary":
        home = os.path.abspath(os.path.expanduser(str(user_home))) \
            if user_home else os.path.expanduser("~")
        workspace = os.path.abspath(os.path.expanduser(str(workspace)))
        skills: dict[str, Skill] = {}
        warnings: list[str] = []
        _discover_in(os.path.join(home, ".styx", "skills"), "user",
                     skills, warnings)
        for extra in extra_paths or []:
            _discover_in(os.path.abspath(os.path.expanduser(str(extra))),
                         "settings", skills, warnings)
        project_dir = os.path.join(workspace, ".styx", "skills")
        if os.path.isdir(project_dir):
            if trusted:
                _discover_in(project_dir, "project", skills, warnings)
            else:
                warnings.append(
                    "Skipped project skills at %s: workspace is not "
                    "trusted." % project_dir)
        return cls(skills, warnings)

    def names(self) -> list[str]:
        return sorted(self.skills)

    def render_index(self) -> str:
        """Metadata only. Bodies are never in the session prompt."""
        if not self.skills:
            return ""
        lines = ["Available skills. Only names and descriptions are "
                 "loaded; invoke the skill tool with a name to load "
                 "its full instructions before following them."]
        for name in self.names():
            skill = self.skills[name]
            description = skill.description[:MAX_INDEX_DESCRIPTION_CHARS]
            lines.append("- %s: %s" % (name, description))
        return "\n".join(lines)

    def invoke(self, name: str) -> str:
        skill = self.skills.get((name or "").strip())
        if skill is None:
            raise ValueError(
                "unknown skill %r; available: %s"
                % (name, ", ".join(self.names()) or "none"))
        body = skill.load_body()
        if skill.name not in self.loaded_names:
            self.loaded_names.append(skill.name)
        return "[Skill loaded: %s (%s)]\n%s" % (skill.name, skill.path, body)
