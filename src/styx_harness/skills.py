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

Revoked skills (Hermes revoked-skills list): a name on the
operator's revocation list at <styx home>/revoked-skills.json is
blocked at discovery from every source, so deleting the skill
directory is not the only remedy and a reinstall, a project copy,
or a curator restore cannot silently bring a revoked skill back.
Matching is case-insensitive so a rename cannot dodge the list.
The list is a deny list, so a corrupt or unreadable file fails
closed: every discovered skill is blocked with a loud warning and
the file is left in place for repair, never quarantined-and-emptied
the way a data store would be, because starting empty here would
un-revoke everything. Manage it with `styx skills revoke`,
`styx skills unrevoke`, and `styx skills revoked`.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

MAX_SKILL_BODY_CHARS = 30000
MAX_INDEX_DESCRIPTION_CHARS = 200
REVOKED_FILENAME = "revoked-skills.json"
MAX_REVOKE_REASON_CHARS = 300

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


def revoked_path(styx_home_dir_path: str) -> str:
    return os.path.join(styx_home_dir_path, REVOKED_FILENAME)


def _normalize_revoked(raw) -> dict | None:
    """Normalize hand-editable shapes to {lower-name: entry}.

    Accepted: {"revoked": [entry, ...]}, a bare list, entries as
    plain name strings or {"name", "reason", "revoked_at"} dicts.
    Anything else returns None (corrupt: caller fails closed).
    """
    if isinstance(raw, dict):
        raw = raw.get("revoked")
    if not isinstance(raw, list):
        return None
    entries: dict[str, dict] = {}
    for item in raw:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            return None
        if not isinstance(item.get("name"), str):
            return None
        name = item["name"].strip()
        if not name:
            return None
        for key in ("reason", "revoked_at"):
            if item.get(key) is not None and \
                    not isinstance(item.get(key), str):
                return None
        entries[name.casefold()] = {
            "name": name,
            "reason": str(item.get("reason") or "")[
                :MAX_REVOKE_REASON_CHARS],
            "revoked_at": str(item.get("revoked_at") or ""),
        }
    return entries


def load_revoked(styx_home_dir_path: str) -> tuple[dict, str]:
    """(entries by lower-cased name, error). Missing file is empty.

    A present but corrupt/unreadable file returns an error and no
    entries; discovery then blocks every skill (fail closed).
    """
    path = revoked_path(styx_home_dir_path)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as exc:
        return {}, "revoked-skills list %s is unreadable (%s)" % (
            path, exc)
    entries = _normalize_revoked(raw)
    if entries is None:
        return {}, ("revoked-skills list %s has an unexpected shape"
                    % path)
    return entries, ""


def _save_revoked(styx_home_dir_path: str, entries: dict) -> str:
    from styx_harness.jsonfile import atomic_write_json

    path = revoked_path(styx_home_dir_path)
    ordered = [entries[key] for key in sorted(entries)]
    atomic_write_json(path, {"revoked": ordered})
    return path


@contextlib.contextmanager
def _revoked_lock(styx_home_dir_path: str):
    """Sidecar lock so concurrent revoke/unrevoke cannot lose an
    entry to a load-modify-save race (atomic replace alone only
    prevents corruption). Stale locks are stolen by age."""
    os.makedirs(styx_home_dir_path, exist_ok=True)
    lock_path = revoked_path(styx_home_dir_path) + ".lock"
    deadline = time.monotonic() + 10.0
    fd = None
    while fd is None:
        try:
            fd = os.open(lock_path,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(lock_path)
            except OSError:
                age = 0.0
            if age > 30.0:
                with contextlib.suppress(OSError):
                    os.remove(lock_path)
                continue
            if time.monotonic() > deadline:
                raise ValueError(
                    "revoked-skills list is locked by another "
                    "process (%s); retry shortly" % lock_path)
            time.sleep(0.02)
    try:
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.remove(lock_path)


def _load_for_write(styx_home_dir_path: str) -> dict:
    entries, error = load_revoked(styx_home_dir_path)
    if error:
        raise ValueError(
            "%s; fix or remove that file first, refusing to "
            "overwrite it and lose the other revocations" % error)
    return entries


def revoke_skill(styx_home_dir_path: str, name: str,
                 reason: str = "") -> dict:
    """Add/refresh a revocation. Refuses to overwrite a corrupt
    list, since that would silently un-revoke its other entries.
    Re-revoking without a reason keeps the previous reason."""
    name = (name or "").strip()
    if not name:
        raise ValueError("revoke needs a skill name")
    with _revoked_lock(styx_home_dir_path):
        entries = _load_for_write(styx_home_dir_path)
        previous = entries.get(name.casefold()) or {}
        entry = {
            "name": name,
            "reason": ((reason or "").strip()
                       or previous.get("reason", ""))[
                           :MAX_REVOKE_REASON_CHARS],
            "revoked_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
        }
        entries[name.casefold()] = entry
        _save_revoked(styx_home_dir_path, entries)
        return entry


def unrevoke_skill(styx_home_dir_path: str, name: str) -> bool:
    """Remove a revocation; False when the name was not revoked."""
    name = (name or "").strip()
    if not name:
        raise ValueError("unrevoke needs a skill name")
    with _revoked_lock(styx_home_dir_path):
        entries = _load_for_write(styx_home_dir_path)
        if entries.pop(name.casefold(), None) is None:
            return False
        _save_revoked(styx_home_dir_path, entries)
        return True


def revoked_entry(styx_home_dir_path: str, name: str):
    """Live revocation entry for name, or None. Raises ValueError
    when the deny list is corrupt (callers must fail closed)."""
    entries, error = load_revoked(styx_home_dir_path)
    if error:
        raise ValueError(error)
    return entries.get((name or "").strip().casefold())


class SkillLibrary:
    def __init__(self, skills: dict, warnings: list,
                 revoked: dict | None = None,
                 revoked_error: str = "", home: str = ""):
        self.skills = skills
        self.warnings = warnings
        self.revoked = revoked or {}
        self.revoked_error = revoked_error
        self.home = home
        self.loaded_names: list[str] = []

    def revoked_names(self) -> list[str]:
        return sorted(entry["name"]
                      for entry in self.revoked.values())

    @classmethod
    def discover(cls, workspace, trusted: bool, user_home=None,
                 extra_paths=None, styx_home=None) -> "SkillLibrary":
        from styx_harness.settings import styx_home_dir

        workspace = os.path.abspath(os.path.expanduser(str(workspace)))
        skills: dict[str, Skill] = {}
        warnings: list[str] = []
        home = styx_home_dir(user_home, styx_home)
        _discover_in(os.path.join(home, "skills"), "user",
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
        revoked, revoked_error = load_revoked(home)
        if revoked_error:
            # Deny list unreadable: fail closed, block everything
            # rather than guess which names were revoked.
            if skills:
                warnings.append(
                    "Blocked all %d discovered skill(s): %s. Fix "
                    "or remove that file to re-enable skills."
                    % (len(skills), revoked_error))
            else:
                warnings.append(
                    "%s. Fix or remove that file to re-enable "
                    "skills." % revoked_error)
            skills = {}
        elif revoked:
            for name in sorted(skills):
                entry = revoked.get(name.casefold())
                if entry is None:
                    continue
                reason = (" (%s)" % entry["reason"]
                          if entry["reason"] else "")
                warnings.append(
                    "Blocked revoked skill %r from %s%s; unrevoke "
                    "with: styx skills unrevoke %s"
                    % (name, skills[name].source, reason, name))
                del skills[name]
        return cls(skills, warnings, revoked=revoked,
                   revoked_error=revoked_error, home=home)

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
        wanted = (name or "").strip()
        if self.home:
            # Re-read the deny list at load time: revoking a skill
            # in another terminal must stop a live session from
            # loading it, not only the next session.
            self.revoked, self.revoked_error = load_revoked(self.home)
        entry = self.revoked.get(wanted.casefold())
        if entry is not None:
            reason = (": %s" % entry["reason"]
                      if entry["reason"] else "")
            raise ValueError(
                "skill %r is revoked%s; unrevoke with: "
                "styx skills unrevoke %s"
                % (entry["name"], reason, entry["name"]))
        if self.revoked_error:
            raise ValueError(
                "skills are blocked: %s" % self.revoked_error)
        skill = self.skills.get(wanted)
        if skill is None:
            raise ValueError(
                "unknown skill %r; available: %s"
                % (name, ", ".join(self.names()) or "none"))
        body = skill.load_body()
        if skill.name not in self.loaded_names:
            self.loaded_names.append(skill.name)
        return "[Skill loaded: %s (%s)]\n%s" % (skill.name, skill.path, body)
