"""Desktop application state: workspace, baseline, terminals, settings.

Baseline snapshot: at workspace open, text file contents under 200 KB
are stored in memory only, never committed, so Changes can show an
original version and a revert can restore it. A file created and
deleted inside a session still appears in the session audit trail,
because sessions and audit logs are durable even when the file is gone.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import threading

from styx_harness.desktop.events import EventBus
from styx_harness.logging.audit import redact_text
from styx_harness.workspace.manager import WorkspaceManager

TEXT_EXTENSIONS = {".txt", ".md", ".py", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".html", ".css", ".sh"}

_ACCENT_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def normalize_accent_color(value) -> str | None:
    """Return '' (theme default) or a lowercase #rrggbb, else None.

    The accent is interpolated into CSS custom properties on the
    desktop, so only a strict six-digit hex colour may persist;
    anything else (named colours, rgb(), url(), injection attempts)
    is rejected rather than sanitised into a different colour.
    """
    if value == "":
        return ""
    if isinstance(value, str) and _ACCENT_RE.match(value.strip()):
        return value.strip().lower()
    return None


class UserTerminal:
    def __init__(self, term_id: str, cwd: str):
        self.id = term_id
        self.cwd = cwd
        self.buffer = ""
        self._lock = threading.Lock()
        self.proc = subprocess.Popen(["sh"], cwd=cwd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1)
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def _read_loop(self):
        try:
            while True:
                chunk = self.proc.stdout.readline()
                if not chunk:
                    break
                with self._lock:
                    self.buffer += redact_text(chunk)
                    if len(self.buffer) > 100000:
                        self.buffer = self.buffer[-100000:]
        except Exception:
            pass

    def write(self, text: str) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.stdin.write(text)
                self.proc.stdin.flush()
            except Exception:
                pass

    def stop(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass

    def running(self) -> bool:
        return self.proc.poll() is None


class AppState:
    def __init__(self, workspace_root: str, data_dir: str):
        self.workspace = WorkspaceManager(workspace_root)
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.bus = EventBus()
        self.baseline: dict[str, str] = {}
        self.take_baseline()
        self.terminals: dict[str, UserTerminal] = {}
        self._term_counter = 0
        self.current_task: dict = {"status": "idle", "session_id": "", "task": ""}
        # The conversation the composer continues. Set when a task
        # starts or a sidebar session is opened; cleared by New
        # session, workspace, or profile switches.
        self.active_session_id = ""
        # Session presence (Stage 54): the desktop's registration
        # of the active session, so a terminal resuming it warns.
        # Follows active_session_id transitions in server.py.
        self.presence_handle = None
        self.presence_session_id = ""
        self.task_thread: threading.Thread | None = None
        # Serializes check-and-start for hook wakes against the
        # composer POST path, so one session never gets two runs.
        self.task_lock = threading.Lock()
        self.task_runtime = None
        self.pending_approvals: dict[str, dict] = {}
        self._approval_counter = 0
        self.settings = self._load_settings()
        # Local API auth token. serve() always sets one (from
        # STYX_DESKTOP_TOKEN or generated); empty means an embedding
        # process explicitly opted into unauthenticated loopback dev.
        self.token = os.environ.get("STYX_DESKTOP_TOKEN", "")
        self.profile_name = os.environ.get("STYX_PROFILE", "") or "default"

    def _load_settings(self) -> dict:
        path = os.path.join(self.data_dir, "settings.json")
        defaults = {
            "theme": "system", "permission_mode": "ask",
            "provider": "mock", "model": "", "base_url": "",
            "max_iterations": 20, "command_timeout": 30, "max_output_chars": 20000,
            "next_prompt_suggestions": True, "accent_color": "",
            "effort": "",
        }
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    saved = json.load(handle)
                if isinstance(saved, dict):
                    defaults.update({k: v for k, v in saved.items()
                                 if "key" not in k.lower()
                                 and "token" not in k.lower()
                                 and "secret" not in k.lower()})
            except Exception:
                pass
        # A hand-edited settings file must not smuggle arbitrary CSS
        # into the accent custom property.
        accent = normalize_accent_color(defaults.get("accent_color", ""))
        defaults["accent_color"] = accent if accent is not None else ""
        from styx_harness.config import normalize_effort

        defaults["effort"] = normalize_effort(
            defaults.get("effort", "")) or ""
        return defaults

    def save_settings(self, updates: dict) -> dict:
        allowed = {"theme", "permission_mode", "provider", "model", "base_url",
                   "max_iterations", "command_timeout", "max_output_chars",
                   "next_prompt_suggestions", "accent_color", "effort"}
        for key, value in updates.items():
            if key not in allowed:
                continue
            if key == "next_prompt_suggestions" \
                    and not isinstance(value, bool):
                continue
            if key == "accent_color":
                value = normalize_accent_color(value)
                if value is None:
                    continue
            if key == "effort":
                from styx_harness.config import normalize_effort

                value = normalize_effort(value)
                if value is None:
                    continue
            self.settings[key] = value
        path = os.path.join(self.data_dir, "settings.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.settings, handle, indent=2, sort_keys=True)
        return self.settings

    def take_baseline(self) -> None:
        self.baseline = {}
        for dirpath, dirnames, filenames in os.walk(self.workspace.root):
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", "node_modules")]
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.workspace.root)
                try:
                    if os.path.getsize(full) > 200000:
                        continue
                    with open(full, "r", encoding="utf-8", errors="strict") as handle:
                        self.baseline[rel] = handle.read()
                except Exception:
                    continue

    def list_tree(self) -> list[dict]:
        out = []
        for dirpath, dirnames, filenames in os.walk(self.workspace.root):
            dirnames[:] = sorted([d for d in dirnames if d not in (".git", "__pycache__", "node_modules")])
            for name in sorted(dirnames):
                full = os.path.join(dirpath, name)
                out.append({"path": os.path.relpath(full, self.workspace.root), "type": "folder"})
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                out.append({"path": os.path.relpath(full, self.workspace.root), "type": "file",
                            "size": os.path.getsize(full)})
        return out

    def changes(self) -> list[dict]:
        current: dict[str, str] = {}
        for dirpath, dirnames, filenames in os.walk(self.workspace.root):
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", "node_modules")]
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.workspace.root)
                try:
                    if os.path.getsize(full) > 200000:
                        continue
                    with open(full, "r", encoding="utf-8", errors="strict") as handle:
                        current[rel] = handle.read()
                except Exception:
                    continue
        out = []
        for rel, content in sorted(current.items()):
            if rel not in self.baseline:
                out.append({"path": rel, "status": "created"})
            elif self.baseline[rel] != content:
                out.append({"path": rel, "status": "modified"})
        for rel in sorted(self.baseline):
            if rel not in current:
                out.append({"path": rel, "status": "deleted"})
        return out

    def diff_for(self, rel: str) -> dict:
        original = self.baseline.get(rel, "")
        try:
            target = self.workspace.resolve(rel)
            current = ""
            if os.path.exists(target):
                with open(target, "r", encoding="utf-8", errors="replace") as handle:
                    current = handle.read()
        except Exception as exc:
            current = ""
            original = ""
            return {"path": rel, "original": "", "current": "", "diff": str(exc)}
        diff = "\n".join(difflib.unified_diff(original.splitlines(), current.splitlines(),
                                                fromfile="original/%s" % rel, tofile="current/%s" % rel, lineterm=""))
        return {"path": rel, "original": original, "current": current, "diff": diff}

    def create_terminal(self) -> UserTerminal:
        self._term_counter += 1
        term_id = "term-%d" % self._term_counter
        term = UserTerminal(term_id, self.workspace.root)
        self.terminals[term_id] = term
        return term
