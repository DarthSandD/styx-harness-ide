"""Worktree isolation for delegated children.

isolation=worktree gives the child its own checkout so its edits
cannot touch the parent workspace. When the workspace is a git
repository root, a real `git worktree` is created (detached at
HEAD; uncommitted parent changes are not in it, and the metadata
says so). For a non-git workspace the fallback is a plain directory
copy, labelled "copy" everywhere it is reported, never dressed up
as a worktree.

Merge-back is explicit: `styx worktree merge <id>` (or the
merge_back function) applies the child's changed, created, and
deleted files to the parent. Nothing merges automatically. If the
parent file changed since the baseline and differs from the child
version, the merge refuses and lists the conflicts instead of
overwriting, unless force is given by a human on the CLI.

State lives under <data_dir>/worktrees/<id>.json with a baseline
manifest (relative path to sha256) captured at creation, so diff
and merge work the same for git worktrees and copies.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from datetime import datetime, timezone

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".styx-checkpoints"}
_MAX_MANIFEST_FILES = 20000


def _manifest(root: str) -> dict:
    out: dict = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            try:
                digest = hashlib.sha256()
                with open(full, "rb") as handle:
                    for chunk in iter(lambda: handle.read(65536), b""):
                        digest.update(chunk)
                out[rel] = digest.hexdigest()
            except OSError:
                continue
            if len(out) >= _MAX_MANIFEST_FILES:
                return out
    return out


def _git(root: str, *args, timeout: float = 30.0):
    try:
        result = subprocess.run(
            ["git", "-C", root, *args],
            capture_output=True, text=True, timeout=timeout)
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _is_git_root(root: str) -> bool:
    code, out, _err = _git(root, "rev-parse", "--show-toplevel")
    return code == 0 and os.path.realpath(out) == os.path.realpath(root)


def _store_dir(data_dir: str) -> str:
    path = os.path.join(data_dir, "worktrees")
    os.makedirs(path, exist_ok=True)
    return path


def _save_record(data_dir: str, record: dict) -> None:
    path = os.path.join(_store_dir(data_dir), "%s.json" % record["id"])
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def load_record(data_dir: str, worktree_id: str) -> dict:
    safe = "".join(c for c in worktree_id if c.isalnum() or c in "-_")
    path = os.path.join(data_dir, "worktrees", "%s.json" % safe)
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def list_records(data_dir: str) -> list:
    store = os.path.join(data_dir, "worktrees")
    if not os.path.isdir(store):
        return []
    records = []
    for name in sorted(os.listdir(store)):
        if name.endswith(".json"):
            try:
                with open(os.path.join(store, name), "r",
                          encoding="utf-8") as handle:
                    records.append(json.load(handle))
            except (OSError, ValueError):
                continue
    return records


def create_isolation(parent_root: str, data_dir: str,
                     child_id: str = "") -> dict:
    """Create an isolated checkout. Returns the record dict."""
    parent_root = os.path.realpath(os.path.abspath(parent_root))
    worktree_id = (child_id or uuid.uuid4().hex[:12])
    safe = "".join(c for c in worktree_id if c.isalnum() or c in "-_")
    base = os.path.join(_store_dir(data_dir), safe)
    path = base + "-checkout"
    if os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)
    baseline = _manifest(parent_root)
    kind = "copy"
    note = "plain directory copy (workspace is not a git repository root)"
    if _is_git_root(parent_root):
        code, _out, err = _git(
            parent_root, "worktree", "add", "--detach", path, "HEAD")
        if code == 0 and os.path.isdir(path):
            kind = "git-worktree"
            note = ("git worktree at HEAD; uncommitted parent "
                    "changes are not included")
            # Baseline for diff/merge is the checkout itself, so a
            # dirty parent file the child never touched is not
            # reported as a child change.
            baseline = _manifest(path)
        else:
            note = ("git worktree failed (%s); fell back to a plain "
                    "directory copy" % (err or "unknown error"))
    if kind == "copy":
        shutil.copytree(
            parent_root, path,
            ignore=shutil.ignore_patterns(*_SKIP_DIRS))
    record = {
        "id": safe,
        "kind": kind,
        "path": path,
        "parent_root": parent_root,
        "note": note,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "baseline": baseline,
        "status": "active",
    }
    _save_record(data_dir, record)
    return record


def diff_summary(record: dict) -> dict:
    """Changed/created/deleted relative to the baseline manifest."""
    baseline = record.get("baseline") or {}
    current = _manifest(record["path"]) \
        if os.path.isdir(record["path"]) else {}
    created = sorted(set(current) - set(baseline))
    deleted = sorted(set(baseline) - set(current))
    changed = sorted(path for path in set(current) & set(baseline)
                     if current[path] != baseline[path])
    parts = []
    if created:
        parts.append("created: %s" % ", ".join(created[:20]))
    if changed:
        parts.append("changed: %s" % ", ".join(changed[:20]))
    if deleted:
        parts.append("deleted: %s" % ", ".join(deleted[:20]))
    return {
        "created": created,
        "changed": changed,
        "deleted": deleted,
        "summary": "; ".join(parts) if parts else "no file changes",
        "has_changes": bool(created or changed or deleted),
    }


def merge_back(data_dir: str, worktree_id: str,
               force: bool = False) -> dict:
    """Apply child changes to the parent. Explicit, never automatic.

    Refuses (applying nothing) when a parent file changed since the
    baseline and differs from the child version, unless force.
    """
    record = load_record(data_dir, worktree_id)
    if record.get("status") == "merged":
        return {"ok": False, "error": "worktree %s was already merged"
                % worktree_id, "conflicts": [], "applied": []}
    if not os.path.isdir(record["path"]):
        return {"ok": False, "error": "checkout no longer exists: %s"
                % record["path"], "conflicts": [], "applied": []}
    diff = diff_summary(record)
    baseline = record.get("baseline") or {}
    parent_now = _manifest(record["parent_root"])
    child_now = _manifest(record["path"])
    touched = diff["created"] + diff["changed"] + diff["deleted"]
    conflicts = []
    for rel in touched:
        parent_hash = parent_now.get(rel)
        if parent_hash != baseline.get(rel) \
                and parent_hash != child_now.get(rel):
            conflicts.append(rel)
    if conflicts and not force:
        return {
            "ok": False,
            "error": "merge refused: parent changed since baseline "
                     "for %s (use --force to overwrite)"
                     % ", ".join(conflicts),
            "conflicts": conflicts,
            "applied": [],
        }
    applied = []
    for rel in touched:
        target = os.path.join(record["parent_root"], rel)
        source = os.path.join(record["path"], rel)
        if rel in diff["deleted"]:
            if os.path.exists(target):
                os.remove(target)
            applied.append("deleted %s" % rel)
        else:
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            shutil.copy2(source, target)
            applied.append("%s %s" % (
                "created" if rel in diff["created"] else "changed", rel))
    record["status"] = "merged"
    record["merged_at"] = datetime.now(timezone.utc).isoformat()
    _save_record(data_dir, record)
    return {"ok": True, "error": "", "conflicts": conflicts,
            "applied": applied, "diff": diff["summary"]}


def cleanup(data_dir: str, record: dict) -> bool:
    """Remove the checkout and its record. Returns True if removed."""
    path = record.get("path", "")
    removed = False
    if record.get("kind") == "git-worktree" and os.path.isdir(path):
        code, _out, _err = _git(
            record["parent_root"], "worktree", "remove", "--force", path)
        removed = code == 0 and not os.path.exists(path)
        _git(record["parent_root"], "worktree", "prune")
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
        removed = not os.path.exists(path)
    record_path = os.path.join(
        data_dir, "worktrees", "%s.json" % record.get("id", ""))
    try:
        os.remove(record_path)
    except OSError:
        pass
    return removed
