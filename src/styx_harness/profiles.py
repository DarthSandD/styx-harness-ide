"""Isolated profiles (Stage 5).

A profile is an isolated home: its own settings, instruction file,
bounded memory, skills, agent definitions, recipes, plugins, cron
jobs, gateway state, and data directory (sessions, event store,
learning inbox, curator ledger). Nothing in one named profile is
visible to another.

Path mapping (no breaking migration):

  default profile
    home     ~/.styx            (settings.json, skills/, agents/,
                                 memory/, STYX.md, trusted.json,
                                 exactly where Stages 0-4 put them)
    data_dir ./data             (the existing default, or whatever
                                 --data-dir / STYX_DATA_DIR says)
    cron     ~/.styx/cron       (new in Stage 5)
    gateway  ~/.styx/gateway    (new in Stage 5)

  named profile <name>
    home     ~/.styx/profiles/<name>
    data_dir ~/.styx/profiles/<name>/data
    cron     ~/.styx/profiles/<name>/cron
    gateway  ~/.styx/profiles/<name>/gateway

STYX_HOME overrides the ~/.styx base (used by tests and by anyone
who wants the whole tree elsewhere). Selection order: --profile
flag, then STYX_PROFILE, then the pointer written by
`styx profile use` (~/.styx/current-profile), then default.

An explicit --data-dir or STYX_DATA_DIR still wins over a named
profile's data directory, because that is the operator speaking
directly. Project settings cannot move a named profile's data
directory; isolation would be meaningless if a repository could.

Clone copies identity, skills, memory, agents, recipes, and a
sanitized settings.json. It never copies sessions, the event
store, cron jobs, gateway allowlists, workspace trust, or any
credential: environment keys are never cloned, secret-looking
settings keys are stripped and listed, and token or credential
files are excluded and listed. Trust and allowlists are authority,
and authority does not clone.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone

PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
DEFAULT_PROFILE = "default"

# Subdirectories every profile home gets on create.
PROFILE_SUBDIRS = ("skills", "agents", "memory", "recipes", "plugins",
                   "cron", "gateway", "data")

# Files and directories a clone may copy, relative to the profile
# home. Everything else stays behind.
CLONE_DIRS = ("skills", "agents", "memory", "recipes")
CLONE_FILES = ("STYX.md",)

_SECRET_KEY_RE = re.compile(
    r"(?i)(token|secret|password|passwd|api[_-]?key|credential|"
    r"private[_-]?key|auth)")
_SECRET_FILE_RE = re.compile(
    r"(?i)(^\.env|token|secret|credential|\.pem$|\.key$|id_rsa)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_profile_name(name: str) -> str:
    name = str(name or "").strip()
    if name == DEFAULT_PROFILE:
        return name
    if not PROFILE_NAME_RE.match(name):
        raise ValueError(
            "invalid profile name %r: use lowercase letters, digits, "
            "dash, underscore, starting with a letter or digit, at "
            "most 64 chars" % name)
    return name


def strip_secrets(value, path: str = ""):
    """Return (clean copy, [excluded key paths]) for a settings tree.

    Any mapping key that looks like it holds a credential is
    dropped whole, at any depth, and reported by path. Values are
    never returned or logged.
    """
    excluded: list[str] = []
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            key_path = "%s.%s" % (path, key) if path else str(key)
            if _SECRET_KEY_RE.search(str(key)):
                excluded.append(key_path)
                continue
            clean_item, sub = strip_secrets(item, key_path)
            excluded.extend(sub)
            clean[key] = clean_item
        return clean, excluded
    if isinstance(value, list):
        clean_list = []
        for index, item in enumerate(value):
            clean_item, sub = strip_secrets(
                item, "%s[%d]" % (path, index))
            excluded.extend(sub)
            clean_list.append(clean_item)
        return clean_list, excluded
    return value, excluded


@dataclass
class Profile:
    name: str
    home: str
    data_dir: str
    base: str
    is_default: bool = False
    exists: bool = False
    identity: dict = field(default_factory=dict)

    @property
    def cron_dir(self) -> str:
        return os.path.join(self.home, "cron")

    @property
    def gateway_dir(self) -> str:
        return os.path.join(self.home, "gateway")

    @property
    def recipes_dir(self) -> str:
        return os.path.join(self.home, "recipes")

    @property
    def plugins_dir(self) -> str:
        return os.path.join(self.home, "plugins")

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "home": self.home,
            "data_dir": self.data_dir,
            "cron_dir": self.cron_dir,
            "gateway_dir": self.gateway_dir,
            "recipes_dir": self.recipes_dir,
            "plugins_dir": self.plugins_dir,
            "is_default": self.is_default,
            "exists": self.exists,
            "identity": dict(self.identity),
        }


class ProfileStore:
    """All profiles under one base directory (~/.styx by default)."""

    def __init__(self, base: str | None = None):
        if base:
            self.base = os.path.abspath(os.path.expanduser(str(base)))
        elif os.environ.get("STYX_HOME"):
            self.base = os.path.abspath(
                os.path.expanduser(os.environ["STYX_HOME"]))
        else:
            self.base = os.path.join(os.path.expanduser("~"), ".styx")

    # -- resolution ---------------------------------------------------

    def _pointer_path(self) -> str:
        return os.path.join(self.base, "current-profile")

    def current_name(self) -> str:
        try:
            with open(self._pointer_path(), "r",
                      encoding="utf-8") as handle:
                name = handle.read().strip()
        except OSError:
            return DEFAULT_PROFILE
        try:
            return validate_profile_name(name)
        except ValueError:
            return DEFAULT_PROFILE

    def selected_name(self, explicit: str = "") -> str:
        if explicit:
            return validate_profile_name(explicit)
        env_name = os.environ.get("STYX_PROFILE", "").strip()
        if env_name:
            return validate_profile_name(env_name)
        return self.current_name()

    def resolve(self, name: str = "") -> Profile:
        """Resolve a profile name (or the selected one) to paths.

        Resolving never creates anything. `exists` says whether the
        profile home is on disk; the default profile always counts
        as existing because its paths are the legacy ones.
        """
        resolved = self.selected_name(name)
        if resolved == DEFAULT_PROFILE:
            home = self.base
            # The default data dir stays ./data for compatibility;
            # callers apply explicit overrides on top of this.
            data_dir = os.path.join(".", "data")
            exists = True
        else:
            home = os.path.join(self.base, "profiles", resolved)
            data_dir = os.path.join(home, "data")
            exists = os.path.isdir(home)
        identity = {}
        identity_path = os.path.join(home, "profile.json")
        try:
            with open(identity_path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                identity = loaded
        except (OSError, ValueError):
            identity = {}
        return Profile(name=resolved, home=home, data_dir=data_dir,
                       base=self.base,
                       is_default=(resolved == DEFAULT_PROFILE),
                       exists=exists, identity=identity)

    def list_profiles(self) -> list[Profile]:
        profiles = [self.resolve(DEFAULT_PROFILE)]
        root = os.path.join(self.base, "profiles")
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            entries = []
        for entry in entries:
            if not PROFILE_NAME_RE.match(entry):
                continue
            if os.path.isdir(os.path.join(root, entry)):
                profiles.append(self.resolve(entry))
        return profiles

    # -- mutation -------------------------------------------------------

    def create(self, name: str, description: str = "") -> Profile:
        name = validate_profile_name(name)
        if name == DEFAULT_PROFILE:
            raise ValueError(
                "the default profile already exists at %s; it needs "
                "no creation" % self.base)
        profile = self.resolve(name)
        if profile.exists:
            raise ValueError("profile %r already exists at %s"
                             % (name, profile.home))
        for sub in PROFILE_SUBDIRS:
            os.makedirs(os.path.join(profile.home, sub), exist_ok=True)
        identity = {
            "name": name,
            "description": description or "",
            "created_at": _now_iso(),
            "version": 1,
        }
        self._write_json(os.path.join(profile.home, "profile.json"),
                         identity)
        settings_path = os.path.join(profile.home, "settings.json")
        if not os.path.exists(settings_path):
            self._write_json(settings_path, {})
        instructions_path = os.path.join(profile.home, "STYX.md")
        if not os.path.exists(instructions_path):
            with open(instructions_path, "w",
                      encoding="utf-8") as handle:
                handle.write(
                    "# Styx profile: %s\n\n"
                    "Instructions for this profile only. Other "
                    "profiles never see this file.\n" % name)
        return self.resolve(name)

    def use(self, name: str) -> Profile:
        profile = self.resolve(name)
        if not profile.is_default and not profile.exists:
            raise ValueError(
                "profile %r does not exist; create it with: "
                "styx profile create %s" % (profile.name, profile.name))
        os.makedirs(self.base, exist_ok=True)
        with open(self._pointer_path(), "w", encoding="utf-8") as handle:
            handle.write(profile.name + "\n")
        return profile

    def clone(self, source_name: str, dest_name: str) -> dict:
        source = self.resolve(source_name)
        if not source.is_default and not source.exists:
            raise ValueError("source profile %r does not exist"
                             % source.name)
        dest_name = validate_profile_name(dest_name)
        if dest_name == DEFAULT_PROFILE:
            raise ValueError("cannot clone over the default profile")
        dest = self.resolve(dest_name)
        if dest.exists:
            raise ValueError("profile %r already exists at %s"
                             % (dest_name, dest.home))
        copied: list[str] = []
        excluded: list[str] = []
        for sub in PROFILE_SUBDIRS:
            os.makedirs(os.path.join(dest.home, sub), exist_ok=True)

        def copy_tree(rel: str) -> None:
            src = os.path.join(source.home, rel)
            if not os.path.isdir(src):
                return
            for root, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs
                           if not _SECRET_FILE_RE.search(d)]
                for filename in files:
                    rel_file = os.path.relpath(
                        os.path.join(root, filename), source.home)
                    if _SECRET_FILE_RE.search(filename):
                        excluded.append(rel_file)
                        continue
                    target = os.path.join(dest.home, rel_file)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    shutil.copyfile(os.path.join(root, filename), target)
                    copied.append(rel_file)

        for rel in CLONE_DIRS:
            copy_tree(rel)
        for rel in CLONE_FILES:
            src = os.path.join(source.home, rel)
            if os.path.isfile(src):
                shutil.copyfile(src, os.path.join(dest.home, rel))
                copied.append(rel)
        # Settings clone sanitized: secret-looking keys stripped and
        # listed by path, values never shown.
        settings_src = os.path.join(source.home, "settings.json")
        if os.path.isfile(settings_src):
            try:
                with open(settings_src, "r",
                          encoding="utf-8") as handle:
                    settings = json.load(handle)
            except (OSError, ValueError):
                settings = {}
                excluded.append("settings.json (unreadable, skipped)")
            if isinstance(settings, dict):
                clean, stripped = strip_secrets(settings)
                for key_path in stripped:
                    excluded.append("settings.json:%s" % key_path)
                self._write_json(
                    os.path.join(dest.home, "settings.json"), clean)
                copied.append("settings.json (sanitized)")
        # Name what stayed behind, so the operator can see the line.
        for rel in ("data", "cron", "gateway", "trusted.json",
                    "current-profile"):
            if os.path.exists(os.path.join(source.home, rel)):
                excluded.append("%s (not cloned)" % rel)
        for entry in sorted(os.listdir(source.home)) \
                if os.path.isdir(source.home) else []:
            if _SECRET_FILE_RE.search(entry) \
                    and entry not in excluded:
                excluded.append(entry)
        identity = {
            "name": dest_name,
            "description": str(
                source.identity.get("description", "") or ""),
            "created_at": _now_iso(),
            "cloned_from": source.name,
            "version": 1,
        }
        self._write_json(os.path.join(dest.home, "profile.json"),
                         identity)
        return {"source": source.name, "dest": dest_name,
                "home": dest.home, "copied": sorted(copied),
                "excluded": sorted(set(excluded))}

    def delete(self, name: str, confirm: bool = False) -> dict:
        profile = self.resolve(name)
        if profile.is_default:
            raise ValueError(
                "the default profile cannot be deleted; its home "
                "is %s and holds the legacy paths" % self.base)
        if not confirm:
            raise ValueError(
                "deleting profile %r removes %s and everything in "
                "it. Re-run with --yes to confirm; nothing was "
                "deleted." % (profile.name, profile.home))
        if not profile.exists:
            raise ValueError("profile %r does not exist"
                             % profile.name)
        # Belt and braces: only ever remove inside profiles/.
        profiles_root = os.path.join(self.base, "profiles")
        target = os.path.abspath(profile.home)
        if os.path.dirname(target) != os.path.abspath(profiles_root):
            raise ValueError("refusing to delete outside %s"
                             % profiles_root)
        shutil.rmtree(target)
        reset = False
        if self.current_name() == profile.name:
            self.use(DEFAULT_PROFILE)
            reset = True
        return {"deleted": profile.name, "home": target,
                "current_reset_to_default": reset}

    @staticmethod
    def _write_json(path: str, data: dict) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
