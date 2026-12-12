"""Staged compaction with re-injection of key state.

A long task must compact and continue without losing the task, the
plan, or decisions already made. Compaction is staged so the cheap,
lossless step runs first:

  Stage A (prune): old tool results are replaced with one-line stubs
  naming the tool and outcome. Tool output is the bulkiest part of
  most transcripts and the least needed verbatim once acted on.

  Stage B (summarize): older conversation turns collapse into a
  deterministic extractive summary: user requests, assistant
  conclusions, files touched, commands run, failures. Extractive,
  not model-written, so compaction works offline, is reproducible,
  and cannot hallucinate a decision that was never made. A provider
  summarizer can replace the extractor later behind the same seam.

After either stage, key state is re-injected from disk and session
records, never from the compacted text alone: the original task, the
plan file when one exists, files changed, commands run, failures,
loaded skills, and instruction sources. System tier messages and
the most recent turns are never compacted. Every compaction is
recorded as an event by the runtime.
"""

from __future__ import annotations

import json
import os

from styx_harness.repomap import estimate_tokens

PRUNE_THRESHOLD = 0.60   # fraction of window that triggers stage A
SUMMARIZE_THRESHOLD = 0.80  # fraction that triggers stage B
KEEP_RECENT_MESSAGES = 8
STUB_CHARS = 160


def message_tokens(message: dict) -> int:
    content = message.get("content")
    if isinstance(content, str):
        total = estimate_tokens(content)
    elif content is None:
        total = 0
    else:
        total = estimate_tokens(json.dumps(content, default=str))
    for call in message.get("tool_calls") or []:
        total += estimate_tokens(json.dumps(call, default=str))
    return total + 4  # per-message framing


def messages_tokens(messages: list[dict]) -> int:
    return sum(message_tokens(message) for message in messages)


def _is_system(message: dict) -> bool:
    return message.get("role") == "system"


def prune_tool_results(messages: list[dict],
                       keep_recent: int = KEEP_RECENT_MESSAGES) -> tuple[list[dict], int]:
    """Stage A: stub out old tool results. Returns (messages, pruned)."""
    if len(messages) <= keep_recent:
        return list(messages), 0
    cutoff = len(messages) - keep_recent
    out = []
    pruned = 0
    for index, message in enumerate(messages):
        if index < cutoff and message.get("role") == "tool":
            content = str(message.get("content") or "")
            if len(content) > STUB_CHARS:
                stub = dict(message)
                stub["content"] = (
                    "[tool result pruned by compaction: %s, %d chars. "
                    "Re-run the tool if the detail is needed again.]"
                    % (message.get("name", "tool"), len(content)))
                out.append(stub)
                pruned += 1
                continue
        out.append(message)
    return out, pruned


def _extract_summary(messages: list[dict]) -> str:
    """Deterministic extractive summary of compacted turns."""
    user_lines, assistant_lines, tool_lines = [], [], []
    for message in messages:
        role = message.get("role")
        content = str(message.get("content") or "").strip()
        if role == "user" and content:
            user_lines.append(content.splitlines()[0][:300])
        elif role == "assistant" and content:
            assistant_lines.append(content.splitlines()[0][:300])
        elif role == "tool":
            name = message.get("name", "tool")
            ok = '"ok": true' in content or '"ok":true' in content
            tool_lines.append("%s (%s)" % (name, "ok" if ok else "failed"))
    parts = ["[Compacted conversation summary. Earlier turns were "
             "summarized extractively to fit the context window; the "
             "full transcript remains in the session event log.]"]
    if user_lines:
        parts.append("User requests so far:\n"
                     + "\n".join("- " + line for line in user_lines[-10:]))
    if assistant_lines:
        parts.append("Assistant conclusions so far:\n"
                     + "\n".join("- " + line for line in assistant_lines[-10:]))
    if tool_lines:
        parts.append("Tool calls so far: " + ", ".join(tool_lines[-30:]))
    return "\n\n".join(parts)


def summarize_old_turns(messages: list[dict],
                        keep_recent: int = KEEP_RECENT_MESSAGES) -> tuple[list[dict], int]:
    """Stage B: collapse older non-system turns into one summary.

    The summary takes the user role (providers accept it mid-stream)
    and sits where the compacted turns were, after the system tiers.
    Returns (messages, compacted_count).
    """
    system = [m for m in messages if _is_system(m)]
    rest = [m for m in messages if not _is_system(m)]
    if len(rest) <= keep_recent:
        return list(messages), 0
    old, recent = rest[:-keep_recent], rest[-keep_recent:]
    # Never split a tool call from its result at the boundary: if the
    # recent window starts with tool results, pull their assistant
    # turn into the recent window too.
    while recent and recent[0].get("role") == "tool" and old:
        recent.insert(0, old.pop())
    if not old:
        return list(messages), 0
    summary = {"role": "user", "content": _extract_summary(old)}
    return system + [summary] + recent, len(old)


def reinjection_block(task: str, plan_path: str = "",
                      files_changed: str = "", commands_run=None,
                      failures=None, loaded_skills=None,
                      instruction_sources=None) -> str:
    """Key state re-read from disk and session records post-compaction."""
    lines = ["[Key state re-injected after compaction]",
             "Original task: %s" % (task or "(not recorded)")]
    if plan_path and os.path.isfile(plan_path):
        try:
            with open(plan_path, "r", encoding="utf-8",
                      errors="replace") as handle:
                plan = handle.read(4000).strip()
            if plan:
                lines.append("Plan file (%s):\n%s" % (plan_path, plan))
        except OSError:
            pass
    if files_changed and files_changed != "none detected by workspace diff":
        lines.append("Files changed so far: %s" % files_changed)
    if commands_run:
        lines.append("Commands run so far: %s"
                     % ", ".join(commands_run[-10:]))
    if failures:
        lines.append("Failures so far: %s" % "; ".join(failures[-5:]))
    if loaded_skills:
        lines.append("Skills already loaded this session: %s"
                     % ", ".join(loaded_skills))
    if instruction_sources:
        lines.append("Instruction files in force: %s"
                     % ", ".join(instruction_sources))
    lines.append("Continue the task from here. Do not redo work the "
                 "summary says is done; verify before claiming.")
    return "\n".join(lines)


def maybe_compact(messages: list[dict], window_tokens: int,
                  reinjection: str = "",
                  force: bool = False) -> tuple[list[dict], dict | None]:
    """Run staged compaction if the window pressure requires it.

    Returns (messages, report or None). The report names the stage,
    counts, and token estimates before and after, for the event log
    and the /context inspector.
    """
    if window_tokens <= 0:
        return list(messages), None
    before = messages_tokens(messages)
    fraction = before / window_tokens
    if not force and fraction < PRUNE_THRESHOLD:
        return list(messages), None

    current, pruned = prune_tool_results(messages)
    stage = "prune"
    compacted = 0
    after_prune = messages_tokens(current)
    if force or after_prune / window_tokens >= SUMMARIZE_THRESHOLD:
        current, compacted = summarize_old_turns(current)
        if compacted:
            stage = "summarize"
    if not pruned and not compacted:
        return list(messages), None
    if reinjection:
        # Re-injection goes after the system tiers and summary, before
        # the recent turns, so the model reads state before acting.
        insert_at = 0
        while insert_at < len(current) and _is_system(current[insert_at]):
            insert_at += 1
        if insert_at < len(current) and \
                str(current[insert_at].get("content") or "").startswith(
                    "[Compacted conversation summary"):
            insert_at += 1
        current.insert(insert_at, {"role": "system", "content": reinjection})
    after = messages_tokens(current)
    report = {
        "stage": stage,
        "pruned_tool_results": pruned,
        "compacted_messages": compacted,
        "tokens_before": before,
        "tokens_after": after,
        "window_tokens": window_tokens,
    }
    return current, report
