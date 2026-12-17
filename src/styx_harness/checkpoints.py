"""Checkpoints and rewind for a workspace, backed by a shadow git repo.

The shadow repo lives outside the workspace (under the harness data dir),
keyed by a hash of the workspace path, and uses the workspace as its work
tree. Snapshots stage and commit the whole work tree, respecting the
workspace .gitignore. The workspace's own .git, if it has one, is never
read or written by this module: git itself skips .git directories when
staging, and every command here runs with GIT_DIR pointing at the shadow
repo.

Restore is files-only. It deletes worktree files that are present in the
latest snapshot tree but absent in the target tree, then writes the target
tree back over the worktree and resets the index to the target tree. HEAD
is not moved, so checkpoints taken after the target stay listed, and the
next snapshot commits the restored state on top of them. Files that were
never snapshotted (created after the latest snapshot, ignored by
.gitignore, or inside an excluded data dir) are never deleted by restore.

Known limits, stated plainly:
- A nested git repository inside the workspace is recorded as a gitlink
  (its HEAD hash) only. Its file contents are not snapshotted and are not
  restored.
- Empty directories are not tracked, so restore does not recreate them.
  Directories left empty by a restore deletion are pruned.
- Labels are stored as the commit subject, so only the first line is kept.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_GIT_TIMEOUT_SECONDS = 120


class CheckpointError(Exception):
    """Raised when a checkpoint operation cannot be done safely."""


@dataclass
class Checkpoint:
    id: str
    label: str
    created_at: str
    files: int


class CheckpointManager:
    """Snapshot, list, and restore workspace checkpoints via shadow git."""

    def __init__(self, workspace, data_dir):
        # Canonicalize: callers pass the same workspace as raw,
        # symlinked (/var vs /private/var on macOS), or 8.3-short
        # (Windows temp) paths, and the shadow repo is keyed by
        # this string. Without realpath, desktop list/rewind
        # cannot see checkpoints the runtime took.
        self.workspace = Path(os.path.realpath(os.fspath(workspace)))
        self.data_dir = Path(os.path.realpath(os.fspath(data_dir)))
        key = hashlib.sha256(str(self.workspace).encode("utf-8")).hexdigest()[:16]
        self.git_dir = self.data_dir / "checkpoints" / key / "git"
        self.last_error = ""

    # -- public API -----------------------------------------------------

    def available(self) -> bool:
        """True when a git executable is on PATH."""
        return shutil.which("git") is not None

    def snapshot(self, label: str = ""):
        """Commit the current work tree as a checkpoint.

        Returns the new Checkpoint, or None when git is unavailable or the
        snapshot fails. On failure self.last_error says why.
        """
        if not self.available():
            self.last_error = "git executable not found on PATH"
            return None
        if not self.workspace.is_dir():
            self.last_error = f"workspace does not exist: {self.workspace}"
            return None
        label = (label or "").splitlines()[0] if label else ""
        try:
            self._ensure_repo()
            add_args = ["add", "-A", "--", "."]
            exclude = self._data_dir_exclude()
            if exclude is not None:
                add_args.append(exclude)
            self._git(add_args)
            self._git(["commit", "--allow-empty", "--allow-empty-message",
                       "-m", label])
            checkpoint_id = self._git(["rev-parse", "HEAD"]).stdout.strip()
            created_at = self._git(
                ["log", "-1", "--format=%cI", "HEAD"]).stdout.strip()
            files = len(self._tree_files("HEAD"))
        except CheckpointError as exc:
            self.last_error = str(exc)
            return None
        self.last_error = ""
        return Checkpoint(id=checkpoint_id, label=label,
                          created_at=created_at, files=files)

    def list(self) -> list:
        """All checkpoints, newest first. Empty when there are none."""
        if not self.available():
            self.last_error = "git executable not found on PATH"
            return []
        if not self._has_head():
            return []
        try:
            out = self._git(
                ["log", "--format=%H%x1f%cI%x1f%s%x1e"]).stdout
            checkpoints = []
            for record in out.split("\x1e"):
                record = record.strip("\n")
                if not record:
                    continue
                parts = record.split("\x1f")
                if len(parts) != 3:
                    continue
                checkpoint_id, created_at, label = parts
                checkpoints.append(Checkpoint(
                    id=checkpoint_id,
                    label=label,
                    created_at=created_at,
                    files=len(self._tree_files(checkpoint_id)),
                ))
        except CheckpointError as exc:
            self.last_error = str(exc)
            return []
        self.last_error = ""
        return checkpoints

    def restore(self, checkpoint_id: str) -> dict:
        """Restore worktree files to a checkpoint. See module docstring.

        Returns {"restored": checkpoint_id, "deleted": [relative paths]}.
        Raises CheckpointError for an unknown id or an unsafe deletion.
        """
        if not self.available():
            self.last_error = "git executable not found on PATH"
            raise CheckpointError(self.last_error)
        known = {cp.id for cp in self.list()}
        if checkpoint_id not in known:
            raise CheckpointError(f"unknown checkpoint id: {checkpoint_id}")
        if not self.workspace.is_dir():
            raise CheckpointError(f"workspace does not exist: {self.workspace}")

        latest_files = set(self._tree_files("HEAD"))
        target_files = set(self._tree_files(checkpoint_id))
        to_delete = sorted(latest_files - target_files)

        # Validate every deletion before changing anything.
        for rel in to_delete:
            self._check_deletion_safe(rel)

        deleted = []
        for rel in to_delete:
            path = self.workspace / rel
            if not os.path.lexists(path):
                continue
            if path.is_dir() and not path.is_symlink():
                # A directory now sits where a tracked file was. Only an
                # empty one may go; never remove a tree of unknown files.
                try:
                    path.rmdir()
                except OSError as exc:
                    raise CheckpointError(
                        f"cannot delete {rel}: a non-empty directory is "
                        f"in its place") from exc
            else:
                # unlink removes a symlink itself, never its target.
                path.unlink()
            deleted.append(rel)
            self._prune_empty_parents(path.parent)

        # Reset the index to the target tree, then write it to the
        # worktree. HEAD stays put so later checkpoints remain listed.
        self._git(["read-tree", checkpoint_id])
        self._git(["checkout-index", "-f", "-a"])
        self.last_error = ""
        return {"restored": checkpoint_id, "deleted": deleted}

    # -- internals ------------------------------------------------------

    def _data_dir_exclude(self):
        """Pathspec excluding data_dir when it sits inside the workspace."""
        try:
            rel = self.data_dir.relative_to(self.workspace)
        except ValueError:
            return None
        if str(rel) == ".":
            return ":(exclude)."
        return f":(exclude){rel.as_posix()}"

    def _check_deletion_safe(self, rel: str) -> None:
        path = Path(os.path.abspath(self.workspace / rel))
        if not path.is_relative_to(self.workspace):
            raise CheckpointError(f"refusing to delete outside workspace: {rel}")
        # The parent chain must really live inside the workspace. If a
        # parent component is a symlink pointing out, unlinking through it
        # would delete a file outside the workspace.
        parent = path.parent
        if os.path.lexists(parent):
            real_parent = Path(os.path.realpath(parent))
            real_workspace = Path(os.path.realpath(self.workspace))
            if not real_parent.is_relative_to(real_workspace):
                raise CheckpointError(
                    f"refusing to delete through a symlink that leaves "
                    f"the workspace: {rel}")

    def _prune_empty_parents(self, start: Path) -> None:
        current = start
        while current != self.workspace and current.is_relative_to(self.workspace):
            try:
                current.rmdir()
            except OSError:
                return
            current = current.parent

    def _has_head(self) -> bool:
        if not (self.git_dir / "HEAD").exists():
            return False
        result = self._git(["rev-parse", "--verify", "-q", "HEAD"],
                           check=False)
        return result.returncode == 0

    def _ensure_repo(self) -> None:
        if (self.git_dir / "HEAD").exists():
            return
        self.git_dir.mkdir(parents=True, exist_ok=True)
        result = self._git(["init", "-b", "main"], check=False)
        if result.returncode != 0:
            # Older git without -b. The default branch name is fine here.
            self._git(["init"])

    def _tree_files(self, ref: str) -> list:
        out = self._git(
            ["ls-tree", "-r", "-z", "--name-only", ref]).stdout
        return [name for name in out.split("\0") if name]

    def _git(self, args, check: bool = True) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        # Drop caller git state that would redirect the shadow repo.
        for name in ("GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                     "GIT_PREFIX", "GIT_CEILING_DIRECTORIES"):
            env.pop(name, None)
        env.update({
            "GIT_DIR": str(self.git_dir),
            "GIT_WORK_TREE": str(self.workspace),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Styx",
            "GIT_AUTHOR_EMAIL": "styx@localhost",
            "GIT_COMMITTER_NAME": "Styx",
            "GIT_COMMITTER_EMAIL": "styx@localhost",
        })
        cwd = str(self.workspace) if self.workspace.is_dir() else None
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=cwd,
                env=env,
                # Never inherit caller stdin: under ACP/gateway it
                # is a protocol pipe git must not read or block on
                # (git init hung on Windows with a held-open pipe).
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="surrogateescape",
                timeout=_GIT_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CheckpointError(f"git {' '.join(args)} failed: {exc}") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise CheckpointError(
                f"git {' '.join(args)} failed ({result.returncode}): {detail}")
        return result
