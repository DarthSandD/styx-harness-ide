"""Terminal UX layer (Stage 19): Claude Code-class REPL surface.

Clean-room ANSI rendering, stdlib only. Banner box, amber prompt,
streaming assistant text, tool-call cards, colored diffs, approval
cards, slash palette, status line, readline history + slash tab
completion, multiline continuation. Colors only on a real TTY and
never when NO_COLOR is set or STYX_TUI=0; plain text otherwise so
pipes, CI, and tests see stable output.
"""
from __future__ import annotations

import os
import shutil
import sys

AMBER = "\033[38;5;214m"
DIM = "\033[2m"
BOLD = "\033[1m"
GREEN = "\033[32m"
RED = "\033[31m"
CYAN = "\033[36m"
RESET = "\033[0m"


def tui_enabled(stream=None) -> bool:
    if os.environ.get("STYX_TUI", "").strip() == "0":
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "") == "dumb":
        return False
    stream = stream or sys.stdout
    return bool(getattr(stream, "isatty", lambda: False)())


class Theme:
    def __init__(self, enabled=None, ascii=None):
        self.enabled = tui_enabled() if enabled is None else enabled
        if ascii is None:
            encoding = (getattr(sys.stdout, "encoding", "") or "").lower()
            ascii = "utf" not in encoding
        self.ascii = ascii

    def paint(self, text, *codes):
        if not self.enabled:
            return text
        return "".join(codes) + text + RESET

    def width(self):
        return max(60, min(shutil.get_terminal_size((100, 24)).columns, 120))


def render_banner(theme, version, workspace, provider, model, mode,
                  profile="default"):
    w = theme.width()
    title = ("%s Styx %s" % ("*" if theme.ascii else "✳", version))
    lines = [
        title,
        "",
        "  %s - %s" % (provider, model or "not set") if theme.ascii else "  %s · %s" % (provider, model or "not set"),
        "  %s" % workspace,
        "  mode %s - profile %s" % (mode, profile) if theme.ascii else "  mode %s · profile %s" % (mode, profile),
        "",
        "  /help commands - Tab completes slash - \\ continues" if theme.ascii else "  /help commands · Tab completes slash · \\ continues a line",
        "  Ctrl-C interrupt - Ctrl-D exit - approvals exact" if theme.ascii else "  Ctrl-C interrupt · Ctrl-D exit · approvals are exact",
    ]
    inner = w - 4
    tl, tr, bl, br, hz, vt = ("+", "+", "+", "+", "-", "|") \
        if theme.ascii else ("╭", "╮", "╰", "╯", "─", "│")
    out = [tl + hz * (w - 2) + tr]
    for i, line in enumerate(lines):
        text = ("  " + line) if i == 0 else line
        out.append(vt + " " + text[:inner].ljust(inner) + " " + vt)
    out.append(bl + hz * (w - 2) + br)
    rendered = "\n".join(out)
    if theme.enabled:
        rendered = rendered.replace(title, theme.paint(title, AMBER, BOLD), 1)
    return rendered


def render_prompt(theme):
    # \001/\002 keep readline width math correct around ANSI.
    mark = ">" if theme.ascii else "❯"
    if theme.enabled:
        return "\001" + AMBER + BOLD + "\002" + mark + "\001" + RESET + "\002 "
    return mark + " "


def render_user(theme, text):
    return theme.paint(("> " if theme.ascii else "❯ "), AMBER, BOLD) + text


def render_assistant(theme, text):
    lines = str(text).splitlines() or [""]
    head = theme.paint(("* " if theme.ascii else "⏺ "), AMBER) + lines[0]
    rest = ["  " + line for line in lines[1:]]
    return "\n".join([head] + rest)


def _tool_subject(name, args):
    args = args or {}
    for key in ("path", "command", "pattern", "url", "query", "operation"):
        if args.get(key):
            return str(args[key])[:90]
    return ""


def render_tool_card(theme, name, args=None, ok=None, summary=""):
    subject = _tool_subject(name, args)
    label = theme.paint(("* %s" if theme.ascii else "⏺ %s") % name, CYAN, BOLD)
    if subject:
        label += theme.paint("(%s)" % subject, DIM)
    if ok is None:
        return label
    mark = theme.paint("ok" if theme.ascii else "✓", GREEN) if ok else theme.paint("x" if theme.ascii else "✗", RED)
    tail = (" " + summary[:110]) if summary else ""
    return ("  -> %s%s" if theme.ascii else "  ⎿ %s%s") % (mark, tail)


def render_diff(theme, diff, limit=60):
    out = []
    for line in str(diff).splitlines()[:limit]:
        if line.startswith("+") and not line.startswith("+++"):
            out.append(theme.paint(line, GREEN))
        elif line.startswith("-") and not line.startswith("---"):
            out.append(theme.paint(line, RED))
        elif line.startswith("@@"):
            out.append(theme.paint(line, CYAN))
        else:
            out.append(line)
    if len(str(diff).splitlines()) > limit:
        out.append(theme.paint(
            "… diff truncated for display; approval binds full content", DIM))
    return "\n".join(out)


def render_approval(theme, command_or_key, cwd, risk, reasons,
                    detail=None):
    w = theme.width()
    vt = "|" if theme.ascii else "│"
    out = [theme.paint(("+-- Approval required (%s risk)" if theme.ascii else "╭─ Approval required (%s risk)") % risk, AMBER, BOLD)]
    detail = detail or {}
    if detail.get("subagent"):
        out.append(vt + " From: %s" % detail["subagent"])
    if detail.get("tool"):
        out.append(vt + " Tool: %s%s" % (
            detail["tool"],
            ("  " + detail["path"]) if detail.get("path") else ""))
    out.append(vt + " " + theme.paint(str(command_or_key)[:w - 4], BOLD))
    out.append(theme.paint(vt + " %s" % cwd, DIM))
    if reasons:
        out.append(vt + " Why: %s" % "; ".join(reasons))
    if detail.get("diff"):
        out.append(vt)
        for line in render_diff(theme, detail["diff"]).splitlines():
            out.append(vt + " " + line)
    out.append(theme.paint(
        vt + " Approving covers this exact command or key only.", DIM))
    out.append(theme.paint("+--" if theme.ascii else "╰─", AMBER))
    return "\n".join(out)


def render_status(theme, text):
    return theme.paint("  " + text, DIM)


def render_slash(theme, rows):
    return "\n".join(
        "  %s %s" % (theme.paint("%-14s" % name, CYAN), desc)
        for name, desc in rows)


class StreamPrinter:
    """Streaming assistant deltas with a ⏺ head, Claude Code style."""

    def __init__(self, theme, stream=None):
        self.theme = theme
        self.stream = stream or sys.stdout
        self.started = False
        self.any = False

    def delta(self, text):
        if not text:
            return
        if not self.started:
            self.stream.write("\n" + self.theme.paint("* " if self.theme.ascii else "⏺ ", AMBER))
            self.started = True
        self.any = True
        self.stream.write(text)
        self.stream.flush()

    def finish(self):
        if self.started:
            self.stream.write("\n")
            self.stream.flush()
        self.started = False


def make_event_printer(theme, stream=None):
    """Tool cards from runtime events; deltas handled separately."""
    out = stream or sys.stdout

    def on_event(entry):
        kind = entry.get("type")
        if kind == "tool_call":
            out.write("\n" + render_tool_card(
                theme, entry.get("name", "tool"), entry.get("args")) + "\n")
            out.flush()
        elif kind == "tool_result":
            ok = bool(entry.get("ok"))
            summary = "" if ok else str(entry.get("error") or "")[:110]
            out.write(render_tool_card(
                theme, entry.get("name", "tool"), ok=ok,
                summary=summary) + "\n")
            out.flush()
        elif kind == "checkpoint_created":
            out.write(render_status(
                theme, "checkpoint %s" % str(entry.get("id", ""))[:12]) + "\n")
            out.flush()
    return on_event


def setup_readline(slash_names, history_path=""):
    """History + slash tab completion. Returns True when active."""
    try:
        import readline
    except ImportError:
        return False
    names = list(slash_names)

    def completer(text, state):
        matches = [n for n in names if n.startswith(text)] \
            if text.startswith("/") else []
        return matches[state] if state < len(matches) else None

    readline.set_completer(completer)
    readline.parse_and_bind("tab: complete")
    readline.set_history_length(500)
    if history_path:
        try:
            readline.read_history_file(history_path)
        except (OSError, IOError):
            pass
    return True


def save_history(history_path):
    if not history_path:
        return
    try:
        import readline
        directory = os.path.dirname(history_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        readline.write_history_file(history_path)
    except Exception:
        pass


def read_multiline(prompt, continuation="… ", input_fn=input):
    """One logical line; trailing backslash continues (Claude Code)."""
    parts = []
    first = True
    while True:
        line = input_fn(prompt if first else continuation)
        first = False
        if line.endswith("\\") and not line.endswith("\\\\"):
            parts.append(line[:-1])
            continue
        parts.append(line)
        return "\n".join(parts)
