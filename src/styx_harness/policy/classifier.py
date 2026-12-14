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
import shlex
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
    (re.compile(r"\.env(?!\.(example|sample|template)\b)\b"),
     "environment or credential file"),
    (re.compile(r"\bhistory\b"), "shell history, may contain secrets"),
    (re.compile(r"(?:^|[;|&]\s*)(env|printenv|export\s+-p|set)(\s|$)"),
     "environment dump, may contain secrets"),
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
    (re.compile(r"\b(python\d*|py)\s+-c\b|\bnode\s+(-e|--eval)\b"
                r"|\b(ruby|perl)\s+-e\b|\bphp\s+-r\b"
                r"|\b(bash|sh|zsh)\s+-c\b"
                r"|\b(powershell|pwsh)\b[^;|&]*-(Command|EncodedCommand)\b",
                re.IGNORECASE), "inline code execution"),
    (re.compile(r"\bpython\d*\s+-m\s+http\.server\b"), "starting a local service"),
    (re.compile(r"\bnode\b[^;|&]*server"), "starting a local service"),
    (re.compile(r"\bnohup\b|\b&\s*$"), "background service or process"),
    (re.compile(r"\bgit\s+(commit|checkout|reset|clean)\b"), "repository state change"),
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
    return re.split(r"&&|\|\||;|\||\n|&", command)


# Git global options that take a separate value before the subcommand,
# for example: git -C <path> push, git --git-dir <path> push.
_GIT_VALUE_OPTIONS = {
    "-C", "-c", "--git-dir", "--work-tree", "--namespace",
    "--super-prefix", "--config-env", "--exec-path", "--attr-source",
}
_GIT_WRAPPERS = {"env", "sudo", "command", "builtin", "nohup", "nice", "xargs"}
_SHELL_KEYWORDS = {"then", "do", "else", "elif", "{", "}", "!", "time"}
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _clean_token(token: str) -> str:
    cleaned = token.strip()
    while cleaned.startswith("$(") or cleaned.startswith("(") \
            or cleaned.startswith("`"):
        cleaned = cleaned[2:] if cleaned.startswith("$(") else cleaned[1:]
    return cleaned.rstrip(")`;,").strip("\"'")


def _tokenize(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _git_subcommand(tokens: list[str], start: int) -> str | None:
    """Return the git subcommand after global options, or None."""
    i = start
    while i < len(tokens):
        token = _clean_token(tokens[i])
        if not token:
            i += 1
            continue
        if token == "--":
            return None
        if token in _GIT_VALUE_OPTIONS:
            i += 2
            continue
        if any(token.startswith(opt + "=") for opt in _GIT_VALUE_OPTIONS
               if opt.startswith("--")):
            i += 1
            continue
        if (token.startswith("-C") or token.startswith("-c")) and len(token) > 2:
            i += 1
            continue
        if token.startswith("-") and token != "-":
            # Other global flags (--paginate, --no-pager, --bare, ...).
            i += 1
            continue
        return token
    return None


def _git_subcommands(command: str) -> list[str]:
    """Collect git subcommands in command position, per segment.

    Handles chains and pipes, env/sudo-style wrappers, variable
    assignments, command substitution, and sh -c quoted commands.
    A plain mention such as echo "git push" is one quoted token and
    is not a git invocation.
    """
    found: list[str] = []
    for segment in _split_segments(command):
        tokens = _tokenize(segment)
        if not tokens:
            continue
        # Quoted shell payload: bash -c "git push", eval "git push".
        first = os.path.basename(_clean_token(tokens[0]))
        if first in ("sh", "bash", "zsh", "dash") and "-c" in tokens:
            idx = tokens.index("-c")
            if idx + 1 < len(tokens):
                found.extend(_git_subcommands(tokens[idx + 1]))
        if first == "eval" and len(tokens) > 1:
            found.extend(_git_subcommands(" ".join(tokens[1:])))
        # Command substitution anywhere: echo $(git push), `git push`.
        for pos, raw in enumerate(tokens):
            if raw.startswith("$(") or raw.startswith("`") \
                    or raw.startswith("("):
                if os.path.basename(_clean_token(raw)) == "git":
                    sub = _git_subcommand(tokens, pos + 1)
                    if sub:
                        found.append(sub)
        # Command position, skipping keywords, assignments, wrappers.
        i = 0
        while i < len(tokens):
            token = _clean_token(tokens[i])
            base = os.path.basename(token)
            if token in _SHELL_KEYWORDS or _ASSIGNMENT_RE.match(token):
                i += 1
                continue
            if base in _GIT_WRAPPERS:
                i += 1
                while i < len(tokens):
                    inner = _clean_token(tokens[i])
                    if _ASSIGNMENT_RE.match(inner):
                        i += 1
                        continue
                    if inner.startswith("-") and inner != "-":
                        i += 2 if inner in ("-u", "-g", "-n", "-p") else 1
                        continue
                    break
                continue
            break
        if i < len(tokens) and os.path.basename(_clean_token(tokens[i])) == "git":
            sub = _git_subcommand(tokens, i + 1)
            if sub:
                found.append(sub)
    return found


def _is_git_push(command: str) -> bool:
    return "push" in _git_subcommands(command)


# Credential paths a command may never read, even with approval
# (Stage 9). The sandbox masks these stores and scrubs secret
# environment variables; the classifier is the layer that also
# holds when the sandbox dial is off. Private-key filenames and
# credential-store directories are denied anywhere. A workspace
# .env stays high-risk-with-approval (ordinary dev workflow), but
# an .env outside the workspace, under home, or in a credential
# directory (~/.hermes/.env) is denied outright.
_CREDENTIAL_DIR_SEGMENTS = (
    ".ssh", ".aws", ".gnupg", ".azure", ".kube",
    ".password-store", ".styx",
)
_CREDENTIAL_FILE_NAMES = {
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "id_ecdsa_sk",
    "id_ed25519_sk", ".git-credentials", ".netrc", "vault.json",
    ".credentials.json",
}
_CREDENTIAL_PATH_PAIRS = (
    (".config", "gcloud"), (".config", "gh"), (".docker", "config.json"),
    (".hermes", ".env"), (".claude", ".credentials.json"),
)


def _credential_path_reason(command: str,
                            workspace_root: str) -> str:
    home = os.path.realpath(os.path.expanduser("~"))
    root = os.path.realpath(workspace_root) if workspace_root else ""
    for segment in _split_segments(command):
        for raw in _tokenize(segment):
            token = _clean_token(raw)
            # --flag=value, VAR=value, and redirection prefixes
            # still carry the path as the value part.
            if "=" in token and not token.startswith("="):
                token = token.split("=", 1)[1]
            token = token.lstrip("<>")
            if not token or token.startswith("-"):
                continue
            expanded = token
            for prefix in ("~/", "$HOME/", "${HOME}/"):
                if expanded.startswith(prefix):
                    expanded = os.path.join(home, expanded[len(prefix):])
                    break
            else:
                if expanded in ("~", "$HOME", "${HOME}"):
                    continue
            parts = [part for part in
                     expanded.replace("\\", "/").split("/")
                     if part not in ("", ".")]
            if not parts:
                continue
            basename = parts[-1]
            is_private_key = basename in _CREDENTIAL_FILE_NAMES \
                and not basename.endswith(".pub")
            in_credential_dir = any(
                part in _CREDENTIAL_DIR_SEGMENTS for part in parts)
            pair_hit = any(
                tuple(parts[i:i + 2]) == pair
                for pair in _CREDENTIAL_PATH_PAIRS
                for i in range(len(parts) - 1))
            # Where does this token resolve? Absolute and home
            # paths resolve as written; relative paths resolve
            # against the workspace root (the terminal cwd floor).
            if os.path.isabs(expanded):
                resolved = os.path.realpath(expanded)
            elif root:
                resolved = os.path.realpath(
                    os.path.join(root, expanded))
            else:
                resolved = ""
            outside = bool(resolved) and bool(root) and \
                resolved != root and \
                not resolved.startswith(root + os.sep)
            under_home = bool(resolved) and \
                (resolved == home
                 or resolved.startswith(home + os.sep))
            env_file = basename == ".env" or (
                basename.startswith(".env.")
                and not basename.endswith(
                    (".example", ".sample", ".template")))
            if is_private_key or in_credential_dir or pair_hit:
                return ("credential path is hard-denied: %s" % token)
            if env_file and (outside or under_home):
                return ("credential path outside the workspace "
                        "is hard-denied: %s" % token)
    return ""


def classify(command: str, workspace_root: str = "", allow_network: bool = False) -> Classification:
    text = command.strip()
    if not text:
        return Classification("low", ["empty command"])
    # Git push is hard-blocked, even with approval, in any segment of
    # a chain and behind git global options. Git commit is not.
    if _is_git_push(text):
        return Classification(
            "high",
            ["git push is prohibited (hard-blocked, even with approval)"],
            prohibited=True,
        )
    for pattern, reason in PROHIBITED_PATTERNS:
        if pattern.search(text):
            return Classification("high", [reason], prohibited=True)
    credential_reason = _credential_path_reason(text, workspace_root)
    if credential_reason:
        return Classification("high", [credential_reason],
                              prohibited=True)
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
    # Repository state changes behind git global options, for example
    # git -C <path> commit, are medium like the plain form.
    if any(sub in ("commit", "checkout", "reset", "clean")
           for sub in _git_subcommands(text)):
        if "repository state change" not in reasons:
            reasons.append("repository state change")
    if reasons:
        return Classification("medium", reasons)
    # A command that writes outside via redirection was already caught
    # above if the path was absolute; a relative redirection inside the
    # workspace is an ordinary file creation, which is low.
    first = text.split()[0] if text.split() else ""
    if first in LOW_COMMANDS or first.startswith("python"):
        return Classification("low", ["ordinary workspace command"])
    return Classification("low", ["no risky pattern detected"])
