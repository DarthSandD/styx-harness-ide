"""Terminal UX layer: line REPL surface plus full-screen TUI.

Clean-room rendering, stdlib only. The line surface provides the
banner box, amber prompt, streaming assistant text, tool-call cards,
colored diffs, approval cards, slash palette, status line, readline
history + slash tab completion, and multiline continuation. Colors
only on a real TTY and never when NO_COLOR is set or STYX_TUI=0;
plain text otherwise so pipes, CI, and tests see stable output.

The full-screen surface (``styx tui`` / ``styx repl --fullscreen``)
is a curses alternate-screen app: scrollback pane, multiline prompt
editor, live slash palette, status bar, optional mouse (wheel scroll,
click to place the cursor or pick a palette row), bracketed paste,
and modal approval / question prompts that never leave the screen.
While a turn runs, the composer stays live: Enter queues the text
as a steer for the next turn boundary, Esc/Ctrl-C interrupt, and
approval/question modals keep exclusive keyboard ownership.
Its state machine (``FullscreenApp``) is pure and unit-testable
without a TTY; ``FullscreenSession`` is the thin curses driver.
Where curses or a TTY is unavailable (Windows, pipes, TERM=dumb,
STYX_TUI=0) callers fall back to the line REPL.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field

AMBER = "\033[38;2;255;178;36m"
TEXT = "\033[38;2;242;239;233m"
MUTED = "\033[38;2;168;165;156m"
FAINT = "\033[38;2;110;108;100m"
DIM = MUTED
BOLD = "\033[1m"
GREEN = "\033[38;2;126;201;143m"
RED = "\033[38;2;224;122;95m"
CYAN = AMBER
USER_BG = "\033[48;2;38;38;36m"
ADD_BG = "\033[48;2;24;42;28m"
DEL_BG = "\033[48;2;46;28;24m"
CODE_BG = "\033[48;2;34;32;28m"
ITALIC = "\033[3m"
UNDERLINE = "\033[4m"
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
        return max(60, min(shutil.get_terminal_size((100, 24)).columns, 100))


def _fit(text, width):
    text = str(text)
    return text[:width].ljust(width) if len(text) > width else text.ljust(width)


_BANNER_ANSI = {
    "banner_border": (FAINT,),
    "banner_title": (AMBER, BOLD),
    "banner_heading": (AMBER, BOLD),
    "banner_accent": (AMBER,),
    "banner_text": (TEXT,),
    "banner_muted": (MUTED,),
    "banner_faint": (FAINT,),
    "plain": (),
}


def render_banner_segments(version, workspace, provider, model, mode,
                           profile="default", ascii=False, width=88):
    """Welcome panel as styled segment rows: [[(text, style), ...]].

    Layout follows the Claude Code / Hermes class of CLI: a bordered
    panel whose title sits in the top rule, identity + model + cwd on
    the left, getting-started tips on the right, divided by a rule.
    Segment form lets the full-screen scrollback keep the colors the
    line REPL paints with ANSI; ``render_banner`` is the ANSI view.
    """
    w = max(40, min(int(width), 100))
    sep = " - " if ascii else " \u00b7 "
    spark = "*" if ascii else "\u2733"
    tl, tr, bl, br, hz, vt = ("+", "+", "+", "+", "-", "|") if ascii else ("\u256d", "\u256e", "\u2570", "\u256f", "\u2500", "\u2502")
    title = "%s Styx v%s " % (spark, version)
    top = tl + hz * 2 + title + hz * max(0, w - 4 - len(title)) + tr
    out = [[(top, "banner_border")]]
    if w < 76:
        rows = [("Welcome to Styx", "banner_title"),
                ("%s%s%s%s%s" % (provider, sep, model or "not set",
                                 sep, mode), "banner_muted"),
                (str(workspace), "banner_muted"),
                ("/help commands  /status session  /exit quit",
                 "banner_muted")]
        for row, style in rows:
            out.append([(vt, "banner_border"), (" ", "plain"),
                        (_fit(row, w - 4), style), (" ", "plain"),
                        (vt, "banner_border")])
        out.append([(bl + hz * (w - 2) + br, "banner_border")])
        return out
    left_w = 34
    right_w = w - left_w - 7
    # Ferry mark: mast, sail, hull, river. Geometric, own brand.
    boat = ["       |", "       |\\", "    \\__|__/"] if ascii else \
        ["       \u2502", "       \u2502\u2572",
         "    \u2572\u2500\u2500\u2534\u2500\u2500\u2571"]
    left = [("Welcome to Styx", "banner_title"), ("", "plain"),
            (boat[0], "banner_accent"), (boat[1], "banner_accent"),
            (boat[2], "banner_accent"),
            ("    ~ ~ ~ ~ ~ ~", "banner_faint"),
            ("%s%s%s" % (model or "not set", sep, provider),
             "banner_text"),
            ("%s mode%s%s" % (mode, sep, profile), "banner_muted"),
            (str(workspace), "banner_faint")]
    # No "? for shortcuts" here: that hint lives under the composer
    # (line REPL) / in the status row (full-screen), exactly once.
    right = [("Tips for getting started", "banner_heading"),
             ("Type a task, or / for commands", "banner_muted"),
             ("@file adds context, !cmd runs shell", "banner_muted"),
             ("", "plain"),
             ("Session", "banner_heading"),
             ("/status  model, mode, context", "banner_muted"),
             ("/plan    read-only planning", "banner_muted"),
             ("/rewind  undo to a checkpoint", "banner_muted"),
             ("/exit    quit (ctrl+d)", "banner_muted")]
    for (ltext, lstyle), (rtext, rstyle) in zip(left, right):
        out.append([(vt, "banner_border"), (" ", "plain"),
                    (_fit(ltext, left_w), lstyle), (" ", "plain"),
                    (vt, "banner_border"), (" ", "plain"),
                    (_fit(rtext, right_w), rstyle), (" ", "plain"),
                    (vt, "banner_border")])
    out.append([(bl + hz * (w - 2) + br, "banner_border")])
    return out


def render_banner(theme, version, workspace, provider, model, mode,
                  profile="default"):
    rows = render_banner_segments(
        version, workspace, provider, model, mode, profile,
        ascii=theme.ascii, width=theme.width())
    lines = []
    for row in rows:
        lines.append("".join(
            theme.paint(text, *_BANNER_ANSI.get(style, ()))
            if _BANNER_ANSI.get(style) else text
            for text, style in row))
    return "\n".join(lines)


def render_composer_top(theme):
    w = theme.width()
    if theme.ascii:
        return theme.paint("+" + "-" * (w - 2) + "+", FAINT)
    return theme.paint("\u256d" + "\u2500" * (w - 2) + "\u256e", FAINT)


def render_composer_bottom(theme, left="? for shortcuts", right=""):
    w = theme.width()
    if theme.ascii:
        rule = theme.paint("+" + "-" * (w - 2) + "+", FAINT)
    else:
        rule = theme.paint("\u2570" + "\u2500" * (w - 2) + "\u256f", FAINT)
    hint = "  " + left
    if right:
        hint += " " * max(1, w - len(hint) - len(right)) + right
    return rule + "\n" + theme.paint(hint[:w], FAINT)


def render_prompt(theme):
    # \001/\002 keep readline width math correct around ANSI.
    mark = "> " if theme.ascii else "\u2502 \u276f "
    if theme.enabled:
        return "\001" + FAINT + "\002" + mark[:2] + "\001" + RESET + "\002" + "\001" + AMBER + BOLD + "\002" + mark[2:] + "\001" + RESET + "\002"
    return mark


def render_user(theme, text):
    mark = "> " if theme.ascii else "\u276f "
    if not theme.enabled:
        return mark + text
    return USER_BG + TEXT + (" " + mark + text).ljust(theme.width()) + RESET


_INLINE_RE = re.compile(
    r"`([^`]+)`|\*\*([^*]+)\*\*|(?<!\w)\*([^\s*][^*]*?)\*(?!\w)"
    r"|\[([^\]]+)\]\(([^)\s]+)\)")


def render_inline(theme, text):
    """Inline markdown: code, bold, italic, links. Plain strips marks."""
    out, pos = [], 0
    for match in _INLINE_RE.finditer(str(text)):
        out.append(str(text)[pos:match.start()])
        code, bold, italic, label, url = match.groups()
        if code is not None:
            # Inline code is a quiet chip, not an amber shout: amber
            # is reserved for brand, prompt, and selection.
            out.append(theme.paint(code, TEXT, CODE_BG)
                       if theme.enabled else code)
        elif bold is not None:
            out.append(theme.paint(bold, TEXT, BOLD)
                       if theme.enabled else bold)
        elif italic is not None:
            out.append(theme.paint(italic, ITALIC)
                       if theme.enabled else italic)
        else:
            shown = theme.paint(label, UNDERLINE) if theme.enabled else label
            if url and url != label:
                shown += theme.paint(" (%s)" % url, FAINT)
            out.append(shown)
        pos = match.end()
    out.append(str(text)[pos:])
    return "".join(out)


class MarkdownRenderer:
    """Line-at-a-time markdown-lite; safe for streaming deltas."""

    def __init__(self, theme):
        self.theme = theme
        self.in_code = False
        self.code_lang = ""

    def feed(self, line):
        theme, raw = self.theme, str(line).rstrip("\n")
        stripped = raw.strip()
        if stripped.startswith("```"):
            if self.in_code:
                self.in_code = False
                return theme.paint("  " + ("-" if theme.ascii else "\u2500") * 24, FAINT)
            self.in_code = True
            self.code_lang = stripped[3:].strip()
            label = self.code_lang or "code"
            return theme.paint("  " + ("-" if theme.ascii else "\u2500") * 3
                               + " " + label, FAINT)
        if self.in_code:
            body = "    " + raw
            return theme.paint(body, TEXT, CODE_BG) if theme.enabled else body
        if not stripped:
            return ""
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            text = render_inline(theme, heading.group(2))
            return theme.paint(text, AMBER if len(heading.group(1)) == 1
                               else TEXT, BOLD) if theme.enabled else text
        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", stripped):
            return theme.paint((" -" if theme.ascii else " \u2500") * 24, FAINT)
        bullet = re.match(r"^(\s*)[-*+]\s+(.*)$", raw)
        if bullet:
            mark = "-"
            return "%s%s %s" % (bullet.group(1), theme.paint(mark, MUTED),
                                render_inline(theme, bullet.group(2)))
        numbered = re.match(r"^(\s*)(\d+)[.)]\s+(.*)$", raw)
        if numbered:
            return "%s%s %s" % (numbered.group(1),
                                theme.paint(numbered.group(2) + ".", MUTED),
                                render_inline(theme, numbered.group(3)))
        if stripped.startswith(">"):
            bar = "|" if theme.ascii else "\u2502"
            return theme.paint(bar + " ", FAINT) + theme.paint(
                render_inline(theme, stripped[1:].strip()), MUTED)
        return render_inline(theme, raw)


def render_markdown(theme, text):
    renderer = MarkdownRenderer(theme)
    return "\n".join(renderer.feed(line)
                     for line in str(text).splitlines())


def render_assistant(theme, text):
    lines = render_markdown(theme, text).splitlines() or [""]
    head = theme.paint(("* " if theme.ascii else "\u25cf "), TEXT) + lines[0]
    rest = [("  " + line) if line else "" for line in lines[1:]]
    return "\n".join([head] + rest)


_TOOL_NAMES = {
    "read": "Read", "edit": "Edit", "write": "Write", "bash": "Bash",
    "grep": "Grep", "glob": "Glob", "web_fetch": "Fetch",
    "web_search": "Search", "delegate": "Task", "ask_user": "Ask",
    "advisor": "Advisor",
    "lsp": "LSP", "browser": "Browser", "computer": "Computer",
}


def _tool_subject(name, args):
    args = args or {}
    for key in ("path", "command", "pattern", "url", "query", "operation"):
        if args.get(key):
            value = str(args[key]).replace("\n", " ")
            if key in ("pattern", "query"):
                value = '"%s"' % value
            return value[:90] + ("\u2026" if len(value) > 90 else "")
    return ""


def render_tool_card(theme, name, args=None, ok=None, summary="",
                     elapsed=None):
    if ok is None:
        subject = _tool_subject(name, args)
        label = theme.paint(("* " if theme.ascii else "\u25cf "), TEXT) \
            + theme.paint(_TOOL_NAMES.get(name, name), TEXT, BOLD)
        if subject:
            label += theme.paint("(%s)" % subject, MUTED)
        return label
    mark = "" if ok else theme.paint("x " if theme.ascii else "\u2717 ", RED)
    tail = str(summary)[:110] if summary else ""
    if not ok and tail:
        tail = theme.paint(tail, RED)
    if elapsed is not None and elapsed >= 0.05:
        tail += theme.paint(" \u00b7 %.1fs" % elapsed, FAINT)
    branch = "  -> " if theme.ascii else "  \u2514  "
    return "%s%s%s" % (theme.paint(branch, FAINT), mark, tail)


def render_diff(theme, diff, limit=60):
    """Unified diff with line-number gutter and +/- counts."""
    lines = str(diff).splitlines()
    old_no = new_no = None
    parsed = []
    for line in lines:
        hunk = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)", line)
        if hunk:
            old_no, new_no = int(hunk.group(1)), int(hunk.group(2))
            parsed.append(("hunk", None, line))
        elif line.startswith("---"):
            continue
        elif line.startswith("+++"):
            name = line[4:].strip()
            parsed.append(("file", None,
                           name[2:] if name.startswith("b/") else name))
        elif line.startswith("+"):
            parsed.append(("add", new_no, line[1:]))
            if new_no is not None:
                new_no += 1
        elif line.startswith("-"):
            parsed.append(("del", old_no, line[1:]))
            if old_no is not None:
                old_no += 1
        else:
            parsed.append(("ctx", new_no,
                           line[1:] if line.startswith(" ") else line))
            if old_no is not None:
                old_no += 1
            if new_no is not None:
                new_no += 1
    adds = sum(1 for kind, _n, _t in parsed if kind == "add")
    dels = sum(1 for kind, _n, _t in parsed if kind == "del")
    gutter = max(2, len(str(max([n or 0 for _k, n, _t in parsed] + [0]))))
    width = min(theme.width(), 100)
    out = []
    for kind, number, text in parsed[:limit]:
        if kind in ("file", "hunk"):
            continue
        sign = {"add": "+", "del": "-", "ctx": " "}[kind]
        num = ("%*s" % (gutter, number)) if number is not None \
            else " " * gutter
        body = " %s %s %s" % (num, sign, text.expandtabs(4))
        if len(body) > width:
            body = body[:width - 1] + "\u2026"
        if kind == "add":
            out.append(theme.paint(body.ljust(width), GREEN, ADD_BG)
                       if theme.enabled else body)
        elif kind == "del":
            out.append(theme.paint(body.ljust(width), RED, DEL_BG)
                       if theme.enabled else body)
        else:
            out.append(theme.paint(body, MUTED))
    if len(parsed) > limit:
        out.append(theme.paint(
            "\u2026 diff truncated for display; approval binds full content",
            DIM))
    if adds or dels:
        out.append(theme.paint("    +%d -%d" % (adds, dels), FAINT))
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
        if detail.get("kind") == "text":
            # Plain-text card (cron): the diff renderer would
            # drop --- lines and strip +/- prefixes from the
            # very prompt being approved.
            lines = str(detail["diff"]).splitlines()
            for line in lines[:80]:
                out.append(vt + " " + line[:w - 4])
            if len(lines) > 80:
                out.append(vt + " [card truncated for display; "
                           "approval binds the full text]")
        else:
            for line in render_diff(
                    theme, detail["diff"]).splitlines():
                out.append(vt + " " + line)
    out.append(theme.paint(
        vt + " Approving covers this exact command or key only.", DIM))
    out.append(vt + " " + theme.paint("[1] yes", GREEN, BOLD)
               + "   [2] no   [3] cancel")
    out.append(theme.paint("+--" if theme.ascii else "╰─", AMBER))
    return "\n".join(out)


def render_status(theme, text):
    text = str(text)
    match = re.search(r"context\s+([0-9]+(?:\.[0-9]+)?)%", text)
    if match and not theme.ascii:
        pct = float(match.group(1))
        filled = max(0, min(10, round(pct / 10)))
        bar = "\u2588" * filled + "\u2591" * (10 - filled)
        color = GREEN if pct < 50 else AMBER if pct < 80 else RED
        text = text[:match.start()] + "context [" + bar + "] " + \
            match.group(1) + "%" + text[match.end():]
        return theme.paint("  " + text, FAINT) if not theme.enabled else \
            "  " + theme.paint(text, MUTED)
    return theme.paint("  " + text, FAINT)


def render_hint(theme, text="? for shortcuts \u00b7 /help commands"):
    return theme.paint("  " + text, FAINT)


def _compact_count(value):
    value = int(value or 0)
    if value >= 1000000:
        return "%.1fM" % (value / 1000000)
    if value >= 1000:
        return "%.1fk" % (value / 1000)
    return str(value)


def render_run_header(theme, version, model, provider, mode,
                      workspace, note=""):
    """One identity line + dim workspace, not a config dump.

    Headless references print the answer, not seven labelled
    fields the caller just typed. Facts that change behaviour
    (sandbox note) stay, dim, on their own line.
    """
    sep = " - " if theme.ascii else " \u00b7 "
    spark = "*" if theme.ascii else "\u2733"
    head = theme.paint("%s Styx" % spark, AMBER, BOLD) + theme.paint(
        "%sv%s%s%s%s%s mode" % (sep, version, sep,
                                model or provider or "not set",
                                sep, mode), MUTED)
    lines = [head, theme.paint("  %s" % workspace, FAINT)]
    if note:
        lines.append(theme.paint("  %s" % note, FAINT))
    return "\n".join(lines)


def render_final(theme, summary, files="", commands=None,
                 failures=None):
    """Answer first (markdown), then only facts that happened.

    Empty files/commands/failures print nothing: "none detected"
    rows are noise, not honesty. Failures stay loud.
    """
    lines = [render_assistant(theme, summary)] if summary else []
    facts = []
    if files and "none detected" not in str(files):
        facts.append(str(files))
    commands = [str(c) for c in (commands or []) if str(c)]
    if commands:
        shown = "; ".join(commands[:3])
        if len(commands) > 3:
            shown += " (+%d more)" % (len(commands) - 3)
        facts.append("ran: %s" % shown)
    for fact in facts:
        lines.append(theme.paint("  \u2514  " + fact[:160], FAINT)
                     if not theme.ascii else
                     theme.paint("  -> " + fact[:160], FAINT))
    for failure in (failures or []):
        lines.append(theme.paint(
            "  %s %s" % ("x" if theme.ascii else "\u2717",
                         str(failure)[:160]), RED))
    return "\n".join(lines)


def render_run_footer(theme, status, tool_calls=0, usage=None,
                      cost_known=False, cost_usd=0.0,
                      session_id=""):
    """Single dim footer. Unknown cost and zero usage omitted:
    they were printed twice before and said nothing."""
    sep = " - " if theme.ascii else " \u00b7 "
    done = status == "finished"
    mark = ("ok" if done else "stopped") if theme.ascii else \
        ("\u2713 done" if done else "\u2717 " + str(status))
    parts = [mark]
    if tool_calls:
        parts.append("%d tool%s" % (tool_calls,
                                    "" if tool_calls == 1 else "s"))
    total = int((usage or {}).get("total_tokens", 0) or 0)
    if total:
        parts.append("%s tokens" % _compact_count(total))
    if cost_known:
        parts.append("$%.4f" % float(cost_usd or 0.0))
    if session_id:
        parts.append("session %s" % str(session_id)[:12])
    rule = ("-" if theme.ascii else "\u2500") * 24
    return theme.paint(rule, FAINT) + "\n" + theme.paint(
        sep.join(parts), GREEN if done else RED)


def render_slash(theme, rows, selected=None):
    out = []
    for index, (name, desc) in enumerate(rows):
        marker = "\u25b8 " if selected == index else "  "
        label = "%s%-16s" % (marker, name)
        if selected == index and theme.enabled:
            out.append(theme.paint(label, AMBER, BOLD)
                       + theme.paint(desc, TEXT))
        else:
            out.append(theme.paint(label, TEXT)
                       + theme.paint(desc, MUTED))
    return "\n".join(out)


class Spinner:
    """Working indicator for the line REPL; TTY only, clears itself."""

    FRAMES = "\u2736\u2738\u2739\u273a\u2739\u2738"

    def __init__(self, theme, stream=None, label="Thinking"):
        self.theme = theme
        self.stream = stream or sys.stdout
        self.label = label
        self._stop = threading.Event()
        self._thread = None
        self._started = None

    def start(self):
        if not self.theme.enabled or self._thread is not None:
            return self
        self._started = time.monotonic()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self):
        tick = 0
        while not self._stop.wait(0.12):
            frame = self.FRAMES[tick % len(self.FRAMES)]
            tick += 1
            elapsed = int(time.monotonic() - self._started)
            text = "\r%s %s\u2026 (%ds \u00b7 ctrl+c to interrupt)" % (
                frame, self.label, elapsed)
            try:
                self.stream.write(self.theme.paint(text, AMBER))
                self.stream.flush()
            except Exception:
                return

    def stop(self):
        if self._thread is None:
            return
        self._stop.set()
        self._thread.join(timeout=1)
        self._thread = None
        try:
            self.stream.write("\r" + " " * 48 + "\r")
            self.stream.flush()
        except Exception:
            pass


class StreamPrinter:
    """Streaming assistant deltas, markdown rendered per complete line."""

    def __init__(self, theme, stream=None, spinner=None):
        self.theme = theme
        self.stream = stream or sys.stdout
        self.spinner = spinner
        self.started = False
        self.any = False
        self._buffer = ""
        self._renderer = MarkdownRenderer(theme)
        self._first = True

    def _emit_line(self, line):
        rendered = self._renderer.feed(line)
        if self._first:
            self.stream.write(
                "\n" + self.theme.paint(
                    "* " if self.theme.ascii else "\u25cf ", TEXT)
                + rendered + "\n")
            self._first = False
        else:
            self.stream.write(("  " + rendered if rendered else "") + "\n")
        self.stream.flush()

    def delta(self, text):
        if not text:
            return
        if self.spinner is not None:
            self.spinner.stop()
        self.started = True
        self.any = True
        self._buffer += str(text)
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._emit_line(line)

    def finish(self):
        if self._buffer:
            self._emit_line(self._buffer)
            self._buffer = ""
        self.started = False
        self._first = True
        self._renderer = MarkdownRenderer(self.theme)


def _result_summary(entry):
    if entry.get("summary"):
        return str(entry["summary"])[:110]
    if not entry.get("ok", True):
        return str(entry.get("error") or "failed")[:110]
    content = str(entry.get("content") or "").strip()
    if content:
        # Tool results arrive as a JSON envelope; never dump raw
        # hashes/JSON into the transcript (looks delta, Stage 25).
        try:
            import json as _json

            parsed = _json.loads(content)
        except Exception:
            parsed = None
        if isinstance(parsed, dict) and "ok" in parsed:
            data = parsed.get("data") or {}
            if isinstance(data, dict):
                for key in ("summary", "path", "file", "status"):
                    if data.get(key):
                        return str(data[key])[:110]
            return "done" if parsed.get("ok") else str(
                parsed.get("error") or "failed")[:110]
        first = content.splitlines()[0].strip()
        return first[:110]
    return ""


def make_event_printer(theme, stream=None, spinner=None):
    """Tool cards from runtime events; deltas handled separately."""
    out = stream or sys.stdout
    started = {}

    def on_event(entry):
        kind = entry.get("type")
        if kind == "tool_call":
            if spinner is not None:
                spinner.stop()
            started[entry.get("tool_call_id") or entry.get("name")] = \
                time.monotonic()
            out.write("\n" + render_tool_card(
                theme, entry.get("name", "tool"), entry.get("args")) + "\n")
            out.flush()
        elif kind == "tool_result":
            key = entry.get("tool_call_id") or entry.get("name")
            begin = started.pop(key, None)
            elapsed = (time.monotonic() - begin) if begin else None
            out.write(render_tool_card(
                theme, entry.get("name", "tool"),
                ok=bool(entry.get("ok")),
                summary=_result_summary(entry), elapsed=elapsed) + "\n")
            out.flush()
        elif kind == "provider_retry":
            if spinner is not None:
                spinner.stop()
            out.write("\n" + render_status(
                theme,
                "provider connection dropped; retrying in %.1fs "
                "(attempt %s/%s)" % (
                    float(entry.get("delay_seconds") or 0),
                    entry.get("attempt", "?"),
                    entry.get("max_attempts", "?"))) + "\n")
            out.flush()
        elif kind == "checkpoint_created":
            out.write(render_status(
                theme, "checkpoint %s" % str(
                    entry.get("checkpoint_id") or entry.get("id", ""))[:12]) + "\n")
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


# ---------------------------------------------------------------------------
# Full-screen TUI
# ---------------------------------------------------------------------------

_ANSI_RE = re.compile(r"\033\[[0-9;?]*[ -/]*[@-~]|\033\][^\007]*\007|\001|\002")


def strip_ansi(text):
    return _ANSI_RE.sub("", str(text))


def fullscreen_unavailable_reason(platform=None, environ=None,
                                  stdin=None, stdout=None,
                                  curses_module="auto"):
    """Why full-screen cannot start, or "" when it can.

    Windows has no stdlib curses, so it always falls back to the
    line REPL; the same applies to pipes, TERM=dumb, and STYX_TUI=0.
    NO_COLOR does not block full-screen: it renders monochrome.
    """
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    if platform.startswith("win"):
        return "full-screen TUI needs curses, unavailable on Windows"
    if str(environ.get("STYX_TUI", "")).strip() == "0":
        return "STYX_TUI=0 disables the full-screen TUI"
    if environ.get("TERM", "") == "dumb":
        return "TERM=dumb cannot do full-screen"
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    if not getattr(stdin, "isatty", lambda: False)():
        return "stdin is not a TTY"
    if not getattr(stdout, "isatty", lambda: False)():
        return "stdout is not a TTY"
    if curses_module == "auto":
        try:
            import curses  # noqa: F401
        except ImportError:
            return "curses module unavailable"
    elif curses_module is None:
        return "curses module unavailable"
    return ""


def fullscreen_available(**kwargs):
    return fullscreen_unavailable_reason(**kwargs) == ""


def char_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def display_width(text):
    return sum(char_width(char) for char in str(text))


def truncate_display(text, width):
    """Clip text to a display width, marking the cut with an ellipsis."""
    text = str(text)
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    out, used = [], 0
    for char in text:
        step = char_width(char)
        if used + step > width - 1:
            break
        out.append(char)
        used += step
    return "".join(out) + "…"


def cut_display(text, width):
    """Clip text to a display width with no marker (ghost text)."""
    if width <= 0:
        return ""
    out, used = [], 0
    for char in str(text):
        step = char_width(char)
        if used + step > width:
            break
        out.append(char)
        used += step
    return "".join(out)


def wrap_display(text, width):
    """Word-wrap one logical line to display width; never drops text.

    Leading indent is kept on the first row and mirrored (capped) on
    continuation rows so code and diffs stay readable.
    """
    text = str(text).expandtabs(4)
    if width < 4:
        width = 4
    if display_width(text) <= width:
        return [text]
    indent = text[:len(text) - len(text.lstrip(" "))]
    hang = indent[:max(0, width // 3)]
    rows, current = [], ""
    for token in re.findall(r"\S+|\s+", text):
        if token.isspace():
            if (current or not rows) and \
                    display_width(current + token) <= width:
                current += token
            continue
        word = token
        if display_width(current + word) <= width:
            current += word
            continue
        if current.strip():
            rows.append(current.rstrip())
            current = hang
        elif current:
            # Indent alone fills the row; keep it with the word.
            pass
        # A single word longer than the row is hard-split.
        while display_width(word) > width - display_width(current):
            room = width - display_width(current)
            cut, used = 0, 0
            for char in word:
                if used + char_width(char) > room:
                    break
                used += char_width(char)
                cut += 1
            if cut == 0:
                break
            rows.append(current + word[:cut])
            word = word[cut:]
            current = hang
        current += word
    if current or not rows:
        rows.append(current)
    return rows


class PromptEditor:
    """Multiline prompt buffer with cursor, word ops, and history."""

    def __init__(self, history=None):
        self.text = ""
        self.cursor = 0
        self.history = list(history or [])
        self._history_index = None
        self._draft = ""

    def set_text(self, text, cursor=None):
        self.text = str(text)
        self.cursor = len(self.text) if cursor is None else \
            max(0, min(cursor, len(self.text)))
        self._history_index = None

    def clear(self):
        self.text = ""
        self.cursor = 0
        self._history_index = None
        self._draft = ""

    def insert(self, text):
        text = str(text).replace("\r\n", "\n").replace("\r", "\n")
        text = "".join(char for char in text
                       if char in ("\n", "\t") or ord(char) >= 32)
        if not text:
            return
        self.text = self.text[:self.cursor] + text + \
            self.text[self.cursor:]
        self.cursor += len(text)
        self._history_index = None

    def backspace(self):
        if self.cursor > 0:
            self.text = self.text[:self.cursor - 1] + \
                self.text[self.cursor:]
            self.cursor -= 1

    def delete(self):
        if self.cursor < len(self.text):
            self.text = self.text[:self.cursor] + \
                self.text[self.cursor + 1:]

    def _line_start(self, pos=None):
        pos = self.cursor if pos is None else pos
        return self.text.rfind("\n", 0, pos) + 1

    def _line_end(self, pos=None):
        pos = self.cursor if pos is None else pos
        end = self.text.find("\n", pos)
        return len(self.text) if end < 0 else end

    def cursor_row_col(self):
        start = self._line_start()
        return self.text.count("\n", 0, self.cursor), self.cursor - start

    def line_count(self):
        return self.text.count("\n") + 1

    def move_left(self):
        self.cursor = max(0, self.cursor - 1)

    def move_right(self):
        self.cursor = min(len(self.text), self.cursor + 1)

    def move_home(self):
        self.cursor = self._line_start()

    def move_end(self):
        self.cursor = self._line_end()

    def move_up(self):
        """Move a line up; False when already on the first line."""
        row, col = self.cursor_row_col()
        if row == 0:
            return False
        start = self._line_start()
        prev_end = start - 1
        prev_start = self._line_start(prev_end)
        self.cursor = min(prev_start + col, prev_end)
        return True

    def move_down(self):
        row, col = self.cursor_row_col()
        if row >= self.line_count() - 1:
            return False
        next_start = self._line_end() + 1
        self.cursor = min(next_start + col, self._line_end(next_start))
        return True

    def move_word_left(self):
        pos = self.cursor
        while pos > 0 and self.text[pos - 1].isspace():
            pos -= 1
        while pos > 0 and not self.text[pos - 1].isspace():
            pos -= 1
        self.cursor = pos

    def move_word_right(self):
        pos, end = self.cursor, len(self.text)
        while pos < end and not self.text[pos].isspace():
            pos += 1
        while pos < end and self.text[pos].isspace():
            pos += 1
        self.cursor = pos

    def kill_to_end(self):
        end = self._line_end()
        if end == self.cursor and end < len(self.text):
            end += 1  # swallow the newline, like Emacs C-k
        self.text = self.text[:self.cursor] + self.text[end:]

    def kill_to_start(self):
        start = self._line_start()
        self.text = self.text[:start] + self.text[self.cursor:]
        self.cursor = start

    def kill_word_back(self):
        start = self.cursor
        self.move_word_left()
        self.text = self.text[:self.cursor] + self.text[start:]

    def history_prev(self):
        if not self.history:
            return False
        if self._history_index is None:
            self._draft = self.text
            self._history_index = len(self.history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        else:
            return False
        self.text = self.history[self._history_index]
        self.cursor = len(self.text)
        return True

    def history_next(self):
        if self._history_index is None:
            return False
        if self._history_index < len(self.history) - 1:
            self._history_index += 1
            self.text = self.history[self._history_index]
        else:
            self._history_index = None
            self.text = self._draft
        self.cursor = len(self.text)
        return True

    def remember(self, text):
        text = str(text).strip()
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
            del self.history[:-500]


def ghost_suggestion(text, cursor, history, slash_names=()):
    """Ghost-text suffix for the composer, or "" for none.

    Pure computation; the app decides when a suggestion may show
    at all (busy/modal/dismissed suppression lives there). Only a
    single-line buffer with the cursor at the very end completes:
    mid-text or multiline ghost text would fight the cursor and
    the wrap math. Slash-command position ("/me", no space yet)
    completes from ``slash_names`` in the order given and never
    falls back to history, so the ghost cannot promise a command
    the palette does not have; anything else completes from the
    most recent single-line history entry with this exact prefix.
    The returned suffix is display-only until accepted; it is
    never part of the buffer.
    """
    text = str(text)
    if not text or cursor != len(text) or "\n" in text:
        return ""
    if text.startswith("/") and not any(
            char.isspace() for char in text):
        for name in slash_names:
            if name.startswith(text) and len(name) > len(text):
                return name[len(text):]
        return ""
    for entry in reversed(list(history or [])):
        entry = str(entry)
        if "\n" not in entry and len(entry) > len(text) and \
                entry.startswith(text):
            return entry[len(text):]
    return ""


def load_history(path):
    """History entries; multiline entries are stored with \\n escapes."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    return [line.replace("\\n", "\n") for line in lines if line.strip()][-500:]


def save_history_entries(path, entries):
    if not path:
        return False
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            for entry in entries[-500:]:
                handle.write(str(entry).replace("\n", "\\n") + "\n")
        return True
    except OSError:
        return False


@dataclass
class ScrollLine:
    text: str
    style: str = "plain"
    # Optional [(text, style), ...] covering ``text`` exactly; used
    # for pre-styled blocks (welcome banner) so the full-screen
    # scrollback keeps per-part colors instead of one flat style.
    segments: object = None


@dataclass
class Modal:
    """Blocking prompt shown inside the full-screen frame."""

    kind: str                      # "choice" or "text"
    title: str
    body: list = field(default_factory=list)
    choices: list = field(default_factory=list)   # [(key, label, value)]
    editor: PromptEditor = field(default_factory=PromptEditor)
    result: object = None
    done: bool = False


@dataclass
class Frame:
    rows: list                     # list[list[(text, style)]]
    cursor: object = None          # (y, x) or None when hidden
    width: int = 0
    height: int = 0

    def text(self):
        lines = []
        for row in self.rows:
            line = "".join(segment for segment, _style in row)
            lines.append(line.ljust(self.width)[:self.width])
        return "\n".join(lines)


class FullscreenApp:
    """Pure full-screen state: scrollback, editor, palette, modal.

    Keys arrive normalized (see ``FullscreenSession.read_key``):
    printable characters as themselves, named keys such as "enter",
    "alt-enter", "pageup", "ctrl-c". ``handle_key`` returns
    ("submit", text), ("exit",), ("modal", value), or None.
    """

    MAX_PALETTE_ROWS = 8
    MAX_EDITOR_ROWS = 8
    MAX_MODAL_ROWS = 14
    SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    # Modes that change what runs without asking get the amber chip;
    # the rest stay muted so amber keeps meaning "pay attention".
    ALERT_MODES = ("plan", "trusted", "accept-edits", "dont-ask",
                   "bypass")

    def __init__(self, slash_commands=None, title="Styx", status="",
                 history=None, max_scrollback=2000, ascii=False,
                 mode="", placeholder="Type a task, or / for commands",
                 next_prompt_suggestions=True, effort=""):
        self.slash_commands = list(slash_commands or [])
        self.title = title
        self.status = status
        self.mode = str(mode or "")
        self.placeholder = str(placeholder or "")
        self.max_scrollback = max_scrollback
        self.ascii = ascii
        self.scrollback = []
        self.editor = PromptEditor(history)
        self.palette_selected = 0
        self._palette_query = None
        self._palette_dismissed = None
        # Ghost text: Esc dismisses the suggestion for the exact
        # buffer text it was shown on; any edit changes the text
        # and the suggestion recomputes from the new prefix.
        self._ghost_dismissed = None
        # Next-prompt ghost (Stage 43): a predicted prompt shown
        # dim in the empty composer after a finished turn. It is
        # not buffer text and never submits itself; Tab/Right
        # accepts it, Esc dismisses this one suggestion (a flag,
        # not the buffer-keyed _ghost_dismissed, so the next
        # turn's suggestion still shows), and any edit that makes
        # the buffer non-empty clears it for good, so deleting
        # back to empty cannot resurrect a stale ghost. The
        # generation stamps each suggestion so a slow model
        # prediction can only replace the local heuristic it was
        # started for, never a newer turn's ghost.
        self._next_prompt = ""
        self._next_prompt_dismissed = False
        self._next_prompt_generation = 0
        self.next_prompt_suggestions = bool(next_prompt_suggestions)
        self.scroll_offset = 0     # wrapped rows above the bottom
        self.busy = False
        self.busy_since = None     # time.monotonic() at turn start
        self.busy_tokens = None    # cumulative tokens, when known
        # Mid-turn steering: while busy the composer stays live;
        # Enter queues the text through on_steer (CLI wires it to
        # runtime.steer), Esc/Ctrl-C call on_interrupt (wired to
        # runtime.cancel). queued_count is what the status row
        # shows; the session ticker re-syncs it from the runtime.
        self.queued_count = 0
        self.on_steer = None
        self.on_interrupt = None
        # Reasoning effort (Stage 54): "" is auto. Shift+Up/Down
        # steps auto -> low -> ... -> max, clamped at both ends,
        # idle or busy; on_effort(level) retunes config/provider
        # and refreshes the status row. /effort is the reliable
        # path on terminals that collapse Shift+Up into Up.
        from styx_harness.config import normalize_effort

        self.effort = normalize_effort(effort) or ""
        self.on_effort = None
        self.tick = 0
        self.modal = None
        self._open_line = None     # index of a streaming partial line
        self._wrap_width = None
        self._wrapped = []         # [(segments, line_index)]
        self._wrap_dirty_from = 0
        self._layout = {}
        self._lock = threading.RLock()

    # -- scrollback ---------------------------------------------------
    def append_line(self, text="", style="plain"):
        with self._lock:
            self._open_line = None
            for part in strip_ansi(text).split("\n"):
                self.scrollback.append(ScrollLine(part, style))
            self._trim_scrollback()
            self._wrap_dirty_from = min(
                self._wrap_dirty_from, len(self.scrollback) - 1)

    def append_block(self, text, style="plain"):
        self.append_line(str(text).rstrip("\n"), style)

    def append_styled(self, rows):
        """Append pre-styled segment rows ([[(text, style), ...]])."""
        with self._lock:
            self._open_line = None
            for row in rows:
                segments = [(str(text), str(style))
                            for text, style in row]
                text = "".join(part for part, _style in segments)
                style = segments[0][1] if segments else "plain"
                self.scrollback.append(
                    ScrollLine(text, style, segments))
            self._trim_scrollback()
            self._wrap_dirty_from = min(
                self._wrap_dirty_from,
                max(0, len(self.scrollback) - len(rows)))

    def append_text(self, text, style="plain"):
        """Streaming append; a trailing partial line stays open."""
        if not text:
            return
        with self._lock:
            chunks = strip_ansi(text).split("\n")
            for index, chunk in enumerate(chunks):
                if index > 0:
                    self._open_line = None
                if self._open_line is not None and \
                        self.scrollback[self._open_line].style == style:
                    line = self.scrollback[self._open_line]
                    line.text += chunk
                    self._wrap_dirty_from = min(
                        self._wrap_dirty_from, self._open_line)
                else:
                    self.scrollback.append(ScrollLine(chunk, style))
                    self._open_line = len(self.scrollback) - 1
                    self._wrap_dirty_from = min(
                        self._wrap_dirty_from, self._open_line)
            if str(text).endswith("\n"):
                self._open_line = None
            self._trim_scrollback()

    def _trim_scrollback(self):
        overflow = len(self.scrollback) - self.max_scrollback
        if overflow > 0:
            del self.scrollback[:overflow]
            if self._open_line is not None:
                self._open_line -= overflow
                if self._open_line < 0:
                    self._open_line = None
            self._wrap_dirty_from = 0

    def clear_scrollback(self):
        with self._lock:
            self.scrollback = []
            self._open_line = None
            self.scroll_offset = 0
            self._wrapped = []
            self._wrap_dirty_from = 0

    def set_status(self, status):
        self.status = str(status)

    def set_mode(self, mode):
        self.mode = str(mode or "")

    def set_busy(self, busy, tokens=None):
        busy = bool(busy)
        if busy and not self.busy:
            self.busy_since = time.monotonic()
        if not busy:
            self.busy_since = None
            self.busy_tokens = None
            self.queued_count = 0
        elif tokens is not None:
            self.busy_tokens = int(tokens)
        self.busy = busy

    def set_queued_count(self, count):
        self.queued_count = max(0, int(count or 0))

    # -- slash palette --------------------------------------------------
    def palette_query(self):
        text = self.editor.text
        if text.startswith("/") and not any(
                char.isspace() for char in text):
            return text
        return None

    def palette_matches(self):
        if self.busy:
            # No palette mid-turn: a slash line typed while busy
            # is queued as a plain-text steer, never executed
            # mid-turn, so completing it would promise otherwise.
            return []
        query = self.palette_query()
        if query is None or query == self._palette_dismissed:
            return []
        prefix = [(name, desc) for name, desc in self.slash_commands
                  if name.startswith(query)]
        contains = [(name, desc) for name, desc in self.slash_commands
                    if query[1:] and query[1:] in name
                    and not name.startswith(query)]
        return prefix + contains

    def _sync_palette(self):
        query = self.palette_query()
        if query != self._palette_query:
            self._palette_query = query
            self.palette_selected = 0
            if query != self._palette_dismissed:
                self._palette_dismissed = None
        matches = self.palette_matches()
        if matches:
            self.palette_selected = max(
                0, min(self.palette_selected, len(matches) - 1))

    def palette_visible(self):
        self._sync_palette()
        return bool(self.palette_matches())

    def _complete_palette(self, add_space=True):
        matches = self.palette_matches()
        if not matches:
            return False
        name = matches[self.palette_selected][0]
        self.editor.set_text(name + (" " if add_space else ""))
        self._palette_dismissed = None
        return True

    # -- next-prompt ghost ------------------------------------------------
    def set_next_prompt(self, text):
        """Show ``text`` as the empty composer's ghost suggestion.

        Returns the generation stamp for this suggestion; a model
        prediction started now passes it to apply_next_prompt so
        a late result cannot overwrite a newer suggestion.
        """
        from styx_harness.suggest import sanitize_suggestion

        with self._lock:
            self._next_prompt_generation += 1
            self._next_prompt = sanitize_suggestion(text) \
                if self.next_prompt_suggestions else ""
            self._next_prompt_dismissed = False
            return self._next_prompt_generation

    def apply_next_prompt(self, text, generation):
        """Replace the current ghost with a model prediction.

        Applies only while ``generation`` is still current, the
        composer is still empty and idle, and the user has not
        dismissed the suggestion it would replace. Returns True
        when applied. Safe to call from a worker thread: the
        checks and the swap happen under the app lock, the same
        lock key handling and rendering take.
        """
        from styx_harness.suggest import sanitize_suggestion

        with self._lock:
            if not self.next_prompt_suggestions \
                    or generation != self._next_prompt_generation \
                    or self._next_prompt_dismissed \
                    or self.editor.text or self.busy \
                    or self.modal is not None \
                    or self.editor._history_index is not None:
                return False
            cleaned = sanitize_suggestion(text)
            if not cleaned:
                return False
            self._next_prompt = cleaned
            return True

    def clear_next_prompt(self):
        with self._lock:
            self._next_prompt = ""
            self._next_prompt_dismissed = False
            self._next_prompt_generation += 1

    def _next_prompt_showing(self):
        return bool(self._next_prompt) \
            and not self._next_prompt_dismissed \
            and not self.editor.text

    # -- ghost-text autocomplete -----------------------------------------
    def ghost_text(self):
        """Dim completion suffix to render after the real text.

        Composition with the palette: while the palette is the
        active surface the ghost mirrors its highlighted row, so
        the inline preview and the menu can never disagree (a
        substring-only highlight shows no ghost); once the palette
        is dismissed the ghost goes with it. Outside slash-command
        position the ghost completes from prompt history (the
        persisted entries the editor was seeded with, plus this
        session's). Suppressed while busy (steering text is queued
        verbatim; no completion promises mid-turn), while a modal
        owns the keys, and while browsing history with Up/Down.
        """
        if self.modal is not None or self.busy:
            return ""
        editor = self.editor
        if editor._history_index is not None:
            return ""
        if not editor.text:
            # Empty composer: the predicted next prompt, when one
            # is set and not dismissed. Prefix completion has
            # nothing to complete here.
            return self._next_prompt \
                if self._next_prompt_showing() else ""
        if editor.text == self._ghost_dismissed:
            return ""
        if self.palette_visible():
            matches = self.palette_matches()
            selected = matches[self.palette_selected][0]
            return ghost_suggestion(
                editor.text, editor.cursor, [], [selected])
        if self.palette_query() is not None:
            return ""
        return ghost_suggestion(
            editor.text, editor.cursor, editor.history)

    def _accept_ghost(self):
        ghost = self.ghost_text()
        if not ghost:
            return False
        self.editor.insert(ghost)
        self._sync_palette()
        return True

    # -- modal ------------------------------------------------------------
    def open_modal(self, modal):
        self.modal = modal
        return modal

    def close_modal(self):
        modal, self.modal = self.modal, None
        return modal

    # -- key handling -----------------------------------------------------
    def handle_paste(self, text):
        with self._lock:
            before = self.editor.text
            result = self._handle_paste(text)
            if before or self.editor.text:
                self.clear_next_prompt()
            return result

    def _handle_paste(self, text):
        if self.modal is not None:
            if self.modal.kind == "text":
                self.modal.editor.insert(
                    str(text).replace("\n", " "))
            return None
        self.editor.insert(text)
        self._sync_palette()
        return None

    def handle_key(self, key):
        # The busy-reader thread calls this while the ticker
        # renders; serialize against render_frame.
        with self._lock:
            before = self.editor.text
            result = self._handle_key(key)
            if before or self.editor.text:
                # Any keystroke that touches a non-empty buffer
                # (typing, accepting the ghost, history browsing,
                # deleting back to empty) retires the next-prompt
                # ghost: it was predicted for the empty composer
                # after the last turn, and must not resurrect.
                # Keys on an empty buffer that leave it empty
                # (Esc dismiss, Enter, scrolling) keep it.
                self.clear_next_prompt()
            return result

    def _handle_key(self, key):
        if self.modal is not None:
            return self._handle_modal_key(key)
        if self.busy:
            # Mid-turn steering keys. Everything else (typing,
            # cursor, kills, scroll) falls through to the normal
            # editor handling below, so the composer stays fully
            # editable while a turn runs.
            if key == "enter":
                return self._queue_steer()
            if key in ("esc", "ctrl-c"):
                return self._interrupt()
            if key == "ctrl-d":
                # Never exit mid-turn; delete-char only.
                self.editor.delete()
                return None
        if key in ("shift-up", "shift-down"):
            # Effort stepping never disturbs the palette, the
            # editor, or history browsing.
            return self._step_effort(
                1 if key == "shift-up" else -1)
        self._sync_palette()
        palette = self.palette_matches()
        editor = self.editor
        if key == "ctrl-d":
            if not editor.text:
                return ("exit",)
            editor.delete()
        elif key == "ctrl-c":
            if palette:
                self._palette_dismissed = self.palette_query()
            elif editor.text:
                editor.clear()
            else:
                self.append_line(
                    "Ctrl-D or /exit leaves; Ctrl-L clears scrollback",
                    "status")
        elif key == "ctrl-l":
            self.clear_scrollback()
        elif key == "esc":
            if palette:
                # The ghost mirrors the palette, so dismissing
                # the palette dismisses the ghost with it.
                self._palette_dismissed = self.palette_query()
            elif self._next_prompt_showing() and self.ghost_text():
                # Dismiss this suggestion only; the next turn's
                # set_next_prompt resets the flag.
                self._next_prompt_dismissed = True
            elif self.ghost_text():
                self._ghost_dismissed = editor.text
            else:
                editor.clear()
        elif key in ("enter",):
            if palette and \
                    palette[self.palette_selected][0] != editor.text:
                # First Enter accepts the highlighted command into
                # the editor; a second Enter runs it. No surprises.
                self._complete_palette(add_space=False)
                return None
            return self._submit()
        elif key in ("alt-enter", "ctrl-j"):
            editor.insert("\n")
        elif key == "tab":
            if palette:
                self._complete_palette()
            elif not self._accept_ghost():
                editor.insert("    ")
        elif key == "shift-tab":
            if palette:
                self.palette_selected = (
                    self.palette_selected - 1) % len(palette)
        elif key == "backspace":
            editor.backspace()
        elif key == "delete":
            editor.delete()
        elif key == "left":
            editor.move_left()
        elif key == "right":
            # At end-of-input Right accepts the ghost instead of
            # moving (there is nowhere to move to); anywhere else
            # it is the plain cursor key.
            if editor.cursor != len(editor.text) or \
                    not self._accept_ghost():
                editor.move_right()
        elif key == "ctrl-left":
            editor.move_word_left()
        elif key == "ctrl-right":
            editor.move_word_right()
        elif key == "home" or key == "ctrl-a":
            editor.move_home()
        elif key == "end" or key == "ctrl-e":
            editor.move_end()
        elif key == "ctrl-k":
            editor.kill_to_end()
        elif key == "ctrl-u":
            editor.kill_to_start()
        elif key == "ctrl-w" or key == "alt-backspace":
            editor.kill_word_back()
        elif key == "up":
            if palette:
                self.palette_selected = (
                    self.palette_selected - 1) % len(palette)
            elif not editor.move_up():
                editor.history_prev()
        elif key == "down":
            if palette:
                self.palette_selected = (
                    self.palette_selected + 1) % len(palette)
            elif not editor.move_down():
                editor.history_next()
        elif key == "pageup":
            self.scroll_by(self._layout.get("page", 10))
        elif key == "pagedown":
            self.scroll_by(-self._layout.get("page", 10))
        elif key == "ctrl-home":
            self.scroll_offset = 10 ** 9  # clamped at render
        elif key == "ctrl-end":
            self.scroll_offset = 0
        elif key == "resize":
            self._wrap_width = None
            self._wrap_dirty_from = 0
        elif len(key) == 1 and key >= " ":
            editor.insert(key)
        self._sync_palette()
        return None

    def _step_effort(self, delta):
        from styx_harness.config import EFFORT_LEVELS

        ladder = ("",) + EFFORT_LEVELS
        index = ladder.index(self.effort) \
            if self.effort in ladder else 0
        index = max(0, min(len(ladder) - 1, index + delta))
        self.effort = ladder[index]
        if self.on_effort is not None:
            try:
                self.on_effort(self.effort)
            except Exception:
                pass
        return None

    def _queue_steer(self):
        """Enter while busy: queue composer text as a steer.

        Slash commands typed while busy are queued as plain text
        steers for the model; they are not executed mid-turn.
        When the queue refuses the text (full), the composer keeps
        it so nothing the user typed is lost.
        """
        text = self.editor.text
        if not text.strip():
            return None
        accepted = True
        if self.on_steer is not None:
            try:
                accepted = bool(self.on_steer(text.strip()))
            except Exception:
                accepted = False
        if not accepted:
            self.append_line(
                "steer queue full; message kept in the composer",
                "status")
            return None
        self.editor.remember(text)
        self.editor.clear()
        self.queued_count += 1
        self.scroll_offset = 0
        for index, part in enumerate(text.strip().split("\n")):
            self.append_line(
                ("queued: " if index == 0 else "  ") + part, "queued")
        return ("steer", text.strip())

    def _interrupt(self):
        """Esc/Ctrl-C while busy: request turn cancellation.

        Composer text stays put, so a half-typed steer survives
        the interrupt and can be sent as the next prompt.
        """
        if self.on_interrupt is not None:
            try:
                self.on_interrupt()
            except Exception:
                pass
        self.append_line("interrupt requested", "status")
        return ("interrupt",)

    def _submit(self):
        text = self.editor.text
        if text.endswith("\\") and not text.endswith("\\\\") and \
                "\n" not in text:
            # Line-REPL parity: trailing backslash continues.
            self.editor.text = text[:-1] + "\n"
            self.editor.cursor = len(self.editor.text)
            return None
        self.editor.remember(text)
        self.editor.clear()
        self.scroll_offset = 0
        if text.strip():
            mark = "> " if self.ascii else "❯ "
            for index, part in enumerate(text.strip().split("\n")):
                self.append_line((mark if index == 0 else "  ") + part,
                                 "user")
        return ("submit", text)

    def _handle_modal_key(self, key):
        modal = self.modal
        if modal.kind == "choice":
            for choice_key, _label, value in modal.choices:
                if key == choice_key:
                    modal.result = value
                    modal.done = True
                    return ("modal", value)
            if key in ("ctrl-c", "esc"):
                cancel = [value for _k, _l, value in modal.choices
                          if value == "cancel"]
                modal.result = cancel[0] if cancel else False
                modal.done = True
                return ("modal", modal.result)
            if key in ("pageup", "pagedown"):
                self.scroll_by(self._layout.get("page", 10)
                               if key == "pageup"
                               else -self._layout.get("page", 10))
            return None
        editor = modal.editor
        if key == "enter":
            modal.result = editor.text
            modal.done = True
            return ("modal", modal.result)
        if key in ("ctrl-c", "esc"):
            modal.result = ""
            modal.done = True
            return ("modal", "")
        if key == "backspace":
            editor.backspace()
        elif key == "delete":
            editor.delete()
        elif key == "left":
            editor.move_left()
        elif key == "right":
            editor.move_right()
        elif key == "home" or key == "ctrl-a":
            editor.move_home()
        elif key == "end" or key == "ctrl-e":
            editor.move_end()
        elif key == "ctrl-u":
            editor.kill_to_start()
        elif key == "ctrl-w":
            editor.kill_word_back()
        elif len(key) == 1 and key >= " ":
            editor.insert(key)
        return None

    def scroll_by(self, rows):
        self.scroll_offset = max(0, self.scroll_offset + rows)

    def handle_mouse(self, y, x, button):
        """button: "wheel-up", "wheel-down", or "click"."""
        if button == "wheel-up":
            self.scroll_by(3)
            return None
        if button == "wheel-down":
            self.scroll_by(-3)
            return None
        if button != "click" or self.modal is not None:
            return None
        palette_rows = self._layout.get("palette_rows", {})
        if y in palette_rows:
            self.palette_selected = palette_rows[y]
            self._complete_palette()
            return None
        editor_rows = self._layout.get("editor_rows", {})
        if y in editor_rows:
            start, _text = editor_rows[y]
            column = max(0, x - self.EDITOR_GUTTER)
            offset, used = 0, 0
            for char in _text:
                if used + char_width(char) > column:
                    break
                used += char_width(char)
                offset += 1
            self.editor.cursor = min(
                len(self.editor.text), start + offset)
        return None

    # -- rendering --------------------------------------------------------
    def _ensure_wrapped(self, width):
        if self._wrap_width != width:
            self._wrap_width = width
            self._wrapped = []
            self._wrap_dirty_from = 0
        dirty = self._wrap_dirty_from
        if dirty is None or dirty > len(self.scrollback):
            return
        keep = [row for row in self._wrapped if row[1] < dirty]
        self._wrapped = keep
        for index in range(dirty, len(self.scrollback)):
            line = self.scrollback[index]
            if line.segments and \
                    display_width(line.text) <= width:
                # Pre-styled row that fits: keep its colors. Wider
                # than the terminal it wraps flat in its base style.
                self._wrapped.append((list(line.segments), index))
                continue
            for part in wrap_display(line.text, width):
                self._wrapped.append(([(part, line.style)], index))
        self._wrap_dirty_from = len(self.scrollback)

    # Composer box geometry: "│ ❯ " on the left (border, space,
    # prompt mark, space), " │" on the right.
    EDITOR_GUTTER = 4
    EDITOR_RIGHT = 2

    def _editor_visual(self, width):
        """(rows, cursor_row, cursor_col); rows are (start, text)."""
        gutter = self.EDITOR_GUTTER
        avail = max(4, width - gutter - self.EDITOR_RIGHT)
        rows = []
        cursor_row = cursor_col = 0
        pos = 0
        for logical in self.editor.text.split("\n"):
            # Hard chunks (not word wrap) so cursor math and mouse
            # clicks map exactly onto buffer offsets.
            if display_width(logical) > avail:
                chunks, rest, start = [], logical, pos
                while display_width(rest) > avail:
                    cut, used = 0, 0
                    for char in rest:
                        if used + char_width(char) > avail:
                            break
                        used += char_width(char)
                        cut += 1
                    chunks.append((start, rest[:cut]))
                    rest = rest[cut:]
                    start += cut
                chunks.append((start, rest))
            else:
                chunks = [(pos, logical)]
            for start, chunk in chunks:
                if start <= self.editor.cursor <= start + len(chunk):
                    cursor_row = len(rows)
                    cursor_col = gutter + display_width(
                        chunk[:self.editor.cursor - start])
                rows.append((start, chunk))
            pos += len(logical) + 1
        return rows, cursor_row, cursor_col

    def render_frame(self, width, height):
        width = max(10, int(width))
        height = max(4, int(height))
        with self._lock:
            return self._render_frame(width, height)

    def _box_rules(self, width):
        """(top_row, bottom_row) segment rows for the composer box.

        The bottom rule carries the permission-mode chip on the
        right, amber only for modes that change what runs without
        asking, so the mode is visible where the user types.
        """
        if self.ascii:
            tl, tr, bl, br, hz = "+", "+", "+", "+", "-"
        else:
            tl, tr, bl, br, hz = "╭", "╮", "╰", "╯", "─"
        top = [(tl + hz * (width - 2) + tr, "border")]
        chip = " %s mode " % self.mode if self.mode else ""
        if chip and display_width(chip) + 4 <= width:
            style = "mode_alert" if self.mode in self.ALERT_MODES \
                else "mode"
            fill = width - 2 - display_width(chip) - 1
            bottom = [(bl + hz * fill, "border"), (chip, style),
                      (hz + br, "border")]
        else:
            bottom = [(bl + hz * (width - 2) + br, "border")]
        return top, bottom

    def _boxed(self, row, width):
        """Wrap one content row in composer side borders."""
        vt = "|" if self.ascii else "│"
        used = sum(display_width(text) for text, _style in row)
        pad = max(0, width - 4 - used)
        return [(vt + " ", "border")] + list(row) + \
            [(" " * pad, "plain"), (" " + vt, "border")]

    def _render_frame(self, width, height):
        # Grammar (Claude Code / Hermes class): scrollback, slash
        # palette attached to the composer, boxed composer with
        # placeholder and mode chip, one status row. No permanent
        # header: identity lives in the welcome banner and the
        # terminal title, hints live in the status row, once.
        self._sync_palette()
        if width < 40 or height < 8:
            message = "Terminal too small for Styx full-screen " \
                      "(need 40x8); resize, or Ctrl-D to exit"
            rows = [[(truncate_display(message, width), "error")]]
            rows += [[] for _ in range(height - 1)]
            self._layout = {"page": 1}
            return Frame(rows[:height], None, width, height)

        palette_rows = []
        editor_rows, editor_cursor = [], None
        modal_rows, modal_cursor = [], None
        if self.modal is not None:
            inner, modal_cursor = self._modal_visual(width - 4)
            modal_rows = [self._boxed(row, width) for row in inner]
        else:
            matches = self.palette_matches()
            if matches:
                start = max(0, min(
                    self.palette_selected - self.MAX_PALETTE_ROWS // 2,
                    len(matches) - self.MAX_PALETTE_ROWS))
                visible = matches[start:start + self.MAX_PALETTE_ROWS]
                for offset, (name, desc) in enumerate(visible):
                    index = start + offset
                    marker = "▸" if not self.ascii else ">"
                    # Indented to sit inside the composer's left
                    # border line, attached to its top rule.
                    label = "  %s %-14s %s" % (
                        marker if index == self.palette_selected
                        else " ", name, desc)
                    label = label + " " * max(
                        0, width - display_width(label))
                    style = "palette_selected" \
                        if index == self.palette_selected else "palette"
                    palette_rows.append((index, [(truncate_display(
                        label, width), style)]))
            visual, cursor_row, cursor_col = self._editor_visual(width)
            view_start = 0
            if len(visual) > self.MAX_EDITOR_ROWS:
                view_start = max(0, min(
                    cursor_row - self.MAX_EDITOR_ROWS + 1,
                    len(visual) - self.MAX_EDITOR_ROWS))
            shown = visual[view_start:view_start + self.MAX_EDITOR_ROWS]
            ghost = self.ghost_text()
            mark = "> " if self.ascii else "❯ "
            for offset, (start, chunk) in enumerate(shown):
                gutter = mark if view_start + offset == 0 else "  "
                placeholder = ("Type to queue a message for the "
                               "next turn" if self.busy
                               else self.placeholder)
                if not self.editor.text and offset == 0 and ghost:
                    # Predicted next prompt in the empty composer,
                    # dim like completion ghost text, cut at the
                    # box edge; the cursor stays at its first cell
                    # (computed from the empty buffer alone).
                    content = [(gutter, "prompt"),
                               (cut_display(
                                   ghost,
                                   width - self.EDITOR_GUTTER
                                   - self.EDITOR_RIGHT),
                                "ghost")]
                elif not self.editor.text and offset == 0 and \
                        placeholder:
                    content = [(gutter, "prompt"),
                               (truncate_display(
                                   placeholder,
                                   width - self.EDITOR_GUTTER
                                   - self.EDITOR_RIGHT),
                                "placeholder")]
                else:
                    content = [(gutter, "prompt"), (chunk, "editor")]
                    if ghost and \
                            start + len(chunk) == len(self.editor.text):
                        # Ghost rides on the last visual row only,
                        # cut at the box edge: it never wraps, never
                        # shifts the real text, and the cursor stays
                        # after the real text (editor_cursor above
                        # is computed from the buffer alone).
                        room = width - self.EDITOR_GUTTER \
                            - self.EDITOR_RIGHT \
                            - display_width(chunk)
                        shown_ghost = cut_display(ghost, room)
                        if shown_ghost:
                            content.append((shown_ghost, "ghost"))
                editor_rows.append((start, chunk,
                                    self._boxed(content, width)))
            editor_cursor = (cursor_row - view_start, cursor_col)

        top_rule, bottom_rule = self._box_rules(width)
        if self.modal is not None:
            box_rows = [top_rule] + modal_rows + [bottom_rule]
        else:
            box_rows = [top_rule] + \
                [row for _s, _c, row in editor_rows] + [bottom_rule]
        fixed = len(palette_rows) + len(box_rows) + 1
        scroll_height = max(1, height - fixed)
        self._ensure_wrapped(width)
        total = len(self._wrapped)
        self.scroll_offset = max(
            0, min(self.scroll_offset, max(0, total - scroll_height)))
        end = total - self.scroll_offset
        start = max(0, end - scroll_height)
        visible = self._wrapped[start:end]
        rows = [list(segments) for segments, _i in visible]
        rows += [[] for _ in range(scroll_height - len(visible))]
        layout = {"page": max(1, scroll_height - 1),
                  "palette_rows": {}, "editor_rows": {}}
        for offset, (index, row) in enumerate(palette_rows):
            layout["palette_rows"][scroll_height + offset] = index
            rows.append(row)
        rows += box_rows
        cursor = None
        if self.modal is not None:
            if modal_cursor is not None:
                cursor = (scroll_height + 1 + modal_cursor[0],
                          modal_cursor[1] + 2)
        else:
            editor_y = scroll_height + len(palette_rows) + 1
            for offset, (start_pos, chunk, _row) in \
                    enumerate(editor_rows):
                layout["editor_rows"][editor_y + offset] = \
                    (start_pos, chunk)
            cursor = (editor_y + editor_cursor[0],
                      min(width - 1, editor_cursor[1]))
        rows.append(self._status_segments(width))
        rows = rows[:height]
        while len(rows) < height:
            rows.append([])
        self._layout = layout
        return Frame(rows, cursor, width, height)

    @staticmethod
    def _elapsed_text(seconds):
        seconds = max(0, int(seconds))
        if seconds < 60:
            return "%ds" % seconds
        return "%dm %02ds" % (seconds // 60, seconds % 60)

    def _status_segments(self, width):
        """One status row: state left, single hint right.

        Idle: session status (model, mode, context, cost, tokens)
        left, "? for shortcuts" right. Busy: spinner, elapsed, and
        the interrupt key left; session status right, truncated to
        fit. Scroll and modal notes replace the hint.
        """
        sep = " - " if self.ascii else " · "
        if self.scroll_offset:
            right = "scrolled +%d rows%sPgDn follows" % (
                self.scroll_offset, sep)
        elif self.modal is not None:
            right = "modal prompt"
        elif self.busy:
            right = self.status or ""
        else:
            right = "? for shortcuts"
        if self.busy:
            spinner = self.SPINNER[self.tick % len(self.SPINNER)] \
                if not self.ascii else "*"
            elapsed = self._elapsed_text(
                time.monotonic() - self.busy_since) \
                if self.busy_since is not None else "0s"
            left = [(spinner + " ", "spinner"),
                    ("working%s%s%sctrl+c to interrupt"
                     % (sep, elapsed, sep), "statusbar")]
            if self.busy_tokens:
                left.append(("%s{:,} tok".format(self.busy_tokens)
                             % sep, "statusbar"))
            if self.queued_count:
                left.append(("%s%d queued" % (sep, self.queued_count),
                             "statusbar"))
        else:
            left = [(self.status or "ready", "statusbar")]
        left_width = sum(display_width(text) for text, _s in left)
        if right and left_width + 3 + display_width(right) > width:
            room = width - left_width - 3
            right = truncate_display(right, room) if room >= 8 else ""
        if not right:
            text = "".join(part for part, _s in left)
            if display_width(text) > width:
                return [(truncate_display(text, width), "statusbar")]
            return left
        gap = width - left_width - display_width(right)
        return left + [(" " * gap, "plain"), (right, "hint")]

    def _modal_visual(self, width):
        modal = self.modal
        rows = [[(truncate_display(modal.title, width), "modal_title")]]
        body = []
        for line in modal.body:
            body.extend(wrap_display(line, width - 2))
        room = self.MAX_MODAL_ROWS - 2
        if len(body) > room:
            body = body[:room - 1] + [
                "… (%d more lines in scrollback after answering)"
                % (len(body) - room + 1)]
        rows += [[("  " + line, "modal")] for line in body]
        cursor = None
        if modal.kind == "choice":
            seen, unique = set(), []
            for key, label, value in modal.choices:
                if repr(value) not in seen:
                    seen.add(repr(value))
                    unique.append((key, label))
            labels = "   ".join("[%s] %s" % (key, label)
                                 for key, label in unique)
            rows.append([(truncate_display(labels, width), "modal_choice")])
        else:
            text = modal.editor.text
            # Window the input so the cursor stays inside the box
            # on long answers instead of pushing the border out.
            room = max(4, width - 2)
            shown, shown_cursor = text, modal.editor.cursor
            if display_width(text) > room:
                start = max(0, modal.editor.cursor - room + 1)
                shown = text[start:start + room]
                shown_cursor = modal.editor.cursor - start
            rows.append([("❯ " if not self.ascii else "> ", "prompt"),
                         (shown, "editor")])
            cursor = (len(rows) - 1,
                      2 + display_width(shown[:shown_cursor]))
        return rows, cursor

    def frame_text(self, width=100, height=32):
        return self.render_frame(width, height).text()


def parse_escape_sequence(sequence):
    """Normalize the bytes after ESC into a key name.

    Returns "paste-start" for bracketed paste, "esc" for a bare
    Escape, "alt-enter"/"alt-backspace"/"alt-<char>", or a named
    key for CSI sequences curses did not already translate.
    """
    if not sequence:
        return "esc"
    if sequence == "[200~":
        return "paste-start"
    if sequence == "[201~":
        return "paste-end"
    csi = {
        "[A": "up", "[B": "down", "[C": "right", "[D": "left",
        "[H": "home", "[F": "end", "[Z": "shift-tab",
        "[5~": "pageup", "[6~": "pagedown", "[3~": "delete",
        "[1;5C": "ctrl-right", "[1;5D": "ctrl-left",
        "[1;2A": "shift-up", "[1;2B": "shift-down",
        "[1;5H": "ctrl-home", "[1;5F": "ctrl-end",
        "[5C": "ctrl-right", "[5D": "ctrl-left",
        "OA": "up", "OB": "down", "OC": "right", "OD": "left",
        "OH": "home", "OF": "end",
    }
    if sequence in csi:
        return csi[sequence]
    if len(sequence) == 1:
        char = sequence
        if char in ("\r", "\n"):
            return "alt-enter"
        if char in ("\x7f", "\x08"):
            return "alt-backspace"
        if char == "\x1b":
            return "esc"
        return "alt-" + char.lower()
    return "unknown"


class _ScrollbackWriter:
    """File-like sink: print()/streaming land in the scrollback."""

    encoding = "utf-8"

    def __init__(self, session, style="plain"):
        self.session = session
        self.style = style

    def write(self, text):
        if text:
            self.session.app.append_text(str(text), self.style)
            self.session.app.tick += 1
            self.session.draw()
        return len(str(text))

    def flush(self):
        pass

    def isatty(self):
        return False

    def writable(self):
        return True


class FullscreenSession:
    """Curses driver around a FullscreenApp.

    ``window``/``curses_module`` are injectable for tests; in real
    use the alternate screen comes from curses initscr/endwin.
    Ctrl-C stays a signal (cbreak, not raw) so it can interrupt a
    running agent turn; in the editor it is caught and treated as
    the clear-editor key.
    """

    # Color hierarchy: amber (1/2) is brand, prompt, spinner, and
    # selection only; body text is white (3), chrome and hints are
    # dim white (4), errors red (5), selection amber on black (6),
    # user rows white on black (7).
    STYLE_PAIRS = {
        "header": 1, "prompt": 2, "user": 7, "assistant": 3,
        "tool": 3, "status": 4, "statusbar": 4, "error": 5, "palette": 4,
        "palette_selected": 6, "separator": 4, "editor": 0,
        "plain": 0, "modal": 0, "modal_title": 2,
        "modal_choice": 3, "border": 4, "placeholder": 4,
        "mode": 4, "mode_alert": 1, "hint": 4, "spinner": 1,
        "queued": 4, "ghost": 4,
        "banner_border": 4, "banner_title": 1, "banner_heading": 1,
        "banner_accent": 1, "banner_text": 3, "banner_muted": 4,
        "banner_faint": 4,
    }

    def __init__(self, app, mouse=True, window=None, curses_module=None,
                 environ=None):
        self.app = app
        self.mouse = mouse
        self.window = window
        self._curses = curses_module
        self._environ = os.environ if environ is None else environ
        self._started = False
        self._owns_window = window is None
        self._saved_stdout = None
        self._draw_lock = threading.RLock()
        self._cursor_visible = True
        self._colors = False
        self._ticker_stop = None
        self._ticker_thread = None
        # Mid-turn steering callbacks; the CLI sets on_steer to
        # runtime.steer and on_interrupt to runtime.cancel. They
        # live on the app (handle_key uses them); the session
        # properties below delegate. queued_count_fn, when set,
        # is polled by the ticker so the status row tracks the
        # runtime queue as steers are delivered.
        self.queued_count_fn = None
        self._key_timeout = -1
        self._busy_stop = None
        self._busy_thread = None
        self._reader_pause = threading.Event()
        self._reader_idle = threading.Event()
        self._reader_idle.set()

    @property
    def on_steer(self):
        return self.app.on_steer

    @on_steer.setter
    def on_steer(self, callback):
        self.app.on_steer = callback

    @property
    def on_interrupt(self):
        return self.app.on_interrupt

    @on_interrupt.setter
    def on_interrupt(self, callback):
        self.app.on_interrupt = callback

    # -- lifecycle ------------------------------------------------------
    def start(self):
        if self._started:
            return self
        if self._curses is None:
            import curses

            self._curses = curses
        curses = self._curses
        if self.window is None:
            self.window = curses.initscr()
        try:
            curses.noecho()
            curses.cbreak()
            self.window.keypad(True)
            try:
                curses.curs_set(1)
            except Exception:
                pass
            self._cursor_visible = True
            if not self._environ.get("NO_COLOR"):
                try:
                    curses.start_color()
                    curses.use_default_colors()
                    pairs = [
                        (1, curses.COLOR_YELLOW, -1),
                        (2, curses.COLOR_YELLOW, -1),
                        (3, curses.COLOR_WHITE, -1),
                        (4, curses.COLOR_WHITE, -1),
                        (5, curses.COLOR_RED, -1),
                        (6, curses.COLOR_YELLOW, curses.COLOR_BLACK),
                        (7, curses.COLOR_WHITE, curses.COLOR_BLACK),
                    ]
                    for number, fg, bg in pairs:
                        curses.init_pair(number, fg, bg)
                    self._colors = True
                except Exception:
                    self._colors = False
            if self.mouse:
                try:
                    curses.mousemask(curses.ALL_MOUSE_EVENTS)
                except Exception:
                    self.mouse = False
            self._write_tty("\033[?2004h")  # bracketed paste on
            if self._owns_window and self.app.title:
                # Identity lives in the terminal title, not a
                # permanent header row inside the frame.
                try:
                    os.write(1, ("\033]0;%s\007" % self.app.title)
                             .encode("utf-8", "replace"))
                except OSError:
                    pass
        except Exception:
            self.close()
            raise
        self._started = True
        self.draw()
        return self

    def close(self):
        if self._saved_stdout is not None:
            if sys.stdout is not self._saved_stdout:
                sys.stdout = self._saved_stdout
            self._saved_stdout = None
        if not self._started and self.window is None:
            return
        self._started = False
        self._stop_busy_reader()
        self._stop_ticker()
        curses = self._curses
        if curses is None:
            return
        self._write_tty("\033[?2004l")
        try:
            if self.mouse:
                curses.mousemask(0)
        except Exception:
            pass
        try:
            if self.window is not None:
                self.window.keypad(False)
            try:
                curses.curs_set(1)
            except Exception:
                pass
            self._cursor_visible = True
            curses.nocbreak()
            curses.echo()
            if self._owns_window:
                curses.endwin()
        except Exception:
            pass

    def _write_tty(self, text):
        if not self._owns_window:
            return
        try:
            os.write(1, text.encode("ascii"))
        except OSError:
            pass

    def install_stdout(self):
        """Route print() into the scrollback until close()."""
        if self._saved_stdout is None:
            self._saved_stdout = sys.stdout
            sys.stdout = _ScrollbackWriter(self, "plain")
        return sys.stdout

    def writer(self, style="plain"):
        return _ScrollbackWriter(self, style)

    # -- drawing ----------------------------------------------------------
    def _attr(self, style):
        curses = self._curses
        if curses is None:
            return 0
        attr = 0
        if self._colors:
            pair = self.STYLE_PAIRS.get(style, 0)
            if pair:
                attr |= curses.color_pair(pair)
        if style in ("header", "prompt", "user", "modal_title",
                     "palette_selected", "modal_choice", "spinner",
                     "mode_alert", "banner_title", "banner_heading"):
            attr |= curses.A_BOLD
        if style in ("status", "statusbar", "separator", "palette",
                     "border", "placeholder", "mode", "hint", "queued",
                     "ghost",
                     "banner_border", "banner_muted", "banner_faint"):
            attr |= curses.A_DIM
        if style == "placeholder":
            attr |= getattr(curses, "A_ITALIC", 0)
        return attr

    def draw(self):
        if not self._started or self.window is None:
            return
        with self._draw_lock:
            try:
                height, width = self.window.getmaxyx()
            except Exception:
                return
            frame = self.app.render_frame(width, height)
            try:
                self.window.erase()
                for y, row in enumerate(frame.rows):
                    x = 0
                    for text, style in row:
                        if x >= width:
                            break
                        piece = truncate_display(text, width - x) \
                            if display_width(text) > width - x else text
                        if piece:
                            try:
                                self.window.addstr(
                                    y, x, piece, self._attr(style))
                            except Exception:
                                pass  # bottom-right cell quirk
                        x += display_width(piece)
                if frame.cursor is None:
                    # Choice modals and the too-small frame take no
                    # text input: hide the hardware cursor instead
                    # of leaving it blinking wherever the last
                    # addstr ended (the status row). Toggle only on
                    # transitions so the busy ticker does not churn
                    # curs_set every frame.
                    if self._cursor_visible:
                        try:
                            self._curses.curs_set(0)
                        except Exception:
                            pass
                        self._cursor_visible = False
                else:
                    if not self._cursor_visible:
                        try:
                            self._curses.curs_set(1)
                        except Exception:
                            pass
                        self._cursor_visible = True
                    try:
                        self.window.move(frame.cursor[0], frame.cursor[1])
                    except Exception:
                        pass
                self.window.refresh()
            except Exception:
                pass

    # -- input --------------------------------------------------------------
    def read_key(self, timeout_ms=-1):
        """One normalized key; mouse events return ("mouse", y, x, btn).

        With timeout_ms >= 0 a silent window returns None instead
        of blocking (curses raises on timeout); the busy reader
        polls this way so it can stop, or yield the keyboard to a
        modal, within one poll interval. Escape/paste sub-reads
        restore this timeout when they finish.
        """
        self._key_timeout = timeout_ms
        self.window.timeout(timeout_ms)
        try:
            key = self.window.get_wch()
        except Exception:
            if timeout_ms >= 0:
                return None
            raise
        if isinstance(key, int):
            return self._named_key(key)
        if key == "\x1b":
            return self._read_escape()
        return self._char_key(key)

    def _char_key(self, key):
        # "\n" is Enter here; Ctrl-J sends the same byte, so newline
        # insertion is Alt+Enter (ESC then Enter) instead.
        mapping = {
            "\n": "enter", "\r": "enter", "\t": "tab",
            "\x7f": "backspace", "\x08": "backspace",
            "\x01": "ctrl-a", "\x03": "ctrl-c", "\x04": "ctrl-d",
            "\x05": "ctrl-e", "\x0b": "ctrl-k",
            "\x0c": "ctrl-l", "\x15": "ctrl-u", "\x17": "ctrl-w",
        }
        return mapping.get(key, key)

    def _named_key(self, code):
        curses = self._curses
        if curses is not None and code == curses.KEY_MOUSE:
            try:
                _id, x, y, _z, state = curses.getmouse()
            except Exception:
                return "unknown"
            button = self._mouse_button(state)
            return ("mouse", y, x, button) if button else "unknown"
        names = {}
        if curses is not None:
            names = {
                curses.KEY_UP: "up", curses.KEY_DOWN: "down",
                curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right",
                curses.KEY_HOME: "home", curses.KEY_END: "end",
                curses.KEY_BACKSPACE: "backspace",
                curses.KEY_DC: "delete", curses.KEY_PPAGE: "pageup",
                curses.KEY_NPAGE: "pagedown", curses.KEY_BTAB: "shift-tab",
                curses.KEY_RESIZE: "resize", curses.KEY_ENTER: "enter",
                10: "enter", 13: "enter", 9: "tab", 27: "esc",
                127: "backspace", 8: "backspace",
            }
            for attr, name in (("KEY_SLEFT", "ctrl-left"),
                               ("KEY_SRIGHT", "ctrl-right"),
                               ("KEY_SR", "shift-up"),
                               ("KEY_SF", "shift-down")):
                if hasattr(curses, attr):
                    names[getattr(curses, attr)] = name
        return names.get(code, "unknown")

    def _mouse_button(self, state):
        curses = self._curses
        if curses is None:
            return None
        wheel_up = getattr(curses, "BUTTON4_PRESSED", 0) | \
            getattr(curses, "BUTTON4_CLICKED", 0)
        wheel_down = getattr(curses, "BUTTON5_PRESSED", 0) | \
            getattr(curses, "BUTTON5_CLICKED", 0)
        click = getattr(curses, "BUTTON1_PRESSED", 0) | \
            getattr(curses, "BUTTON1_CLICKED", 0)
        if state & wheel_up:
            return "wheel-up"
        if state & wheel_down:
            return "wheel-down"
        if state & click:
            return "click"
        return None

    def _read_escape(self):
        sequence = ""
        self.window.timeout(30)
        try:
            while len(sequence) < 16:
                try:
                    char = self.window.get_wch()
                except Exception:
                    break
                if isinstance(char, int):
                    break
                sequence += char
                if sequence.startswith("[") and \
                        char.isalpha() or char == "~":
                    break
                if not sequence.startswith("[") and \
                        not sequence.startswith("O"):
                    break
                if sequence.startswith("O") and len(sequence) == 2:
                    break
        finally:
            self.window.timeout(self._key_timeout)
        key = parse_escape_sequence(sequence)
        if key == "paste-start":
            return ("paste", self._read_paste())
        return key

    def _read_paste(self):
        chars = []
        end_marker = "\x1b[201~"
        buffer = ""
        self.window.timeout(1000)
        try:
            while len(chars) < 262144:
                try:
                    char = self.window.get_wch()
                except Exception:
                    break
                if isinstance(char, int):
                    continue
                buffer += char
                if buffer.endswith(end_marker):
                    buffer = buffer[:-len(end_marker)]
                    break
                if len(buffer) > len(end_marker):
                    chars.append(buffer[:-len(end_marker)])
                    buffer = buffer[-len(end_marker):]
            chars.append(buffer)
        finally:
            self.window.timeout(self._key_timeout)
        text = "".join(chars)
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def _dispatch_key(self, key):
        if isinstance(key, tuple) and key and key[0] == "mouse":
            return self.app.handle_mouse(key[1], key[2], key[3])
        if isinstance(key, tuple) and key and key[0] == "paste":
            return self.app.handle_paste(key[1])
        return self.app.handle_key(key)

    # -- blocking loops -------------------------------------------------------
    def read_line(self):
        """Editor loop; returns submitted text, raises EOFError to exit."""
        # The busy reader must be joined before this loop reads,
        # even if a caller forgot set_busy(False).
        self._stop_busy_reader()
        self.app.set_busy(False)
        while True:
            self.draw()
            try:
                key = self.read_key()
            except KeyboardInterrupt:
                key = "ctrl-c"
            action = self._dispatch_key(key)
            if action is None:
                continue
            if action[0] == "submit":
                self.draw()
                return action[1]
            if action[0] == "exit":
                raise EOFError

    def _run_modal(self, modal):
        # The modal owns the keyboard exclusively: pause the busy
        # reader and wait until it is out of get_wch before the
        # first modal read, so no key is double-read or eaten by
        # the composer. Resume afterwards if the turn still runs.
        self._pause_busy_reader()
        self.app.open_modal(modal)
        try:
            while not modal.done:
                self.draw()
                try:
                    key = self.read_key()
                except KeyboardInterrupt:
                    key = "ctrl-c"
                self._dispatch_key(key)
        finally:
            self.app.close_modal()
            self.draw()
            if self.app.busy:
                self._resume_busy_reader()
        return modal.result

    def approval_callback(self, command_or_key, cwd, risk, reasons,
                          detail=None):
        """Exact-approval modal; same verdicts as the line callback."""
        # Pause before the card is visible, so an anticipatory
        # "1" cannot land in the composer as a steer.
        self._pause_busy_reader()
        card = render_approval(Theme(enabled=False), command_or_key,
                               cwd, risk, reasons, detail)
        # Full exact card in scrollback (modal body may truncate a
        # long diff; PgUp inside the modal scrolls to it).
        self.app.append_block(card)
        modal = Modal(
            kind="choice",
            title="Approval required (%s risk)" % risk,
            body=card.splitlines(),
            choices=[("1", "yes, exact command only", True),
                     ("y", "yes", True),
                     ("2", "no", False),
                     ("n", "no", False),
                     ("3", "cancel", "cancel"),
                     ("c", "cancel", "cancel")])
        verdict = self._run_modal(modal)
        label = {True: "approved", False: "denied",
                 "cancel": "cancelled"}.get(verdict, str(verdict))
        self.app.append_line(
            "Approval %s: %s" % (label, str(command_or_key)[:120]),
            "status")
        self.draw()
        return verdict

    def ask(self, question, options=None):
        """ask_user modal; numbered options or free text, as line mode."""
        self._pause_busy_reader()
        options = [str(o) for o in (options or []) if str(o).strip()]
        body = [str(question)]
        for index, option in enumerate(options, 1):
            body.append("  %d. %s" % (index, option))
        if options:
            body.append("Answer with a number or free text.")
        self.app.append_line("Styx asks: %s" % question, "status")
        modal = Modal(kind="text", title="Styx asks", body=body)
        answer = str(self._run_modal(modal) or "").strip()
        if options and answer.isdigit() and \
                1 <= int(answer) <= len(options):
            answer = options[int(answer) - 1]
        self.app.append_line("Answer: %s" % answer, "status")
        self.draw()
        return answer

    def set_status(self, status):
        self.app.set_status(status)

    def set_mode(self, mode):
        self.app.set_mode(mode)

    def set_next_prompt(self, text):
        generation = self.app.set_next_prompt(text)
        self.draw()
        return generation

    def apply_next_prompt(self, text, generation):
        # Called from the suggestion worker thread when a model
        # prediction lands; draw() is serialized by the draw
        # lock, the same way the busy ticker redraws.
        applied = self.app.apply_next_prompt(text, generation)
        if applied:
            self.draw()
        return applied

    def clear_next_prompt(self):
        self.app.clear_next_prompt()
        self.draw()

    def set_busy(self, busy, tokens=None):
        self.app.set_busy(busy, tokens=tokens)
        if busy:
            self._start_ticker()
            self._start_busy_reader()
        else:
            # Stop and join the key reader before read_line
            # resumes, so no key is lost or double-consumed.
            self._stop_busy_reader()
            self._stop_ticker()
        self.draw()

    # While a turn runs and no modal is open, a key-reader thread
    # keeps the composer live: typing edits, Enter queues a steer
    # through on_steer, Esc/Ctrl-C interrupt through
    # on_interrupt. It polls with a short curses timeout so it
    # can stop at turn end or yield the keyboard to a modal
    # (approval/ask) within one poll interval; _pause_busy_reader
    # waits for that yield before the modal reads. A key pressed
    # in the same instant a modal opens may still land in the
    # composer as a busy key; it is never read twice.
    def _start_busy_reader(self):
        if not self._started:
            return
        if self._busy_thread is not None and \
                self._busy_thread.is_alive():
            return
        stop = threading.Event()
        self._busy_stop = stop
        self._reader_pause.clear()
        self._reader_idle.clear()

        def run():
            while not stop.is_set():
                if self._reader_pause.is_set() or \
                        self.app.modal is not None:
                    self._reader_idle.set()
                    stop.wait(0.02)
                    continue
                self._reader_idle.clear()
                try:
                    key = self.read_key(timeout_ms=50)
                except KeyboardInterrupt:
                    key = "ctrl-c"
                except Exception:
                    key = None
                if key is None:
                    stop.wait(0.01)
                    continue
                if self.app.modal is not None:
                    # A modal claimed the keyboard while this key
                    # was in flight (only possible if the pause
                    # wait timed out); never feed it to the
                    # composer. Keys read as the turn ends are
                    # still dispatched, so typing is not lost.
                    continue
                self._dispatch_key(key)
                self.draw()
            self._reader_idle.set()

        self._busy_thread = threading.Thread(
            target=run, name="styx-tui-busy-reader", daemon=True)
        self._busy_thread.start()

    def _stop_busy_reader(self):
        if self._busy_stop is not None:
            self._busy_stop.set()
        self._reader_pause.clear()
        thread, self._busy_thread = self._busy_thread, None
        self._busy_stop = None
        if thread is not None and \
                thread is not threading.current_thread():
            thread.join(timeout=2)
        self._reader_idle.set()

    def _pause_busy_reader(self):
        if self._busy_thread is not None and \
                self._busy_thread.is_alive():
            self._reader_pause.set()
            self._reader_idle.wait(timeout=2)

    def _resume_busy_reader(self):
        self._reader_pause.clear()

    def _sync_queued_count(self):
        if self.queued_count_fn is not None:
            try:
                self.app.set_queued_count(self.queued_count_fn())
            except Exception:
                pass

    # While a turn runs, a ticker keeps the spinner and elapsed
    # clock moving even when the model is silent; draws are
    # serialized by the draw lock and paused under a modal, where
    # the modal loop owns the screen.
    def _start_ticker(self):
        if not self._started or self._ticker_thread is not None:
            return
        stop = threading.Event()
        self._ticker_stop = stop

        def run():
            while not stop.wait(0.25):
                if self.app.busy and self.app.modal is None:
                    self.app.tick += 1
                    self._sync_queued_count()
                    self.draw()

        self._ticker_thread = threading.Thread(
            target=run, name="styx-tui-ticker", daemon=True)
        self._ticker_thread.start()

    def _stop_ticker(self):
        if self._ticker_stop is not None:
            self._ticker_stop.set()
        self._ticker_stop = None
        self._ticker_thread = None
