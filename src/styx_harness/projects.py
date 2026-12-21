"""Shared projects across isolated profiles (Stage 51).

Profiles isolate everything by default: settings, memory, skills,
sessions, cron, gateway state. A project is the deliberate
exception. It registers one existing directory under a name, owned
by one profile, and the owner may share it with named profiles or
with every profile. Sharing grants visibility of the registration
(name, path, description) so another profile can open that
directory as its workspace; it grants no authority by itself.
Workspace trust, permission rules, and exact approvals still apply
exactly as they do for any other folder a profile opens.

The registry lives beside the profiles, at <base>/projects.json
(base resolution mirrors ProfileStore: explicit argument, then
STYX_HOME, then ~/.styx), because it is the one piece of state
that spans profiles. Writes are atomic (tmp file plus os.replace)
with sorted keys. A corrupt or unreadable registry raises a clear
error naming the file; it is never silently wiped or reset,
because that would destroy every profile's sharing decisions.

Visibility is not leaked: asking for a project that does not exist
and asking for one that exists but is not shared with you produce
the same error. Only the owner may share, unshare, or remove a
project; a profile that can see a project but does not own it is
told so, and a profile that cannot see it learns nothing.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from styx_harness.profiles import PROFILE_NAME_RE, validate_profile_name

ALL_PROFILES = "*"
REGISTRY_FILENAME = "projects.json"
REGISTRY_VERSION = 1

_RECORD_FIELDS = ("name", "path", "description", "owner",
                  "shared_with", "created_at", "updated_at")


class ProjectRegistryError(ValueError):
    """The on-disk registry is corrupt or unreadable.

    A ValueError so CLI surfaces that already report ValueError
    with a clear message and a nonzero exit keep working.
    """


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_after(previous: str) -> str:
    """A timestamp strictly after `previous` (second precision).

    Share/unshare inside the same second as the last write still
    moves updated_at forward, so the field always shows that a
    sharing change happened after the previous state.
    """
    now = _now_iso()
    if now > previous:
        return now
    try:
        parsed = datetime.strptime(previous, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return now
    return (parsed + timedelta(seconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def validate_project_name(name: str) -> str:
    name = str(name or "").strip()
    if not PROFILE_NAME_RE.match(name):
        raise ValueError(
            "invalid project name %r: use lowercase letters, digits, "
            "dash, underscore, starting with a letter or digit, at "
            "most 64 chars" % name)
    return name


def _normalize_shared(shared_with, owner: str) -> list:
    """Validate and normalize a shared_with collection.

    ["*"] (all profiles) dominates any named entries. The owner
    is normalized out: sharing with yourself is a no-op. The
    result is sorted and deduplicated for a stable registry file.
    """
    names = []
    for entry in shared_with or ():
        entry = str(entry or "").strip()
        if not entry:
            continue
        if entry == ALL_PROFILES:
            return [ALL_PROFILES]
        names.append(validate_profile_name(entry))
    return sorted({name for name in names if name != owner})


class ProjectStore:
    """The shared-project registry under one base directory."""

    def __init__(self, base: str | None = None):
        if base:
            self.base = os.path.abspath(os.path.expanduser(str(base)))
        elif os.environ.get("STYX_HOME"):
            self.base = os.path.abspath(
                os.path.expanduser(os.environ["STYX_HOME"]))
        else:
            self.base = os.path.join(os.path.expanduser("~"), ".styx")
        self.registry_path = os.path.join(self.base,
                                          REGISTRY_FILENAME)

    # -- registry IO ----------------------------------------------------

    def _load(self) -> dict:
        """Return {name: record}. Missing file means no projects.

        Anything else unreadable or malformed raises
        ProjectRegistryError naming the file; the file is left
        exactly as found.
        """
        try:
            with open(self.registry_path, "r",
                      encoding="utf-8") as handle:
                raw = handle.read()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ProjectRegistryError(
                "project registry %s is unreadable (%s); fix or "
                "move it aside, it was not modified"
                % (self.registry_path, exc))
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ProjectRegistryError(
                "project registry %s is corrupt (%s); fix or move "
                "it aside, it was not modified"
                % (self.registry_path, exc))
        projects = data.get("projects") if isinstance(data, dict) \
            else None
        if not isinstance(projects, dict):
            raise ProjectRegistryError(
                "project registry %s is corrupt (expected an object "
                "with a \"projects\" object); fix or move it aside, "
                "it was not modified" % self.registry_path)
        for name, record in projects.items():
            if not isinstance(record, dict) or any(
                    field not in record for field in _RECORD_FIELDS) \
                    or not isinstance(record.get("shared_with"), list):
                raise ProjectRegistryError(
                    "project registry %s is corrupt (project %r is "
                    "malformed); fix or move it aside, it was not "
                    "modified" % (self.registry_path, name))
        return projects

    def _save(self, projects: dict) -> None:
        os.makedirs(self.base, exist_ok=True)
        payload = {"version": REGISTRY_VERSION, "projects": projects}
        tmp = self.registry_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.registry_path)

    # -- visibility -------------------------------------------------------

    @staticmethod
    def _access(record: dict, profile: str) -> str | None:
        if record["owner"] == profile:
            return "owner"
        shared = record.get("shared_with") or []
        if ALL_PROFILES in shared:
            return "all"
        if profile in shared:
            return "shared"
        return None

    def _annotate(self, record: dict, profile: str) -> dict:
        annotated = dict(record)
        annotated["shared_with"] = list(record.get("shared_with")
                                        or [])
        annotated["access"] = self._access(record, profile)
        annotated["path_exists"] = os.path.isdir(record["path"])
        return annotated

    def _visible_record(self, projects: dict, name: str,
                        profile: str) -> dict:
        record = projects.get(name)
        if record is None or self._access(record, profile) is None:
            # One error for missing and for not-visible: existence
            # of an unshared project is the owner's business.
            raise ValueError("project %r not found" % name)
        return record

    def _owned_record(self, projects: dict, name: str,
                      profile: str, verb: str) -> dict:
        record = self._visible_record(projects, name, profile)
        if record["owner"] != profile:
            raise ValueError(
                "only the owner (%s) can %s project %r; profile %s "
                "has %s access" % (record["owner"], verb, name,
                                   profile,
                                   self._access(record, profile)))
        return record

    # -- API ----------------------------------------------------------------

    def add(self, name: str, path: str, owner: str,
            description: str = "", shared_with=()) -> dict:
        name = validate_project_name(name)
        owner = validate_profile_name(owner)
        absolute = os.path.abspath(
            os.path.expanduser(str(path or "").strip()))
        if not str(path or "").strip() or not os.path.isdir(absolute):
            raise ValueError(
                "project path %r is not an existing directory" % path)
        projects = self._load()
        if name in projects:
            raise ValueError(
                "project %r already exists; remove it first or "
                "pick another name" % name)
        now = _now_iso()
        record = {
            "name": name,
            "path": absolute,
            "description": str(description or ""),
            "owner": owner,
            "shared_with": _normalize_shared(shared_with, owner),
            "created_at": now,
            "updated_at": now,
        }
        projects[name] = record
        self._save(projects)
        return self._annotate(record, owner)

    def list_for(self, profile: str) -> list:
        profile = validate_profile_name(profile)
        projects = self._load()
        visible = [self._annotate(projects[name], profile)
                   for name in sorted(projects)
                   if self._access(projects[name], profile)]
        return visible

    def get(self, name: str, profile: str) -> dict:
        profile = validate_profile_name(profile)
        name = str(name or "").strip()
        record = self._visible_record(self._load(), name, profile)
        return self._annotate(record, profile)

    def share(self, name: str, owner: str, profiles) -> dict:
        owner = validate_profile_name(owner)
        name = str(name or "").strip()
        projects = self._load()
        record = self._owned_record(projects, name, owner, "share")
        incoming = _normalize_shared(profiles, owner)
        current = list(record.get("shared_with") or [])
        if ALL_PROFILES in incoming or ALL_PROFILES in current:
            record["shared_with"] = [ALL_PROFILES]
        else:
            record["shared_with"] = sorted(set(current)
                                           | set(incoming))
        record["updated_at"] = _now_after(record["updated_at"])
        self._save(projects)
        return self._annotate(record, owner)

    def unshare(self, name: str, owner: str, profiles) -> dict:
        owner = validate_profile_name(owner)
        name = str(name or "").strip()
        projects = self._load()
        record = self._owned_record(projects, name, owner, "unshare")
        requested = [str(entry or "").strip()
                     for entry in (profiles or ())]
        requested = [entry for entry in requested if entry]
        current = list(record.get("shared_with") or [])
        if ALL_PROFILES in requested:
            record["shared_with"] = []
        else:
            names = {validate_profile_name(entry)
                     for entry in requested}
            if ALL_PROFILES in current:
                raise ValueError(
                    "project %r is shared with all profiles "
                    "(\"*\"); unsharing one profile cannot narrow "
                    "that. Unshare \"*\" first (styx project "
                    "unshare %s --all), then share with the "
                    "profiles that should keep access"
                    % (name, name))
            record["shared_with"] = sorted(
                entry for entry in current if entry not in names)
        record["updated_at"] = _now_after(record["updated_at"])
        self._save(projects)
        return self._annotate(record, owner)

    def remove(self, name: str, owner: str) -> dict:
        owner = validate_profile_name(owner)
        name = str(name or "").strip()
        projects = self._load()
        record = self._owned_record(projects, name, owner, "remove")
        annotated = self._annotate(record, owner)
        del projects[name]
        self._save(projects)
        return annotated
