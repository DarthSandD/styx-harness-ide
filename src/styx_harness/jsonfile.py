"""Durable JSON store files: atomic writes, corrupt quarantine.

Reproduced defect behind this module: several stores loaded a
corrupt/unreadable JSON file as "empty" (the same result as a
missing file) and the next save silently overwrote the only copy,
wiping teams, cron jobs, the gateway allowlist, workspace trust,
goals, and todos without a word. Two rules fix the mechanism:

- Writes are atomic, modeled on tools/files.py _atomic_write:
  unique mkstemp temp in the same directory, flush + fsync,
  os.replace, temp cleanup on failure, plus a best-effort POSIX
  directory fsync so the rename itself survives a crash. A fixed
  or per-pid temp name is not enough: concurrent writers in one
  process (threads) or several processes sharing a pid namespace
  view would clobber each other's temp file.
- Loads distinguish missing from corrupt. Missing is a legitimate
  empty store. Corrupt or unreadable is not: the file is renamed
  to ``<name>.corrupt-<UTC timestamp>`` (never overwritten), a loud
  warning naming both paths goes to stderr, and only then does
  the caller start from empty. The data stays recoverable by hand.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone


def _fsync_dir(parent: str) -> None:
    """Best-effort directory fsync (POSIX); no-op elsewhere."""
    if os.name == "nt":
        return
    try:
        fd = os.open(parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(path: str, data: bytes,
                       mode: int | None = None) -> None:
    """Write bytes so readers see the old file or the new one.

    ``mode`` forces the final permission bits; without it an
    existing file keeps its mode (tools/files.py behavior).
    """
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    if mode is None:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            mode = None
    fd, tmp = tempfile.mkstemp(
        dir=parent, prefix=".%s." % os.path.basename(path),
        suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(parent)


def atomic_write_json(path: str, data, mode: int | None = None) -> None:
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _quarantine_dest(path: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = "%s.corrupt-%s" % (path, stamp)
    counter = 2
    while os.path.exists(dest):
        dest = "%s.corrupt-%s-%d" % (path, stamp, counter)
        counter += 1
    return dest


def quarantine_file(path: str, copy: bool = False) -> str:
    """Move (or copy) ``path`` aside to a .corrupt-<UTC ts> name.

    Returns the destination. Raises OSError if it cannot.
    """
    dest = _quarantine_dest(path)
    if copy:
        shutil.copyfile(path, dest)
    else:
        os.replace(path, dest)
    return dest


def load_json(path: str, default, check=None):
    """Load a JSON store, quarantining corruption instead of wiping.

    Missing file: ``default`` (deep-copied; callers mutate it).
    Corrupt JSON, unreadable file, or a ``check(data)`` shape
    rejection: quarantine-rename the file, warn loudly on stderr
    naming both paths, return ``default``. If the quarantine
    rename itself fails, the warning says so and names the path
    that could not be moved.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (OSError, ValueError) as exc:
        reason = str(exc)
    else:
        if check is None or check(data):
            return data
        reason = "unexpected shape for this store"
    dest = ""
    failure = ""
    if os.path.isfile(path):
        try:
            dest = quarantine_file(path)
        except OSError as exc:
            failure = str(exc)
    else:
        failure = "not a regular file"
    if dest:
        print("Warning: store file %s is corrupt or unreadable (%s); "
              "moved it to %s and starting empty. The moved file is "
              "the only copy of the old data; inspect or restore it "
              "by hand." % (path, reason, dest),
              file=sys.stderr, flush=True)
    else:
        print("Warning: store file %s is corrupt or unreadable (%s) "
              "and could not be quarantined (%s); starting empty. "
              "The next save may overwrite it."
              % (path, reason, failure),
              file=sys.stderr, flush=True)
    return copy.deepcopy(default)
