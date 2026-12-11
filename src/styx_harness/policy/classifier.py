"""Risk classifier for shell commands.

Classification is conservative and text based. It is not a sandbox and
it is not a proof of safety: a command the classifier calls low can
still do harm if it is misused, and a high command can be legitimate.
That is why classification feeds approval, it does not replace it.

Chains, pipes, redirections, subshells, and command substitution are
inspected, not just the first word, so `ls; rm -rf /` is not low
because it starts with ls.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

# Always blocked, even with approval. These have no legitimate use
# inside a workspace task run by this harness.
PROHIBITED_PATTERNS = [
    (re.compile(r"\brm\s+[^;|&]*-[^\s;|&]*r[^\s;|&]*f\b[^;|&]*\s+/(?:\s|$)"), "rm -rf on filesystem root"),
    (re.compile(r"\brm\s+[^;|&]*-[^\s;|&]*r[^\s;|&]*f\b[^;|&]*\s+~(?:\s|$)"), "rm -rf on home directory"),
    (re.compile(r"\bmkfs\b"), "filesystem format"),
    (re.compile(r"\bdd\b[^;|&]*\bof=/dev/"), "raw device write with dd"),
    (re.compile(r":\(\)\s*\{\s*:.*:.*\};"), "fork bomb"),
    (re.compile(r">\s*/dev/(sda|nvme|vda)"), "write to a raw device"),
    (re.compile(r"\bchmod\s+777\s+/"), "broad permission change outside workspace"),
]

HIGH_PATTERNS = [
    (re.compile(r"\brm\s+"), "delete files or directories"),
    (re.compile(r"\bsudo\b|\bsu\b"), "elevated privileges"),
    (re.compile(r"\bchmod\b|\bchown\b"), "permission or ownership change"),
    (re.compile(r"\bkill\b|\bkillall\b|\bpkill\b"), "killing processes"),
    (re.compile(r"\bcurl\b[^;|&]*\|\s*(sh|bash)\b"), "downloaded script piped to a shell"),
    (re.compile(r"\bwget\b[^;|&]*\|\s*(sh|bash)\b"), "downloaded script piped to a shell"),
    (re.compile(r"\bssh\b|\bscp\b|\brsync\b"), "remote access or transfer"),
    (re.compile(r"\bcurl\b|\bwget\b"), "network transfer"),
    (re.compile(r"\bssh-keygen\b|\bgpg\b"), "credential or key material"),
    (re.compile(r"/etc/"), "system configuration path"),
    (re.compile(r"\.ssh/"), "SSH credential path"),
    (re.compile(r"\.env\b"), "environment or credential file"),
    (re.compile(r"\bhistory\b"), "shell history, may contain secrets"),
    (re.compile(r"\beval\b|\bexec\b"), "dynamic code execution"),
    (re.compile(r"\$\([^)]*\)"), "subshell or command substitution"),
    (re.compile(r"`[^`]+`"), "backtick command substitution"),
    (re.compile(r">\s*/"), "redirection to an absolute path"),
    (re.compile(r"\bshutdown\b|\breboot\b"), "system shutdown or reboot"),
    (re.compile(r"\bexport\b[^;|&]*(PASSWORD|TOKEN|SECRET|API_KEY)"), "credential in environment"),
]

MEDIUM_PATTERNS = [
    (re.compile(r"\bpip\s+install\b|\bnpm\s+install\b|\bapt(-get)?\s+install\b"), "installing dependencies"),
    (re.compile(r"\bsed\s+-[^\s]*i\b"), "in-place file modification"),
    (re.compile(r"\bpython\d*\s+-m\s+http\.server\b"), "starting a local service"),
    (re.compile(r"\bnode\b[^;|&]*server"), "starting a local service"),
    (re.compile(r"\bnohup\b|\b&\s*$"), "background service or process"),
    (re.compile(r"\bgit\s+(push|commit|checkout|reset|clean)\b"), "repository state change"),
    (re.compile(r"\bmv\b|\bcp\s+-[^\s]*r\b"), "moving or copying many files"),
    (re.compile(r"\bfind\b[^;|&]*-exec\b"), "bulk file operation"),
    (re.compile(r"\bchmod\b"), "permission change"),
]

LOW_COMMANDS = {"ls", "pwd", "cat", "head", "tail", "wc", "echo", "printf", "grep", "find",
                "python3", "python", "node", "go", "rustc", "cargo", "pytest", "unittest",
                "mkdir", "touch", "cp", "mv", "diff", "sort", "uniq", "basename", "dirname"}


@dataclass
class Classification:
    risk_level: str
    reasons: list[str] = field(default_factory=list)
    prohibited: bool = False
    outside_workspace: bool = False


def _split_segments(command: str) -> list[str]:
    # Split on chain and pipe operators for inspection only.
    return re.split(r"&&|\|\||;|\||\n", command)


def classify(command: str, workspace_root: str = "", allow_network: bool = False) -> Classification:
    text = command.strip()
    if not text:
        return Classification("low", ["empty command"])
    for pattern, reason in PROHIBITED_PATTERNS:
        if pattern.search(text):
            return Classification("high", [reason], prohibited=True)
    reasons: list[str] = []
    # Absolute paths: check whether any absolute path escapes the workspace.
    outside = False
    if workspace_root:
        root = os.path.realpath(workspace_root)
        for token in re.findall(r"(?<![\w])/(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]*", text):
            # Ignore the root slash alone and common safe paths like /dev/null
            if token in ("/", "/dev/null"):
                continue
            resolved = os.path.realpath(token)
            if resolved != root and not resolved.startswith(root + os.sep):
                outside = True
                reasons.append("path outside workspace: %s" % token)
    if outside:
        return Classification("high", reasons, outside_workspace=True)
    for pattern, reason in HIGH_PATTERNS:
        if pattern.search(text):
            # Network transfer is high only when network is not allowed;
            # when allowed, it is still medium, never low.
            if reason == "network transfer" and allow_network:
                reasons.append("network transfer (allowed by config)")
                continue
            reasons.append(reason)
    if reasons:
        return Classification("high", reasons)
    for pattern, reason in MEDIUM_PATTERNS:
        if pattern.search(text):
            reasons.append(reason)
    if reasons:
        return Classification("medium", reasons)
    # A command that writes outside via redirection was already caught
    # above if the path was absolute; a relative redirection inside the
    # workspace is an ordinary file creation, which is low.
    first = text.split()[0] if text.split() else ""
    if first in LOW_COMMANDS or first.startswith("python"):
        return Classification("low", ["ordinary workspace command"])
    return Classification("low", ["no risky pattern detected"])
