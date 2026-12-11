"""Workspace manager: default-deny outside the configured root.

All paths are resolved to real paths, including symlinks, before any
comparison. A path that is not the root or inside the root is rejected.
This check runs in the terminal tool, in file tools, and in the policy
engine, so a bypass in one layer does not open the workspace.
"""
from __future__ import annotations

import os


class WorkspaceError(ValueError):
    pass


class WorkspaceManager:
    def __init__(self, root: str):
        self.root = os.path.realpath(os.path.abspath(root))
        os.makedirs(self.root, exist_ok=True)

    def resolve(self, path: str) -> str:
        """Resolve path inside the workspace, or raise WorkspaceError."""
        if path is None or str(path) == "":
            return self.root
        if os.path.isabs(path):
            candidate = os.path.realpath(path)
        else:
            candidate = os.path.realpath(os.path.join(self.root, path))
        if candidate != self.root and not candidate.startswith(self.root + os.sep):
            raise WorkspaceError("path outside workspace: %s" % path)
        return candidate

    def relative(self, path: str) -> str:
        resolved = self.resolve(path)
        return os.path.relpath(resolved, self.root)

    def exists(self, path: str) -> bool:
        try:
            return os.path.exists(self.resolve(path))
        except WorkspaceError:
            return False

    def list_files(self, subdir: str = ".") -> list[str]:
        target = self.resolve(subdir)
        if not os.path.isdir(target):
            raise WorkspaceError("not a directory: %s" % subdir)
        names = []
        for name in sorted(os.listdir(target)):
            full = os.path.join(target, name)
            names.append(os.path.relpath(full, self.root))
        return names
