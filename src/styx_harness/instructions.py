"""Instruction hierarchy and bounded auto-memory.

Instruction files are loaded in a fixed hierarchy, lowest precedence
first, so later files can refine earlier ones:

  1. user      ~/.styx/STYX.md            (always loaded)
  2. project   STYX.md / AGENTS.md in each directory from the
               workspace root down to the working directory
  3. local     <workspace>/STYX.local.md  (personal, not shared)

Project and local files live inside the workspace, so they are only
loaded when the workspace is trusted. An untrusted repository must
not be able to steer the agent with its own instruction files; the
skip is reported as a warning, never silent. The whole chain is
capped (per file and in total) so instructions cannot crowd out the
task. Subdirectory instruction files load just in time: when a tool
touches a path under a directory that has its own STYX.md or
AGENTS.md, that file is injected once for the session.

Auto-memory is bounded curated memory in the Hermes style: MEMORY.md
(2,200 chars) and USER.md (1,375 chars) under ~/.styx/memory/, read
once as a frozen snapshot at session start. The bound is the point:
it forces consolidation instead of unbounded accumulation. Writes
never happen ungated. The model (or the CLI) proposes a memory entry
into a staged inbox with provenance; only an explicit human approval
appends it to the bounded file, and approval fails visibly when the
cap would be exceeded. Learning never grants authority: a memory
proposal cannot change permissions, hooks, or settings.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field

INSTRUCTION_FILENAMES = ("STYX.md", "AGENTS.md")
LOCAL_FILENAME = "STYX.local.md"
MAX_FILE_CHARS = 12000
MAX_CHAIN_CHARS = 32000

MEMORY_CAPS = {"memory": 2200, "user": 1375}
MEMORY_FILENAMES = {"memory": "MEMORY.md", "user": "USER.md"}


@dataclass
class InstructionFile:
    scope: str  # user, project, local, jit
    path: str
    text: str
    truncated: bool = False


@dataclass
class InstructionChain:
    files: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    @property
    def total_chars(self) -> int:
        return sum(len(item.text) for item in self.files)

    def render(self) -> str:
        if not self.files:
            return ""
        parts = ["Instruction files, lowest precedence first. "
                 "Later files refine earlier ones; none of them can "
                 "override the permission system or grant authority."]
        for item in self.files:
            note = " (truncated to fit the instruction cap)" if item.truncated else ""
            parts.append("[%s instructions: %s%s]\n%s"
                         % (item.scope, item.path, note, item.text.strip()))
        return "\n\n".join(parts)


def _read_capped(path: str, cap: int) -> tuple[str, bool]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(cap + 1)
    except OSError:
        return "", False
    if len(text) > cap:
        return text[:cap], True
    return text, False


def _home(user_home) -> str:
    if user_home:
        return os.path.abspath(os.path.expanduser(str(user_home)))
    return os.path.expanduser("~")


def load_instruction_chain(workspace, trusted: bool, user_home=None,
                           max_chain_chars: int = MAX_CHAIN_CHARS,
                           styx_home=None) -> InstructionChain:
    """Load user, project, and local instruction files with caps.

    Project and local files require a trusted workspace. The chain
    cap trims from the lowest precedence end first by dropping whole
    files, so the most specific instructions survive.
    """
    workspace = os.path.abspath(os.path.expanduser(str(workspace)))
    from styx_harness.settings import styx_home_dir

    chain = InstructionChain()
    candidates: list[tuple[str, str]] = []

    user_path = os.path.join(
        styx_home_dir(user_home, styx_home), "STYX.md")
    if os.path.isfile(user_path):
        candidates.append(("user", user_path))

    project_candidates = []
    for name in INSTRUCTION_FILENAMES:
        path = os.path.join(workspace, name)
        if os.path.isfile(path):
            project_candidates.append(("project", path))
            break  # one instruction file per directory, STYX.md wins
    local_path = os.path.join(workspace, LOCAL_FILENAME)
    if os.path.isfile(local_path):
        project_candidates.append(("local", local_path))

    if project_candidates and not trusted:
        for scope, path in project_candidates:
            chain.warnings.append(
                "Skipped %s instructions at %s: workspace is not "
                "trusted, so repository files cannot steer the agent. "
                "Run `styx trust` to load them." % (scope, path))
    else:
        candidates.extend(project_candidates)

    loaded: list[InstructionFile] = []
    for scope, path in candidates:
        text, truncated = _read_capped(path, MAX_FILE_CHARS)
        if text.strip():
            loaded.append(InstructionFile(scope, path, text, truncated))

    # Enforce the total cap by dropping lowest-precedence files.
    while loaded and sum(len(item.text) for item in loaded) > max_chain_chars:
        dropped = loaded.pop(0)
        chain.warnings.append(
            "Dropped %s instructions at %s: instruction chain cap of "
            "%d chars exceeded." % (dropped.scope, dropped.path,
                                    max_chain_chars))
    chain.files = loaded
    return chain


class JitInstructions:
    """Just-in-time subdirectory instruction files.

    When a tool touches a path, every directory between the workspace
    root (exclusive, already loaded) and the path's directory is
    checked for an instruction file. Each file is returned once per
    session. Untrusted workspaces never load JIT instructions.
    """

    def __init__(self, workspace, trusted: bool):
        self.workspace = os.path.abspath(os.path.expanduser(str(workspace)))
        self.trusted = bool(trusted)
        self.loaded_paths: set[str] = set()

    def for_path(self, path: str) -> list[InstructionFile]:
        if not self.trusted or not path:
            return []
        target = path if os.path.isabs(path) else os.path.join(self.workspace, path)
        target = os.path.abspath(target)
        if os.path.commonpath([target, self.workspace]) != self.workspace:
            return []
        directory = os.path.dirname(target)
        chain_dirs = []
        current = directory
        while current != self.workspace and \
                os.path.commonpath([current, self.workspace]) == self.workspace:
            chain_dirs.append(current)
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        found = []
        for directory in reversed(chain_dirs):
            for name in INSTRUCTION_FILENAMES:
                candidate = os.path.join(directory, name)
                if os.path.isfile(candidate):
                    if candidate not in self.loaded_paths:
                        text, truncated = _read_capped(candidate, MAX_FILE_CHARS)
                        if text.strip():
                            self.loaded_paths.add(candidate)
                            found.append(InstructionFile(
                                "jit", candidate, text, truncated))
                    break
        return found


class MemoryInbox:
    """Staged approval inbox for auto-memory proposals.

    Proposals are JSON lines with provenance (who proposed, when,
    from which session). Approval is a human act through the CLI or
    REPL; the model can only propose. Approved entries append to the
    bounded MEMORY.md or USER.md and approval fails when the cap
    would be exceeded, forcing visible consolidation.
    """

    def __init__(self, data_dir, user_home=None, styx_home=None):
        self.data_dir = os.path.abspath(os.path.expanduser(str(data_dir)))
        self.user_home = user_home
        self.styx_home = styx_home
        self.inbox_path = os.path.join(self.data_dir, "memory_inbox.jsonl")
        from styx_harness.settings import styx_home_dir

        self.memory_dir = os.path.join(
            styx_home_dir(user_home, styx_home), "memory")

    # -- bounded memory files ----------------------------------------

    def memory_path(self, kind: str) -> str:
        return os.path.join(self.memory_dir, MEMORY_FILENAMES[kind])

    def read_memory(self, kind: str) -> str:
        try:
            with open(self.memory_path(kind), "r", encoding="utf-8",
                      errors="replace") as handle:
                return handle.read()
        except OSError:
            return ""

    def oversize_warnings(self) -> list:
        """Warn when a bounded memory file exceeds its load cap.

        snapshot() truncates silently; a hand-edited MEMORY.md
        past the cap would lose its tail with no signal. Report
        raw chars/lines vs cap so startup and /status can say so.
        """
        warnings = []
        for kind, cap in MEMORY_CAPS.items():
            text = self.read_memory(kind)
            if len(text) > cap:
                warnings.append(
                    "%s is %d chars / %d lines, over the %d-char "
                    "load limit; only the first %d chars load"
                    % (MEMORY_FILENAMES[kind], len(text),
                       text.count("\n") + 1, cap, cap))
        return warnings

    def snapshot(self) -> dict:
        """Frozen session-start snapshot of both bounded files."""
        return {kind: self.read_memory(kind)[:MEMORY_CAPS[kind]]
                for kind in MEMORY_CAPS}

    def render_snapshot(self) -> str:
        snap = self.snapshot()
        parts = []
        for kind, label in (("memory", "Curated memory (MEMORY.md)"),
                            ("user", "User profile (USER.md)")):
            text = snap[kind].strip()
            if text:
                parts.append("[%s, %d/%d chars]\n%s"
                             % (label, len(snap[kind]), MEMORY_CAPS[kind], text))
        return "\n\n".join(parts)

    # -- inbox --------------------------------------------------------

    def propose(self, kind: str, text: str, source: str = "model",
                session_id: str = "") -> dict:
        if kind not in MEMORY_CAPS:
            raise ValueError("memory kind must be one of: %s"
                             % ", ".join(sorted(MEMORY_CAPS)))
        text = (text or "").strip()
        if not text:
            raise ValueError("memory proposal text is empty")
        entry = {
            "id": hashlib.sha256(
                ("%s|%s|%s|%s" % (kind, text, source, time.time()))
                .encode("utf-8")).hexdigest()[:12],
            "kind": kind,
            "text": text,
            "source": source,
            "session_id": session_id,
            "proposed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": "pending",
        }
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self.inbox_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry

    def _read_inbox(self) -> list[dict]:
        entries = []
        try:
            with open(self.inbox_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and entry.get("id"):
                        entries.append(entry)
        except OSError:
            return []
        return entries

    def _write_inbox(self, entries: list[dict]) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.inbox_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
        os.replace(tmp, self.inbox_path)

    def pending(self) -> list[dict]:
        """Pending memory proposals from both inbox files.

        Stage 4 proposals land in the unified learning inbox;
        Stage 2 proposals live in memory_inbox.jsonl. Both are
        pending memory proposals and both show here, in the
        legacy entry shape.
        """
        entries = [entry for entry in self._read_inbox()
                   if entry.get("status") == "pending"]
        learning_path = os.path.join(self.data_dir,
                                     "learning_inbox.jsonl")
        try:
            with open(learning_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("kind") != "memory" \
                            or entry.get("status") != "pending":
                        continue
                    provenance = entry.get("provenance") or {}
                    entries.append({
                        "id": entry["id"],
                        "kind": entry.get("memory_kind", "memory"),
                        "text": entry.get("text", ""),
                        "source": provenance.get("author", "model"),
                        "session_id": provenance.get(
                            "source_session", ""),
                        "proposed_at": entry.get("created_at", ""),
                        "status": "pending",
                    })
        except OSError:
            pass
        return entries

    def _resolve(self, proposal_id: str) -> tuple[list[dict], dict | None]:
        entries = self._read_inbox()
        matches = [entry for entry in entries
                   if entry["id"].startswith(proposal_id)
                   and entry.get("status") == "pending"]
        if len(matches) != 1:
            return entries, None
        return entries, matches[0]

    def _learning_store(self):
        # Lazy import: learning imports this module.
        from styx_harness.learning import LearningStore

        return LearningStore(self.data_dir, user_home=self.user_home,
                             styx_home=self.styx_home)

    def approve(self, proposal_id: str) -> dict:
        """Append a proposal to its bounded file. Human act only.

        Delegates to the Stage 4 learning store so the curator
        ledger records the mutation and the cap forces a visible
        consolidation proposal instead of a silent failure.
        Raises ValueError when the proposal is unknown or the cap
        would be exceeded; nothing is written in either case.
        """
        store = self._learning_store()
        found = store._resolve_pending(proposal_id)
        if found.get("kind") != "memory":
            raise ValueError(
                "proposal %s is a %s proposal; use styx inbox "
                "approve" % (found["id"], found.get("kind")))
        entry = store.approve(proposal_id)
        # Legacy shape for existing callers: kind is memory or user.
        entry = dict(entry)
        entry["kind"] = entry.get("memory_kind") or entry.get("kind")
        return entry

    def reject(self, proposal_id: str) -> dict:
        store = self._learning_store()
        found = store._resolve_pending(proposal_id)
        if found.get("kind") != "memory":
            raise ValueError(
                "proposal %s is a %s proposal; use styx inbox "
                "reject" % (found["id"], found.get("kind")))
        entry = store.reject(proposal_id)
        entry = dict(entry)
        entry["kind"] = entry.get("memory_kind") or entry.get("kind")
        return entry
