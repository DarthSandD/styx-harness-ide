"""Conversation + code rewind planning (pure, testable).

Checkpoints snapshot files; this module maps a checkpoint to the
conversation point recorded when it was taken, so /rewind can restore
code, conversation, both, or replace the tail after the checkpoint
with an extractive summary (summarize-from-here). Truncation always
passes through repair_messages so a cut between an assistant tool
call and its results can never produce a provider-invalid shape.
Nothing here deletes the session event log: the full transcript
remains recoverable there, and callers say so.
"""
from __future__ import annotations

MODES = ("both", "code", "conversation", "summary")


class RewindError(ValueError):
    pass


def resolve_target(items, selector):
    """items: checkpoints newest-first. selector: 1-based number as
    shown in the picker, full id, or unique id prefix."""
    selector = str(selector or "").strip()
    if not selector:
        raise RewindError("no checkpoint selected")
    if selector.isdigit():
        index = int(selector)
        if 1 <= index <= len(items):
            return items[index - 1]
        raise RewindError(
            "checkpoint number %s out of range (1-%d)"
            % (selector, len(items)))
    matches = [item for item in items if item.id.startswith(selector)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise RewindError(
            "checkpoint prefix %s is ambiguous (%d matches); "
            "use the picker number or a longer prefix"
            % (selector, len(matches)))
    raise RewindError("unknown checkpoint: %s" % selector)


def parse_rewind_args(rest):
    """'/rewind [selector] [mode]' -> (selector, mode). Mode may be
    given alone only with a selector; default mode is both."""
    parts = str(rest or "").split()
    if not parts:
        return "", "both"
    if len(parts) == 1:
        if parts[0].lower() in MODES:
            raise RewindError(
                "usage: /rewind <number|id> [%s]" % "|".join(MODES))
        return parts[0], "both"
    if len(parts) == 2 and parts[1].lower() in MODES:
        return parts[0], parts[1].lower()
    raise RewindError(
        "usage: /rewind <number|id> [%s]" % "|".join(MODES))


def render_picker(items, mapping):
    """Numbered rewind picker, newest first (picker order)."""
    if not items:
        return "no checkpoints"
    lines = ["Rewind to (newest first):"]
    for number, item in enumerate(items, 1):
        point = mapping.get(item.id)
        where = ("message %d" % point) if isinstance(point, int) \
            and not isinstance(point, bool) \
            else "conversation point not recorded"
        lines.append("  [%d] %s  %s  %s  (%s)"
                     % (number, item.id[:12], item.created_at,
                        item.label, where))
    lines.append("Then: /rewind <number> [both|code|conversation|"
                 "summary]  (default both = code + conversation; "
                 "summary = code + extractive summary of what "
                 "follows; conversation points are same-session)")
    return "\n".join(lines)


def rewind_conversation(messages, mapping, checkpoint_id, mode):
    """Return (new_messages, dropped_count).

    mode conversation: keep messages up to the recorded point.
    mode summary: keep up to the point, then one extractive summary
    of the dropped tail. Raises RewindError when no conversation
    point was recorded for the checkpoint (older sessions): code
    rewind stays available, conversation state is never guessed.
    """
    if mode not in ("conversation", "summary"):
        raise RewindError("not a conversation mode: %s" % mode)
    if not messages:
        raise RewindError("no conversation yet to rewind")
    point = mapping.get(checkpoint_id)
    if not isinstance(point, int) or isinstance(point, bool):
        raise RewindError(
            "no conversation point recorded for checkpoint %s "
            "(taken before conversation rewind existed, or in "
            "another session); use /rewind <n> code for files only"
            % checkpoint_id[:12])
    if point < 0 or point > len(messages):
        raise RewindError(
            "recorded conversation point %d is outside this "
            "conversation (%d messages); refusing to guess"
            % (point, len(messages)))
    kept = list(messages[:point])
    dropped = list(messages[point:])
    # A before-batch checkpoint sits right after the assistant
    # tool-call message, before its results. Keeping that call
    # would fabricate an "interrupted" result for a call that did
    # complete, so normalize the boundary to before that turn.
    if kept and kept[-1].get("role") == "assistant" \
            and kept[-1].get("tool_calls"):
        dropped.insert(0, kept.pop())
    if mode == "summary" and dropped:
        from styx_harness.compaction import extract_summary

        kept.append({
            "role": "user",
            "content": "[Rewind summary: conversation after "
                       "checkpoint %s was summarized extractively "
                       "at the user's request; the full transcript "
                       "remains in the session event log.]\n\n%s"
                       % (checkpoint_id[:12],
                          extract_summary(dropped)),
        })
    from styx_harness.sessions.manager import repair_messages

    repaired, _repairs = repair_messages(kept)
    if not repaired:
        raise RewindError(
            "rewind would leave an empty conversation; refusing")
    return repaired, len(dropped)


def prune_stale_points(mapping, new_length):
    """Drop points past the rewound length: after new turns the
    conversation regrows, and a stale point would silently truncate
    the new branch. Returns the pruned mapping (mutated copy)."""
    return {key: value for key, value in (mapping or {}).items()
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value <= new_length}
