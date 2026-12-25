"""Stage 4 learning plane: inbox, skill manager, curator, ledger.

Governance rule, stated once and enforced everywhere here: learning
never grants authority. Every learned write (memory entry, skill
create/patch/edit/archive, consolidation) is staged as a proposal
in one unified inbox with provenance, and only an explicit human
approval applies it. Reflection and the curator can propose; they
can never write a skill or memory file directly. A learned skill
or memory entry containing permission-widening text is inert text:
permission rules, exact approvals, and the hard floor are computed
from settings and policy code only, never from learned content.
Skill frontmatter may declare tools, but the effective set is
always capped by the parent runtime permissions.

Every applied mutation goes through the append-only curator
ledger (<data-dir>/.curator_ledger.jsonl) first: actor, evidence,
and SHA-256 of the content before and after, plus the prior
content itself so rollback by ledger hash can restore it. If the
ledger cannot be written, the mutation does not happen. That
blocks autonomous writes on ledger failure, and human approvals
too, which is deliberate: an unrecorded learned write is worse
than a failed one.

Storage layout:
  <data-dir>/learning_inbox.jsonl   unified proposals (memory,
                                    skill, consolidation)
  <data-dir>/memory_inbox.jsonl     Stage 2 legacy memory proposals,
                                    still read and merged into the
                                    unified view
  <data-dir>/.curator_ledger.jsonl  append-only mutation ledger
  <data-dir>/skill_telemetry.json   usage counters, pins, references
  <data-dir>/reflections.jsonl      reflection run records with cost
  ~/.styx/skills/<name>/SKILL.md    approved user skills
  ~/.styx/skills/.archive/<name>/   curator-archived skills (never
                                    deleted, restorable)
  ~/.styx/memory/MEMORY.md, USER.md bounded curated memory
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime, timezone

from styx_harness.instructions import MEMORY_CAPS, MEMORY_FILENAMES, MemoryInbox
from styx_harness.logging.audit import redact_text, redact_value
from styx_harness.skills import SkillLibrary, parse_frontmatter

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
REQUIRED_SECTIONS = ("trigger", "procedure", "pitfalls",
                     "verification", "rollback")
MAX_SKILL_CONTENT_CHARS = 30000
DUPLICATE_SIMILARITY = 0.8
DEFAULT_STALE_DAYS = 14
DEFAULT_ARCHIVE_DAYS = 30

# What must never be learned, enforced on every proposal no matter
# who proposes it (model, reflection, /learn, CLI). Lessons, not
# logs: transient state and one-off narrative do not belong in
# persistent memory or skills.
_WHAT_NOT_TO_SAVE = [
    (re.compile(r"(?i)\b(connection (timed out|refused|reset)|"
                r"rate.?limit(ed)?|temporarily unavailable|"
                r"service unavailable|502 bad gateway|503|504)\b"),
     "transient error state"),
    (re.compile(r"(?i)\b(api[_ ]?key|password|credential|token|secret)"
                r"\b[^.\n]{0,40}\b(not set|missing|unset|expired|invalid)\b"),
     "missing or invalid credential state"),
    (re.compile(r"(?i)\b(one[- ]off|just this once|this time only|"
                r"for today only)\b"),
     "one-off narrative"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
     "personal data (email address) beyond need"),
    (re.compile(r"(?<!\d)(?:\+\d{1,3}[\s-])?\(?\d{3}\)?[\s-]"
                r"\d{3,4}[\s-]\d{4}(?!\d)"),
     "personal data (phone-like number) beyond need"),
]

_TRANSCRIPT_MARKERS = [
    re.compile(r"(?im)^(user|human|assistant|system|tool)\s*:"),
    re.compile(r"(?i)tool_call(s)?\s*[:=]"),
    re.compile(r"(?i)\b(session transcript|conversation log|"
               r"chat history)\b"),
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: str):
    try:
        return datetime.strptime(
            str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _home(user_home) -> str:
    if user_home:
        return os.path.abspath(os.path.expanduser(str(user_home)))
    return os.path.expanduser("~")


def check_what_not_to_save(text: str) -> list[str]:
    """Reasons this text must not be learned. Empty list means clean."""
    reasons = []
    body = text or ""
    if redact_text(body) != body:
        reasons.append("contains a secret-like value")
    for pattern, label in _WHAT_NOT_TO_SAVE:
        if pattern.search(body):
            reasons.append(label)
    return reasons


def lessons_not_logs_reasons(body: str) -> list[str]:
    """Heuristics rejecting raw logs where a lesson belongs."""
    reasons = []
    text = body or ""
    lines = [line for line in text.splitlines() if line.strip()]
    marker_hits = sum(1 for pattern in _TRANSCRIPT_MARKERS
                      if pattern.search(text))
    role_lines = sum(1 for line in lines
                     if re.match(r"(?i)^(user|human|assistant|system|"
                                 r"tool)\s*:", line.strip()))
    if role_lines >= 3 or marker_hits >= 2:
        reasons.append("looks like a raw transcript, not a lesson")
    timestamped = sum(
        1 for line in lines
        if re.match(r"^\[?\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", line.strip()))
    if lines and timestamped >= 3 and timestamped / len(lines) > 0.3:
        reasons.append("looks like a timestamped log, not a lesson")
    if len(text) > MAX_SKILL_CONTENT_CHARS:
        reasons.append("skill content exceeds %d chars"
                       % MAX_SKILL_CONTENT_CHARS)
    return reasons


def skill_sections(body: str) -> dict:
    """Map lowercased ## heading to its text."""
    sections: dict[str, list[str]] = {}
    current = None
    for line in (body or "").splitlines():
        match = re.match(r"^#{1,3}\s+(.+?)\s*$", line)
        if match:
            current = match.group(1).strip().lower()
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
    return {name: "\n".join(lines).strip()
            for name, lines in sections.items()}


def validate_skill_body(body: str) -> list[str]:
    """Quality template: every required section present and non-empty."""
    problems = []
    sections = skill_sections(body)
    for required in REQUIRED_SECTIONS:
        found = [text for name, text in sections.items()
                 if required in name]
        if not found:
            problems.append("missing required section: %s" % required)
        elif not any(text.strip() for text in found):
            problems.append("required section is empty: %s" % required)
    problems.extend(lessons_not_logs_reasons(body))
    problems.extend(check_what_not_to_save(body))
    return problems


def render_skill_markdown(name: str, description: str, body: str,
                          declared_tools=None, extra_frontmatter=None) -> str:
    lines = ["---", "name: %s" % name,
             "description: %s" % " ".join((description or "").split())]
    if declared_tools:
        lines.append("tools: %s" % ", ".join(declared_tools))
    for key, value in sorted((extra_frontmatter or {}).items()):
        lines.append("%s: %s" % (key, value))
    lines.append("---")
    lines.append("")
    lines.append((body or "").strip())
    lines.append("")
    return "\n".join(lines)


def _tokens(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def similarity(left: str, right: str) -> float:
    a, b = _tokens(left), _tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def cap_skill_tools(declared, parent_tools) -> dict:
    """A skill's declared tools, capped by parent permissions.

    Declaring a tool in frontmatter grants nothing. The effective
    set is the intersection with what the parent runtime already
    offers, and every dropped name is reported so the cap is
    visible instead of silent.
    """
    declared = [str(item).strip() for item in (declared or [])
                if str(item).strip()]
    parent = set(parent_tools or [])
    effective = [name for name in declared if name in parent]
    dropped = [name for name in declared if name not in parent]
    return {"declared": declared, "effective": effective,
            "dropped": dropped}


class LedgerError(RuntimeError):
    pass


class LearningStore:
    """Unified inbox, skill manager, curator, and ledger."""

    def __init__(self, data_dir, user_home=None, workspace=None,
                 trusted: bool = False, extra_skill_paths=None,
                 stale_days: int = DEFAULT_STALE_DAYS,
                 archive_days: int = DEFAULT_ARCHIVE_DAYS,
                 styx_home=None):
        self.data_dir = os.path.abspath(os.path.expanduser(str(data_dir)))
        self.user_home = user_home
        self.workspace = (os.path.abspath(os.path.expanduser(str(workspace)))
                          if workspace else "")
        self.trusted = bool(trusted)
        self.extra_skill_paths = list(extra_skill_paths or [])
        self.stale_days = int(stale_days or DEFAULT_STALE_DAYS)
        self.archive_days = int(archive_days or DEFAULT_ARCHIVE_DAYS)
        self.inbox_path = os.path.join(self.data_dir, "learning_inbox.jsonl")
        self.ledger_path = os.path.join(self.data_dir,
                                        ".curator_ledger.jsonl")
        self.telemetry_path = os.path.join(self.data_dir,
                                           "skill_telemetry.json")
        self.reflections_path = os.path.join(self.data_dir,
                                             "reflections.jsonl")
        self.styx_home = styx_home
        from styx_harness.settings import styx_home_dir

        self.user_skills_dir = os.path.join(
            styx_home_dir(user_home, styx_home), "skills")
        self.archive_dir = os.path.join(self.user_skills_dir, ".archive")
        self.memory = MemoryInbox(self.data_dir, user_home=user_home,
                                  styx_home=styx_home)

    # -- low level file helpers --------------------------------------

    @staticmethod
    def _read_jsonl(path: str) -> list[dict]:
        entries = []
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and entry.get("id"):
                        entries.append(entry)
        except OSError:
            return []
        return entries

    @staticmethod
    def _write_jsonl(path: str, entries: list[dict]) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    @staticmethod
    def _append_jsonl(path: str, entry: dict) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _read_text(path: str) -> str:
        try:
            with open(path, "r", encoding="utf-8",
                      errors="replace") as handle:
                return handle.read()
        except OSError:
            return ""

    @staticmethod
    def _write_text(path: str, text: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    # -- ledger ---------------------------------------------------------

    def ledger_entries(self) -> list[dict]:
        return self._read_jsonl(self.ledger_path)

    def _append_ledger(self, *, actor: str, action: str,
                       target_kind: str, target: str,
                       before_text: str, after_text: str,
                       evidence=None, proposal_id: str = "",
                       note: str = "") -> dict:
        """Append one ledger entry. Raises LedgerError on any failure.

        Callers append before mutating, so a ledger failure blocks
        the write entirely.
        """
        previous = self.ledger_entries()
        prev_hash = previous[-1]["id"] if previous else "0" * 64
        entry = {
            "ts": _now_iso(),
            "actor": actor,
            "action": action,
            "target_kind": target_kind,
            "target": target,
            "evidence": list(evidence or []),
            "proposal_id": proposal_id,
            "note": note,
            "before_sha256": sha256_text(before_text),
            "after_sha256": sha256_text(after_text),
            "before_content": before_text,
            "after_content": after_text,
            "prev_hash": prev_hash,
        }
        entry["id"] = sha256_text(json.dumps(
            entry, sort_keys=True, ensure_ascii=False))
        try:
            self._append_jsonl(self.ledger_path, entry)
        except OSError as exc:
            raise LedgerError(
                "curator ledger is not writable (%s); refusing the "
                "learned write so nothing changes unrecorded" % exc)
        return entry

    def _mutate_file(self, path: str, after_text: str, *, actor: str,
                     action: str, target_kind: str, target: str,
                     evidence=None, proposal_id: str = "",
                     note: str = "") -> dict:
        before_text = self._read_text(path)
        entry = self._append_ledger(
            actor=actor, action=action, target_kind=target_kind,
            target=target, before_text=before_text,
            after_text=after_text, evidence=evidence,
            proposal_id=proposal_id, note=note)
        if after_text:
            self._write_text(path, after_text)
        elif os.path.isfile(path):
            os.remove(path)
        return entry

    # -- inbox ----------------------------------------------------------

    def _new_id(self, seed: str) -> str:
        return hashlib.sha256(
            ("%s|%s|%s" % (seed, time.time(), os.getpid()))
            .encode("utf-8")).hexdigest()[:12]

    def _propose(self, entry: dict) -> dict:
        entry.setdefault("id", self._new_id(json.dumps(
            entry, sort_keys=True, default=str)))
        entry.setdefault("status", "pending")
        entry.setdefault("created_at", _now_iso())
        entry = redact_value(entry)
        self._append_jsonl(self.inbox_path, entry)
        return entry

    def inbox_entries(self, status: str = "") -> list[dict]:
        """Unified view: learning inbox plus Stage 2 legacy memory."""
        entries = []
        for entry in self._read_jsonl(self.inbox_path):
            entries.append(dict(entry))
        for legacy in self.memory._read_inbox():
            entries.append({
                "id": legacy["id"],
                "kind": "memory",
                "action": "append",
                "memory_kind": legacy.get("kind", "memory"),
                "text": legacy.get("text", ""),
                "status": legacy.get("status", "pending"),
                "created_at": legacy.get("proposed_at", ""),
                "resolved_at": legacy.get("resolved_at", ""),
                "provenance": {
                    "author": legacy.get("source", "model"),
                    "source_session": legacy.get("session_id", ""),
                    "event_ids": [],
                    "date": legacy.get("proposed_at", ""),
                    "confidence": None,
                },
                "rationale": "",
                "legacy": True,
            })
        entries.sort(key=lambda item: (item.get("created_at", ""),
                                       item.get("id", "")))
        if status:
            entries = [item for item in entries
                       if item.get("status") == status]
        return entries

    def pending(self) -> list[dict]:
        return self.inbox_entries(status="pending")

    def _resolve_pending(self, proposal_id: str) -> dict:
        matches = [entry for entry in self.pending()
                   if entry["id"].startswith(proposal_id or "")]
        if len(matches) != 1:
            raise ValueError("no unique pending proposal matches %r"
                             % proposal_id)
        return matches[0]

    def show_proposal(self, proposal_id: str) -> dict:
        matches = [entry for entry in self.inbox_entries()
                   if entry["id"].startswith(proposal_id or "")]
        if len(matches) != 1:
            raise ValueError("no unique proposal matches %r" % proposal_id)
        return matches[0]

    def _mark_resolved(self, entry: dict, status: str) -> None:
        if entry.get("legacy"):
            # Legacy rows live in the Stage 2 file; resolve there.
            legacy_entries = self.memory._read_inbox()
            for legacy in legacy_entries:
                if legacy["id"] == entry["id"]:
                    legacy["status"] = status
                    legacy["resolved_at"] = _now_iso()
            self.memory._write_inbox(legacy_entries)
            return
        entries = self._read_jsonl(self.inbox_path)
        for item in entries:
            if item["id"] == entry["id"]:
                item["status"] = status
                item["resolved_at"] = _now_iso()
        self._write_jsonl(self.inbox_path, entries)

    def reject(self, proposal_id: str, actor: str = "human") -> dict:
        """Reject a proposal. No skill or memory file is touched."""
        entry = self._resolve_pending(proposal_id)
        self._mark_resolved(entry, "rejected")
        entry["status"] = "rejected"
        entry["resolved_at"] = _now_iso()
        return entry

    # -- provenance helper ---------------------------------------------

    @staticmethod
    def _provenance(author: str, source_session: str, event_ids,
                    confidence) -> dict:
        return {
            "author": author or "model",
            "source_session": source_session or "",
            "event_ids": [str(item) for item in (event_ids or [])],
            "date": _now_iso(),
            "confidence": confidence,
        }

    @staticmethod
    def _check_confidence(confidence) -> None:
        if confidence is None:
            return
        if isinstance(confidence, bool) or not isinstance(
                confidence, (int, float)) or not 0 <= confidence <= 1:
            raise ValueError("confidence must be a number between 0 and 1")

    # -- memory proposals -------------------------------------------------

    def propose_memory(self, memory_kind: str, text: str, *,
                       rationale: str = "", evidence_event_ids=None,
                       confidence=None, author: str = "model",
                       source_session: str = "") -> dict:
        if memory_kind not in MEMORY_CAPS:
            raise ValueError("memory kind must be one of: %s"
                             % ", ".join(sorted(MEMORY_CAPS)))
        text = (text or "").strip()
        if not text:
            raise ValueError("memory proposal text is empty")
        self._check_confidence(confidence)
        reasons = check_what_not_to_save(text)
        reasons.extend(lessons_not_logs_reasons(text))
        if reasons:
            raise ValueError("memory proposal rejected: %s"
                             % "; ".join(sorted(set(reasons))))
        current = self.memory.read_memory(memory_kind)
        addition = "- %s\n" % text
        after = current
        if after and not after.endswith("\n"):
            after += "\n"
        after += addition
        diff = "".join(difflib.unified_diff(
            current.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=MEMORY_FILENAMES[memory_kind],
            tofile=MEMORY_FILENAMES[memory_kind] + " (proposed)"))
        return self._propose({
            "kind": "memory",
            "action": "append",
            "memory_kind": memory_kind,
            "text": text,
            "rationale": rationale or "",
            "evidence_event_ids": [str(i) for i in
                                   (evidence_event_ids or [])],
            "confidence": confidence,
            "diff": diff,
            "provenance": self._provenance(
                author, source_session, evidence_event_ids, confidence),
            "target": MEMORY_FILENAMES[memory_kind],
            "cap": {"used": len(current), "cap": MEMORY_CAPS[memory_kind],
                    "after": len(after)},
        })

    def propose_consolidation(self, memory_kind: str, *,
                              author: str = "curator",
                              rationale: str = "",
                              extra_text: str = "") -> dict:
        """Propose a consolidated bounded-memory file. Never auto-applied."""
        if memory_kind not in MEMORY_CAPS:
            raise ValueError("memory kind must be one of: %s"
                             % ", ".join(sorted(MEMORY_CAPS)))
        current = self.memory.read_memory(memory_kind)
        proposed = consolidate_memory_text(
            current, MEMORY_CAPS[memory_kind], extra_text=extra_text)
        if proposed == current:
            raise ValueError(
                "%s is already consolidated within its cap; nothing "
                "to propose" % MEMORY_FILENAMES[memory_kind])
        diff = "".join(difflib.unified_diff(
            current.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile=MEMORY_FILENAMES[memory_kind],
            tofile=MEMORY_FILENAMES[memory_kind] + " (consolidated)"))
        return self._propose({
            "kind": "memory",
            "action": "consolidate",
            "memory_kind": memory_kind,
            "text": proposed,
            "rationale": rationale or (
                "Bounded memory cap forces consolidation: %d/%d chars "
                "used. Approving replaces the file with the "
                "deduplicated text in the diff; nothing is dropped "
                "silently, the ledger keeps the prior content."
                % (len(current), MEMORY_CAPS[memory_kind])),
            "evidence_event_ids": [],
            "confidence": None,
            "diff": diff,
            "provenance": self._provenance(author, "", [], None),
            "target": MEMORY_FILENAMES[memory_kind],
            "cap": {"used": len(current), "cap": MEMORY_CAPS[memory_kind],
                    "after": len(proposed)},
        })

    def _approve_memory(self, entry: dict, actor: str) -> dict:
        memory_kind = entry.get("memory_kind") or entry.get("kind")
        if memory_kind not in MEMORY_CAPS:
            memory_kind = "memory"
        path = self.memory.memory_path(memory_kind)
        current = self.memory.read_memory(memory_kind)
        if entry.get("action") == "consolidate":
            after = entry.get("text", "")
            if len(after) > MEMORY_CAPS[memory_kind]:
                raise ValueError(
                    "consolidated text still exceeds the %s cap "
                    "(%d > %d chars)" % (memory_kind, len(after),
                                         MEMORY_CAPS[memory_kind]))
            ledger = self._mutate_file(
                path, after, actor=actor, action="memory_consolidate",
                target_kind="memory", target=MEMORY_FILENAMES[memory_kind],
                evidence=entry.get("evidence_event_ids"),
                proposal_id=entry["id"])
            return {"ledger": ledger}
        addition = "- %s\n" % str(entry.get("text", "")).strip()
        after = current
        if after and not after.endswith("\n"):
            after += "\n"
        after += addition
        if len(after) > MEMORY_CAPS[memory_kind]:
            # The cap forces consolidation visibly: stage a
            # consolidation proposal and name it in the error.
            note = ""
            try:
                consolidation = self.propose_consolidation(
                    memory_kind, author="curator",
                    extra_text=str(entry.get("text", "")).strip())
                note = (" A consolidation proposal %s is staged in "
                        "the inbox (styx inbox show %s); approve it "
                        "first, then approve this entry."
                        % (consolidation["id"], consolidation["id"]))
            except ValueError:
                note = (" Consolidate %s by hand, then approve."
                        % MEMORY_FILENAMES[memory_kind])
            raise ValueError(
                "approving would exceed the %s cap (%d > %d chars); "
                "the bound forces consolidation.%s"
                % (memory_kind, len(after), MEMORY_CAPS[memory_kind],
                   note))
        ledger = self._mutate_file(
            path, after, actor=actor, action="memory_append",
            target_kind="memory", target=MEMORY_FILENAMES[memory_kind],
            evidence=entry.get("evidence_event_ids"),
            proposal_id=entry["id"])
        return {"ledger": ledger}

    # -- skill proposals --------------------------------------------------

    def skill_path(self, name: str) -> str:
        return os.path.join(self.user_skills_dir, name, "SKILL.md")

    def archived_skill_path(self, name: str) -> str:
        return os.path.join(self.archive_dir, name, "SKILL.md")

    def existing_skills(self) -> dict:
        """Discovered skills across user, settings, trusted project."""
        workspace = self.workspace or self.data_dir
        library = SkillLibrary.discover(
            workspace, trusted=self.trusted, user_home=self.user_home,
            extra_paths=self.extra_skill_paths,
            styx_home=self.styx_home)
        return library.skills

    def _duplicate_check(self, name: str, description: str,
                         body: str) -> None:
        trigger = skill_sections(body).get("trigger", "")
        candidate = "%s %s %s" % (name.replace("-", " "), description,
                                  trigger)
        for existing_name, skill in sorted(self.existing_skills().items()):
            if existing_name == name:
                continue
            existing_body = ""
            try:
                existing_body = skill.load_body()
            except ValueError:
                pass
            existing_trigger = skill_sections(existing_body).get(
                "trigger", "")
            score = similarity(
                candidate,
                "%s %s %s" % (existing_name.replace("-", " "),
                              skill.description, existing_trigger))
            if score >= DUPLICATE_SIMILARITY:
                raise ValueError(
                    "duplicate of existing skill %r (similarity %.2f); "
                    "patch that skill instead of creating a new one"
                    % (existing_name, score))

    def propose_skill(self, action: str, name: str, *,
                      description: str = "", body: str = "",
                      old_text: str = "", new_text: str = "",
                      support_path: str = "", support_content: str = "",
                      declared_tools=None, rationale: str = "",
                      evidence_event_ids=None, confidence=None,
                      author: str = "model",
                      source_session: str = "") -> dict:
        """Stage a skill create/patch/edit/archive/support proposal.

        Validation happens at proposal time so the inbox only ever
        holds approvable, template-complete, non-duplicate lessons.
        """
        action = (action or "").strip().lower()
        if action not in ("create", "patch", "edit", "archive",
                          "support_file"):
            raise ValueError(
                "skill action must be create, patch, edit, archive, "
                "or support_file")
        name = (name or "").strip()
        if not SKILL_NAME_RE.match(name):
            raise ValueError(
                "skill name must be a lowercase slug (letters, "
                "digits, hyphens): %r" % name)
        self._check_confidence(confidence)
        path = self.skill_path(name)
        current = self._read_text(path)
        exists = bool(current)
        payload: dict = {"name": name}
        after = current

        if action == "create":
            if exists:
                raise ValueError(
                    "skill %r already exists; propose a patch instead"
                    % name)
            if not (description or "").strip():
                raise ValueError("skill create needs a description")
            problems = validate_skill_body(body)
            if problems:
                raise ValueError("skill proposal rejected: %s"
                                 % "; ".join(problems))
            self._duplicate_check(name, description, body)
            after = render_skill_markdown(
                name, description, body, declared_tools=declared_tools)
            payload.update({"description": description, "body": body,
                            "declared_tools": list(declared_tools or [])})
        elif action in ("patch", "edit"):
            if not exists:
                raise ValueError(
                    "skill %r does not exist in the user skills dir; "
                    "propose create instead" % name)
            if action == "patch":
                if not old_text or old_text not in current:
                    raise ValueError(
                        "patch old_text not found exactly once in "
                        "skill %r" % name)
                if current.count(old_text) != 1:
                    raise ValueError(
                        "patch old_text matches %d times in skill %r; "
                        "make it unique" % (current.count(old_text), name))
                after = current.replace(old_text, new_text, 1)
                payload.update({"old_text": old_text,
                                "new_text": new_text})
            else:
                fields = parse_frontmatter(current)
                new_description = description or fields.get(
                    "description", "")
                problems = validate_skill_body(body)
                if problems:
                    raise ValueError("skill proposal rejected: %s"
                                     % "; ".join(problems))
                after = render_skill_markdown(
                    name, new_description, body,
                    declared_tools=declared_tools)
                payload.update({"description": new_description,
                                "body": body,
                                "declared_tools": list(
                                    declared_tools or [])})
            # A patch may not rename the skill through frontmatter;
            # directory name and declared name stay in sync.
            declared_name = parse_frontmatter(after).get("name", name)
            if declared_name != name:
                raise ValueError(
                    "patch would rename skill %r to %r through "
                    "frontmatter; create a new skill instead"
                    % (name, declared_name))
            # The patched result must still satisfy the template.
            body_after = re.sub(r"\A---\s*\n.*?\n---\s*\n?", "", after,
                                count=1, flags=re.DOTALL)
            problems = validate_skill_body(body_after)
            if problems:
                raise ValueError(
                    "patched skill would break the quality template: %s"
                    % "; ".join(problems))
        elif action == "archive":
            if not exists:
                raise ValueError("skill %r does not exist" % name)
            after = ""
            payload.update({"archive": True})
        elif action == "support_file":
            if not exists:
                raise ValueError(
                    "support files attach to an existing skill; %r "
                    "does not exist" % name)
            clean = os.path.normpath(support_path or "")
            if (not support_path or os.path.isabs(support_path)
                    or clean.startswith("..") or clean == "SKILL.md"
                    or "/" in clean and clean.split("/")[0] in ("", "..")):
                raise ValueError(
                    "support_path must be a relative path inside the "
                    "skill directory, not SKILL.md")
            if not (support_content or "").strip():
                raise ValueError("support_file needs support_content")
            reasons = check_what_not_to_save(support_content)
            reasons.extend(lessons_not_logs_reasons(support_content))
            if reasons:
                raise ValueError("support file rejected: %s"
                                 % "; ".join(sorted(set(reasons))))
            payload.update({"support_path": clean,
                            "support_content": support_content})
            after = support_content

        diff_source = current if action != "support_file" else self._read_text(
            os.path.join(self.user_skills_dir, name,
                         payload.get("support_path", "")))
        diff = "".join(difflib.unified_diff(
            diff_source.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile="%s/SKILL.md" % name if action != "support_file"
            else "%s/%s" % (name, payload.get("support_path", "")),
            tofile="%s (proposed)" % name))
        return self._propose({
            "kind": "skill",
            "action": action,
            "skill_name": name,
            "payload": payload,
            "proposed_content": after,
            "before_sha256": sha256_text(diff_source),
            "rationale": rationale or "",
            "evidence_event_ids": [str(i) for i in
                                   (evidence_event_ids or [])],
            "confidence": confidence,
            "diff": diff,
            "provenance": self._provenance(
                author, source_session, evidence_event_ids, confidence),
            "target": name,
        })

    def _check_not_revoked(self, name: str, verb: str) -> None:
        """Refuse writes that would resurrect a revoked skill."""
        from styx_harness.settings import styx_home_dir
        from styx_harness.skills import revoked_entry

        home = styx_home_dir(self.user_home, self.styx_home)
        entry = revoked_entry(home, name)
        if entry is not None:
            raise ValueError(
                "skill %r is revoked%s; refusing to %s it. "
                "Unrevoke first: styx skills unrevoke %s"
                % (entry["name"],
                   " (%s)" % entry["reason"]
                   if entry["reason"] else "", verb, entry["name"]))

    def _approve_skill(self, entry: dict, actor: str) -> dict:
        name = entry["skill_name"]
        action = entry["action"]
        if action != "archive":
            self._check_not_revoked(name, "approve changes to")
        path = self.skill_path(name)
        payload = entry.get("payload") or {}
        if action == "support_file":
            target_path = os.path.join(self.user_skills_dir, name,
                                       payload["support_path"])
            current = self._read_text(target_path)
            if sha256_text(current) != entry.get("before_sha256"):
                raise ValueError(
                    "support file changed since the proposal was "
                    "staged; re-propose against current content")
            ledger = self._mutate_file(
                target_path, entry.get("proposed_content", ""),
                actor=actor, action="skill_support_file",
                target_kind="skill", target=name,
                evidence=entry.get("evidence_event_ids"),
                proposal_id=entry["id"],
                note=payload["support_path"])
            return {"ledger": ledger, "path": target_path}
        current = self._read_text(path)
        if sha256_text(current) != entry.get("before_sha256"):
            raise ValueError(
                "skill %r changed since the proposal was staged "
                "(before hash mismatch); re-propose against current "
                "content" % name)
        if action == "archive":
            ledger = self._append_ledger(
                actor=actor, action="skill_archive", target_kind="skill",
                target=name, before_text=current, after_text="",
                evidence=entry.get("evidence_event_ids"),
                proposal_id=entry["id"])
            self._archive_skill_dir(name)
            self._telemetry_update(name, state="archived",
                                   archived_at=_now_iso())
            return {"ledger": ledger,
                    "path": self.archived_skill_path(name)}
        ledger = self._mutate_file(
            path, entry.get("proposed_content", ""), actor=actor,
            action="skill_%s" % action, target_kind="skill",
            target=name, evidence=entry.get("evidence_event_ids"),
            proposal_id=entry["id"])
        self._telemetry_update(name, state="active",
                               created_at=_now_iso(), keep_created=True)
        return {"ledger": ledger, "path": path}

    def approve(self, proposal_id: str, actor: str = "human") -> dict:
        """Apply one pending proposal. Human act; ledger first."""
        entry = self._resolve_pending(proposal_id)
        if entry.get("kind") == "memory":
            result = self._approve_memory(entry, actor)
        elif entry.get("kind") == "skill":
            result = self._approve_skill(entry, actor)
        elif entry.get("kind") == "consolidation":
            result = self._approve_consolidation(entry, actor)
        else:
            raise ValueError("unknown proposal kind %r"
                             % entry.get("kind"))
        self._mark_resolved(entry, "approved")
        entry["status"] = "approved"
        entry["resolved_at"] = _now_iso()
        entry["ledger_id"] = result["ledger"]["id"]
        if result.get("path"):
            entry["applied_path"] = result["path"]
        return entry

    def _approve_consolidation(self, entry: dict, actor: str) -> dict:
        """Skill consolidation: merge sources into the target skill.

        Only ever reached by human approval of an opt-in curator
        proposal. Source skills are archived, never deleted.
        """
        target = entry["skill_name"]
        path = self.skill_path(target)
        current = self._read_text(path)
        if sha256_text(current) != entry.get("before_sha256"):
            raise ValueError(
                "skill %r changed since consolidation was proposed; "
                "re-propose" % target)
        ledger = self._mutate_file(
            path, entry.get("proposed_content", ""), actor=actor,
            action="skill_consolidate", target_kind="skill",
            target=target, evidence=entry.get("evidence_event_ids"),
            proposal_id=entry["id"],
            note="merged: %s" % ", ".join(entry.get("sources") or []))
        for source in entry.get("sources") or []:
            if source == target:
                continue
            source_text = self._read_text(self.skill_path(source))
            if source_text:
                self._append_ledger(
                    actor=actor, action="skill_archive",
                    target_kind="skill", target=source,
                    before_text=source_text, after_text="",
                    evidence=entry.get("evidence_event_ids"),
                    proposal_id=entry["id"],
                    note="consolidated into %s" % target)
                self._archive_skill_dir(source)
                self._telemetry_update(source, state="archived",
                                       archived_at=_now_iso())
        return {"ledger": ledger, "path": path}

    # -- telemetry and curator -------------------------------------------

    def telemetry(self) -> dict:
        try:
            with open(self.telemetry_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(
                    data.get("skills"), dict):
                return data
        except (OSError, ValueError):
            pass
        return {"skills": {}}

    def _save_telemetry(self, data: dict) -> None:
        self._write_text(self.telemetry_path,
                         json.dumps(data, indent=2, sort_keys=True) + "\n")

    def _telemetry_update(self, name: str, keep_created: bool = False,
                          **fields) -> dict:
        data = self.telemetry()
        record = data["skills"].setdefault(name, {
            "loaded": 0, "invoked": 0, "success": 0, "failure": 0,
            "pinned": False, "references": [], "state": "active",
            "created_at": _now_iso(), "last_used_at": "",
            "last_loaded_at": "", "archived_at": "",
        })
        for key, value in fields.items():
            if key == "created_at" and keep_created and record.get(
                    "created_at"):
                continue
            record[key] = value
        self._save_telemetry(data)
        return record

    def record_skill_event(self, name: str, event: str) -> dict:
        """Usage telemetry: loaded, invoked, success, failure."""
        if event not in ("loaded", "invoked", "success", "failure"):
            raise ValueError("unknown skill telemetry event %r" % event)
        data = self.telemetry()
        record = data["skills"].setdefault(name, {
            "loaded": 0, "invoked": 0, "success": 0, "failure": 0,
            "pinned": False, "references": [], "state": "active",
            "created_at": _now_iso(), "last_used_at": "",
            "last_loaded_at": "", "archived_at": "",
        })
        record[event] = int(record.get(event, 0)) + 1
        if event == "loaded":
            record["last_loaded_at"] = _now_iso()
        if event in ("invoked", "success", "failure"):
            record["last_used_at"] = _now_iso()
            if record.get("state") == "stale":
                record["state"] = "active"
        self._save_telemetry(data)
        return record

    def set_pinned(self, name: str, pinned: bool,
                   actor: str = "human") -> dict:
        record = self._telemetry_update(name, pinned=bool(pinned))
        return record

    def add_reference(self, name: str, reference: str) -> dict:
        """Mark a skill as referenced (for example by a cron job).

        Cron lands in Stage 5; the reference list exists now so the
        curator already skips referenced skills.
        """
        data = self.telemetry()
        record = data["skills"].setdefault(name, {
            "loaded": 0, "invoked": 0, "success": 0, "failure": 0,
            "pinned": False, "references": [], "state": "active",
            "created_at": _now_iso(), "last_used_at": "",
            "last_loaded_at": "", "archived_at": "",
        })
        references = record.setdefault("references", [])
        if reference not in references:
            references.append(reference)
        self._save_telemetry(data)
        return record

    def _archive_skill_dir(self, name: str) -> str:
        source = os.path.join(self.user_skills_dir, name)
        target = os.path.join(self.archive_dir, name)
        if os.path.isdir(target):
            shutil.rmtree(target)
        os.makedirs(self.archive_dir, exist_ok=True)
        if os.path.isdir(source):
            shutil.move(source, target)
        return target

    def restore_skill(self, name: str, actor: str = "human") -> dict:
        """Restore an archived skill. Archived means moved, not deleted."""
        self._check_not_revoked(name, "restore")
        archived = self.archived_skill_path(name)
        content = self._read_text(archived)
        if not content:
            raise ValueError("no archived skill %r to restore" % name)
        if os.path.isfile(self.skill_path(name)):
            raise ValueError(
                "skill %r already exists in the user skills dir" % name)
        ledger = self._append_ledger(
            actor=actor, action="skill_restore", target_kind="skill",
            target=name, before_text="", after_text=content,
            evidence=["restore from archive"])
        source = os.path.join(self.archive_dir, name)
        target = os.path.join(self.user_skills_dir, name)
        shutil.move(source, target)
        self._telemetry_update(name, state="active", archived_at="")
        return {"name": name, "path": self.skill_path(name),
                "ledger_id": ledger["id"]}

    def user_skill_names(self) -> list[str]:
        names = []
        if os.path.isdir(self.user_skills_dir):
            for entry in sorted(os.listdir(self.user_skills_dir)):
                if entry.startswith("."):
                    continue
                if os.path.isfile(os.path.join(
                        self.user_skills_dir, entry, "SKILL.md")):
                    names.append(entry)
        return names

    def archived_skill_names(self) -> list[str]:
        names = []
        if os.path.isdir(self.archive_dir):
            for entry in sorted(os.listdir(self.archive_dir)):
                if os.path.isfile(os.path.join(
                        self.archive_dir, entry, "SKILL.md")):
                    names.append(entry)
        return names

    def remove_reference(self, name: str, reference: str) -> dict:
        """Drop a reference (for example a removed cron job) so
        curator aging can see the skill again."""
        data = self.telemetry()
        record = data["skills"].setdefault(name, {
            "loaded": 0, "invoked": 0, "success": 0, "failure": 0,
            "pinned": False, "references": [], "state": "active",
            "created_at": _now_iso(), "last_used_at": "",
            "last_loaded_at": "", "archived_at": "",
        })
        record["references"] = [
            item for item in record.get("references", [])
            if item != reference]
        self._save_telemetry(data)
        return record

    def curator_run(self, now=None, actor: str = "curator",
                    dry_run: bool = False,
                    consolidate: bool = False) -> dict:
        """Age user skills: stale at stale_days, archived at archive_days.

        Pinned and referenced skills are skipped with the reason
        recorded. Archiving moves the directory; nothing is ever
        deleted and restore brings it back. Consolidation proposals
        are opt-in (consolidate=True) and only ever land in the
        inbox for human approval.
        """
        moment = now or datetime.now(timezone.utc)
        if isinstance(moment, str):
            moment = _parse_iso(moment) or datetime.now(timezone.utc)
        report = {"stale": [], "archived": [], "skipped": [],
                  "active": [], "consolidation_proposals": [],
                  "dry_run": bool(dry_run)}
        telemetry = self.telemetry()["skills"]
        for name in self.user_skill_names():
            record = telemetry.get(name, {})
            if record.get("pinned"):
                report["skipped"].append(
                    {"name": name, "reason": "pinned"})
                continue
            if record.get("references"):
                report["skipped"].append({
                    "name": name,
                    "reason": "referenced by %s"
                              % ", ".join(record["references"])})
                continue
            last = (_parse_iso(record.get("last_used_at", ""))
                    or _parse_iso(record.get("created_at", "")))
            if last is None:
                try:
                    mtime = os.path.getmtime(self.skill_path(name))
                    last = datetime.fromtimestamp(mtime, timezone.utc)
                except OSError:
                    last = moment
            age_days = (moment - last).total_seconds() / 86400.0
            if age_days >= self.archive_days:
                if not dry_run:
                    content = self._read_text(self.skill_path(name))
                    self._append_ledger(
                        actor=actor, action="skill_archive",
                        target_kind="skill", target=name,
                        before_text=content, after_text="",
                        evidence=["unused %.1f days (archive at %d)"
                                  % (age_days, self.archive_days)])
                    self._archive_skill_dir(name)
                    self._telemetry_update(name, state="archived",
                                           archived_at=_now_iso())
                report["archived"].append(
                    {"name": name, "age_days": round(age_days, 1)})
            elif age_days >= self.stale_days:
                if not dry_run and record.get("state") != "stale":
                    content = self._read_text(self.skill_path(name))
                    self._append_ledger(
                        actor=actor, action="skill_stale",
                        target_kind="skill", target=name,
                        before_text=content, after_text=content,
                        evidence=["unused %.1f days (stale at %d)"
                                  % (age_days, self.stale_days)])
                    self._telemetry_update(name, state="stale")
                report["stale"].append(
                    {"name": name, "age_days": round(age_days, 1)})
            else:
                report["active"].append(
                    {"name": name, "age_days": round(age_days, 1)})
        if consolidate and not dry_run:
            report["consolidation_proposals"] = \
                self._propose_consolidations(actor=actor)
        return report

    def _propose_consolidations(self, actor: str = "curator") -> list[dict]:
        """Opt-in merge proposals for similar skill pairs. Inbox only."""
        proposals = []
        # Revoked skills never enter consolidation: merging one
        # into a loadable skill would move its instructions under
        # a name the deny list does not block.
        from styx_harness.settings import styx_home_dir
        from styx_harness.skills import load_revoked

        revoked, revoked_error = load_revoked(
            styx_home_dir(self.user_home, self.styx_home))
        if revoked_error:
            return proposals
        names = [name for name in self.user_skill_names()
                 if name.casefold() not in revoked]
        bodies = {}
        for name in names:
            text = self._read_text(self.skill_path(name))
            fields = parse_frontmatter(text)
            body = re.sub(r"\A---\s*\n.*?\n---\s*\n?", "", text,
                          count=1, flags=re.DOTALL)
            bodies[name] = (fields, body)
        pending_targets = {
            entry.get("skill_name") for entry in self.pending()
            if entry.get("kind") == "consolidation"}
        for index, left in enumerate(names):
            for right in names[index + 1:]:
                left_fields, left_body = bodies[left]
                right_fields, right_body = bodies[right]
                score = similarity(
                    "%s %s" % (left_fields.get("description", ""),
                                skill_sections(left_body).get(
                                    "trigger", "")),
                    "%s %s" % (right_fields.get("description", ""),
                                skill_sections(right_body).get(
                                    "trigger", "")))
                if score < 0.5 or left in pending_targets:
                    continue
                merged_body = (
                    left_body.strip()
                    + "\n\n## Merged from %s\n\n" % right
                    + right_body.strip() + "\n")
                # The merged body keeps the target template sections;
                # validate before staging so approval cannot break it.
                if validate_skill_body(merged_body):
                    continue
                after = render_skill_markdown(
                    left, left_fields.get("description", ""), merged_body)
                current = self._read_text(self.skill_path(left))
                diff = "".join(difflib.unified_diff(
                    current.splitlines(keepends=True),
                    after.splitlines(keepends=True),
                    fromfile="%s/SKILL.md" % left,
                    tofile="%s (consolidated)" % left))
                entry = self._propose({
                    "kind": "consolidation",
                    "action": "merge",
                    "skill_name": left,
                    "sources": [right],
                    "proposed_content": after,
                    "before_sha256": sha256_text(current),
                    "rationale": (
                        "Skills %r and %r overlap (similarity %.2f). "
                        "Approving merges %r into %r and archives "
                        "%r; rejecting changes nothing."
                        % (left, right, score, right, left, right)),
                    "evidence_event_ids": [],
                    "confidence": round(score, 2),
                    "diff": diff,
                    "provenance": self._provenance(
                        actor, "", [], round(score, 2)),
                    "target": left,
                })
                proposals.append({"id": entry["id"], "target": left,
                                  "sources": [right],
                                  "similarity": round(score, 2)})
                pending_targets.add(left)
        return proposals

    # -- rollback ----------------------------------------------------------

    def _find_ledger_entry(self, reference: str) -> dict:
        matches = [entry for entry in self.ledger_entries()
                   if entry["id"].startswith(reference or "")
                   or entry.get("after_sha256", "").startswith(
                       reference or "")
                   or entry.get("before_sha256", "").startswith(
                       reference or "")]
        if len(matches) != 1:
            raise ValueError(
                "no unique ledger entry matches hash %r (%d matches)"
                % (reference, len(matches)))
        return matches[0]

    def rollback(self, reference: str, actor: str = "human",
                 target_kind: str = "") -> dict:
        """Restore prior content by ledger entry id or content hash.

        The rollback itself is a ledger entry, so it can be rolled
        back in turn. Restoring empty prior content removes the
        file (or re-archives a restored skill) exactly as the
        original mutation found it.
        """
        entry = self._find_ledger_entry(reference)
        if target_kind and entry["target_kind"] != target_kind:
            raise ValueError(
                "ledger entry %s is a %s mutation, not %s"
                % (entry["id"][:12], entry["target_kind"], target_kind))
        before = entry.get("before_content", "")
        if entry["target_kind"] == "memory":
            kind = ("user" if entry["target"] == MEMORY_FILENAMES["user"]
                    else "memory")
            path = self.memory.memory_path(kind)
            current = self._read_text(path)
            ledger = self._append_ledger(
                actor=actor, action="memory_rollback",
                target_kind="memory", target=entry["target"],
                before_text=current, after_text=before,
                evidence=["rollback of ledger %s" % entry["id"]])
            if before:
                self._write_text(path, before)
            elif os.path.isfile(path):
                os.remove(path)
            return {"target": entry["target"], "path": path,
                    "ledger_id": ledger["id"],
                    "restored_sha256": sha256_text(before)}
        name = entry["target"]
        path = self.skill_path(name)
        current = self._read_text(path)
        ledger = self._append_ledger(
            actor=actor, action="skill_rollback", target_kind="skill",
            target=name, before_text=current, after_text=before,
            evidence=["rollback of ledger %s" % entry["id"]])
        if before:
            self._write_text(path, before)
            self._telemetry_update(name, state="active", archived_at="")
        else:
            # Prior state was "no such skill": archive, never delete,
            # so the rolled-back content stays recoverable.
            if os.path.isfile(path):
                self._archive_skill_dir(name)
                self._telemetry_update(name, state="archived",
                                       archived_at=_now_iso())
        return {"target": name, "path": path,
                "ledger_id": ledger["id"],
                "restored_sha256": sha256_text(before)}

    # -- journey -----------------------------------------------------------

    def journey(self, limit: int = 200) -> list[dict]:
        """Audit timeline of learnings from inbox, ledger, reflections."""
        items = []
        for entry in self.inbox_entries():
            provenance = entry.get("provenance") or {}
            items.append({
                "ts": entry.get("created_at", ""),
                "actor": provenance.get("author", "?"),
                "action": "proposed %s %s" % (entry.get("kind", "?"),
                                              entry.get("action", "")),
                "target": entry.get("target")
                          or entry.get("skill_name") or "",
                "detail": "proposal %s, confidence %s, session %s" % (
                    entry["id"], entry.get("confidence"),
                    provenance.get("source_session") or "-"),
                "hash": "",
            })
            if entry.get("status") in ("approved", "rejected"):
                items.append({
                    "ts": entry.get("resolved_at", ""),
                    "actor": "human",
                    "action": entry["status"],
                    "target": entry.get("target")
                              or entry.get("skill_name") or "",
                    "detail": "proposal %s" % entry["id"],
                    "hash": "",
                })
        for entry in self.ledger_entries():
            items.append({
                "ts": entry.get("ts", ""),
                "actor": entry.get("actor", "?"),
                "action": entry.get("action", ""),
                "target": entry.get("target", ""),
                "detail": "sha256 %s -> %s%s" % (
                    entry.get("before_sha256", "")[:12],
                    entry.get("after_sha256", "")[:12],
                    ("; " + entry["note"]) if entry.get("note") else ""),
                "hash": entry.get("id", ""),
            })
        for record in self._read_jsonl(self.reflections_path):
            items.append({
                "ts": record.get("created_at", ""),
                "actor": "reflection",
                "action": "reflection run (%s)" % record.get("mode", ""),
                "target": record.get("session_id", ""),
                "detail": "%d proposal(s), %d rejected, cost %s" % (
                    len(record.get("proposals") or []),
                    len(record.get("rejected") or []),
                    record.get("cost_usd")
                    if record.get("cost_known") else "unknown"),
                "hash": "",
            })
        items.sort(key=lambda item: (item["ts"], item["action"],
                                     item["target"]))
        if limit and len(items) > limit:
            items = items[-int(limit):]
        return items

    def record_reflection(self, record: dict) -> dict:
        record = dict(record)
        record.setdefault("id", self._new_id(json.dumps(
            record, sort_keys=True, default=str)))
        record.setdefault("created_at", _now_iso())
        self._append_jsonl(self.reflections_path, redact_value(record))
        return record


def consolidate_memory_text(current: str, cap: int,
                            extra_text: str = "") -> str:
    """Deterministic consolidation: dedupe lines, fit the cap.

    Duplicate and blank lines collapse first. If the result still
    exceeds the cap, oldest lines drop first and the diff shown to
    the human makes every drop visible before approval; the ledger
    keeps the full prior content either way.
    """
    lines = []
    seen = set()
    for raw in (current or "").splitlines():
        line = raw.strip()
        if not line or line in seen:
            continue
        seen.add(line)
        lines.append(line if line.startswith("- ") else "- " + line)
    if extra_text:
        addition = "- " + extra_text.strip()
        if addition not in seen:
            lines.append(addition)
    text = "\n".join(lines) + ("\n" if lines else "")
    while len(text) > cap and len(lines) > 1:
        lines.pop(0)
        text = "\n".join(lines) + "\n"
    if len(text) > cap:
        text = text[:cap]
    return text


def render_proposal(entry: dict) -> str:
    provenance = entry.get("provenance") or {}
    lines = [
        "Proposal %s [%s %s] status=%s" % (
            entry["id"], entry.get("kind", "?"),
            entry.get("action", ""), entry.get("status", "?")),
        "Target: %s" % (entry.get("target")
                        or entry.get("skill_name") or "-"),
        "Provenance: author=%s session=%s events=%s date=%s "
        "confidence=%s" % (
            provenance.get("author", "?"),
            provenance.get("source_session") or "-",
            ",".join(provenance.get("event_ids") or []) or "-",
            provenance.get("date", "-"),
            entry.get("confidence")),
    ]
    if entry.get("rationale"):
        lines.append("Rationale: %s" % entry["rationale"])
    if entry.get("cap"):
        cap = entry["cap"]
        lines.append("Memory cap: %d/%d chars used, %d after approval"
                     % (cap["used"], cap["cap"], cap["after"]))
    if entry.get("text") and entry.get("kind") == "memory" \
            and entry.get("action") == "append":
        lines.append("Text: %s" % entry["text"])
    if entry.get("diff"):
        lines.append("Diff:")
        lines.append(entry["diff"].rstrip())
    lines.append("Approve: styx inbox approve %s   Reject: "
                 "styx inbox reject %s" % (entry["id"], entry["id"]))
    return "\n".join(lines)


def render_inbox(entries: list[dict]) -> str:
    if not entries:
        return "inbox empty: no pending learning proposals"
    lines = ["Learning inbox (%d pending). Nothing here has taken "
             "effect; approval is a human act." % len(entries)]
    for entry in entries:
        provenance = entry.get("provenance") or {}
        lines.append("- %s [%s %s] %s (from %s, session %s, "
                     "confidence %s)" % (
                         entry["id"], entry.get("kind", "?"),
                         entry.get("action", ""),
                         entry.get("target")
                         or entry.get("skill_name") or "",
                         provenance.get("author", "?"),
                         provenance.get("source_session") or "-",
                         entry.get("confidence")))
    lines.append("Show: styx inbox show <id>   Approve: styx inbox "
                 "approve <id>   Reject: styx inbox reject <id>")
    return "\n".join(lines)


def render_journey(items: list[dict]) -> str:
    if not items:
        return "journey empty: no learning events recorded yet"
    lines = ["Learning journey (proposals, approvals, rejections, "
             "curator actions, rollbacks):"]
    for item in items:
        lines.append("%s  %-10s %-24s %-24s %s%s" % (
            item["ts"] or "-", item["actor"], item["action"],
            item["target"], item["detail"],
            ("  ledger " + item["hash"][:12]) if item["hash"] else ""))
    return "\n".join(lines)


# -- proposal tool schemas (shared by runtime and reflection) -----------

MEMORY_PROPOSE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "memory_propose",
        "description": "Propose a curated memory entry. Staged for "
                       "human approval; never takes effect "
                       "immediately and never grants authority.",
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["memory", "user"]},
                "text": {"type": "string"},
                "rationale": {"type": "string"},
                "evidence_event_ids": {"type": "array",
                                       "items": {"type": "string"}},
                "confidence": {"type": "number", "minimum": 0,
                               "maximum": 1},
            },
            "required": ["kind", "text"],
            "additionalProperties": False,
        },
    },
}

SKILL_PROPOSE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "skill_propose",
        "description": "Propose creating, patching, editing, "
                       "archiving a skill, or adding a support "
                       "file. Staged in the learning inbox for "
                       "human approval; never writes directly and "
                       "never grants authority. Body must contain "
                       "Trigger, Procedure, Pitfalls, Verification, "
                       "and Rollback sections: lessons, not logs.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["create", "patch", "edit",
                                    "archive", "support_file"]},
                "name": {"type": "string"},
                "description": {"type": "string"},
                "body": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "support_path": {"type": "string"},
                "support_content": {"type": "string"},
                "declared_tools": {"type": "array",
                                   "items": {"type": "string"}},
                "rationale": {"type": "string"},
                "evidence_event_ids": {"type": "array",
                                       "items": {"type": "string"}},
                "confidence": {"type": "number", "minimum": 0,
                               "maximum": 1},
            },
            "required": ["action", "name"],
            "additionalProperties": False,
        },
    },
}

SESSION_SEARCH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "session_search",
        "description": "Search past sessions, messages, and tool "
                       "calls by keyword (SQLite FTS5, no LLM "
                       "calls). Read-only and plan-safe. Modes: "
                       "discovery, scroll, read, browse.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "mode": {"type": "string",
                         "enum": ["discovery", "scroll", "read",
                                  "browse"]},
                "session_id": {"type": "string"},
                "around_seq": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
}

REFLECTION_SYSTEM_PROMPT = (
    "You are the Styx reflection agent. Re-read the finished "
    "session digest and propose only durable lessons through "
    "memory_propose and skill_propose. You cannot write anything "
    "directly: every proposal is staged in a human approval inbox "
    "with provenance, and learning never grants authority. "
    "Preference order: patch a loaded skill first, then patch an "
    "umbrella skill, then add a support file, and only then create "
    "a new skill. Never save transient errors, missing or invalid "
    "credentials, one-off narratives, secrets, or personal data "
    "beyond need. Skill bodies need Trigger, Procedure, Pitfalls, "
    "Verification, and Rollback sections: lessons, not logs, never "
    "a transcript. Every proposal needs a rationale, evidence "
    "event ids from the digest, and a confidence between 0 and 1. "
    "If nothing durable was learned, propose nothing and say so."
)


def _normalize_provider_turn(turn) -> dict:
    if isinstance(turn, dict):
        text = turn.get("text", turn.get("content", "")) or ""
        raw_calls = turn.get("tool_calls") or []
        usage = turn.get("usage") or {}
    else:
        text = getattr(turn, "text", "") or ""
        raw_calls = getattr(turn, "tool_calls", []) or []
        usage_obj = getattr(turn, "usage", None)
        if usage_obj is None:
            usage = {}
        elif isinstance(usage_obj, dict):
            usage = usage_obj
        else:
            usage = {
                "input_tokens": getattr(usage_obj, "input_tokens", 0),
                "output_tokens": getattr(usage_obj, "output_tokens", 0),
                "total_tokens": getattr(usage_obj, "total_tokens", 0),
                "cost_usd": getattr(usage_obj, "cost_usd", None),
            }
    calls = []
    for item in raw_calls:
        if isinstance(item, dict):
            function = item.get("function") or {}
            name = item.get("name") or function.get("name") or ""
            arguments = item.get("arguments",
                                 function.get("arguments", {}))
            call_id = item.get("id") or ""
        else:
            name = getattr(item, "name", "") or ""
            arguments = getattr(item, "arguments", {}) or {}
            call_id = getattr(item, "id", "") or ""
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        calls.append({"id": call_id or "reflection_%d" % len(calls),
                      "name": str(name),
                      "arguments": arguments if isinstance(
                          arguments, dict) else {}})
    if not isinstance(usage, dict):
        usage = {}
    return {"text": str(text), "calls": calls, "usage": usage}


def session_digest(events: list[dict], max_chars: int = 12000) -> dict:
    """Compact, redacted digest of one session for reflection/learn."""
    task = ""
    final_text = ""
    tool_sequence = []
    failures = []
    loaded_skills = []
    event_ids = []
    for event in events:
        payload = event.get("payload") or {}
        event_ids.append(event.get("event_id", ""))
        kind = event.get("type", "")
        if kind == "session_started":
            task = str(payload.get("task") or task)
        elif kind == "tool_call":
            name = str(payload.get("name") or "")
            if name:
                tool_sequence.append(name)
            if name == "skill":
                args = payload.get("arguments") or {}
                skill_name = str(args.get("name") or "")
                if skill_name and skill_name not in loaded_skills:
                    loaded_skills.append(skill_name)
        elif kind == "tool_result" and not payload.get("ok", True):
            failures.append("%s: %s" % (payload.get("name", "tool"),
                                        payload.get("error", "")))
        elif kind in ("session_finished", "session_stopped",
                      "session_failed"):
            final_text = str(payload.get("final_text")
                             or payload.get("summary") or final_text)
    lines = [
        "Task: %s" % redact_text(task),
        "Tools used in order: %s" % (", ".join(tool_sequence) or "none"),
        "Skills loaded: %s" % (", ".join(loaded_skills) or "none"),
        "Failures: %s" % ("; ".join(redact_text(f) for f in failures)
                           or "none"),
        "Final summary: %s" % redact_text(final_text),
        "Event ids: %s" % ", ".join(event_ids),
    ]
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n[digest truncated]"
    return {"text": text, "task": task, "final_text": final_text,
            "tool_sequence": tool_sequence, "failures": failures,
            "loaded_skills": loaded_skills, "event_ids": event_ids}


def _preference_order_check(store: LearningStore, digest: dict,
                            args: dict) -> str:
    """Enforce patch-loaded, then umbrella, then support, then new.

    A create proposal that overlaps a loaded or umbrella skill is
    refused with the preferred target named, so the reflection
    model can retry as a patch inside the same run.
    """
    if args.get("action") != "create":
        return ""
    candidate = "%s %s %s" % (
        str(args.get("name", "")).replace("-", " "),
        args.get("description", ""),
        skill_sections(args.get("body", "")).get("trigger", ""))
    existing = store.existing_skills()
    for loaded in digest.get("loaded_skills") or []:
        skill = existing.get(loaded)
        if skill is None:
            continue
        score = similarity(candidate, "%s %s" % (
            loaded.replace("-", " "), skill.description))
        if score >= 0.3:
            return ("preference order: patch the loaded skill %r "
                    "instead of creating a new skill (overlap %.2f)"
                    % (loaded, score))
    for name, skill in sorted(existing.items()):
        fields = {}
        try:
            with open(skill.path, "r", encoding="utf-8",
                      errors="replace") as handle:
                fields = parse_frontmatter(handle.read(8192))
        except OSError:
            pass
        is_umbrella = (fields.get("kind", "").lower() == "umbrella"
                       or fields.get("umbrella", "").lower()
                       in ("true", "yes", "1"))
        if not is_umbrella:
            continue
        score = similarity(candidate, "%s %s" % (
            name.replace("-", " "), skill.description))
        if score >= 0.3:
            return ("preference order: patch the umbrella skill %r "
                    "or add a support file to it instead of creating "
                    "a new skill (overlap %.2f)" % (name, score))
    return ""


def run_reflection(store: LearningStore, event_store, session_id: str,
                   provider, mode: str = "manual",
                   max_turns: int = 4) -> dict:
    """Background reflection into the inbox. Never writes directly.

    The reflection model gets exactly two tools, memory_propose and
    skill_propose, both staging-only. Any other tool call, any
    proposal failing the what-not-to-save list or the quality
    template, and any create that should have been a patch is
    rejected, recorded, and fed back so the model can correct
    itself within the turn budget. Usage and cost are recorded;
    cost stays unknown when the provider does not report it.
    """
    events = event_store.list_events(session_id)
    if not events:
        raise ValueError("no events for session %r" % session_id)
    digest = session_digest(events)
    messages = [
        {"role": "system", "content": REFLECTION_SYSTEM_PROMPT},
        {"role": "user", "content":
         "Reflect on this finished session and propose durable "
         "lessons only.\n\n" + digest["text"]},
    ]
    tools = [MEMORY_PROPOSE_SCHEMA, SKILL_PROPOSE_SCHEMA]
    proposals: list[dict] = []
    rejected: list[dict] = []
    usage_total = {"input_tokens": 0, "output_tokens": 0,
                   "total_tokens": 0}
    cost_usd = None
    turns = 0
    valid_event_ids = set(digest["event_ids"])
    while turns < max(1, int(max_turns)):
        turns += 1
        turn = _normalize_provider_turn(
            provider.complete(messages, tools))
        for key in usage_total:
            value = turn["usage"].get(key)
            if isinstance(value, (int, float)) \
                    and not isinstance(value, bool):
                usage_total[key] += int(value)
        reported_cost = turn["usage"].get("cost_usd")
        if isinstance(reported_cost, (int, float)) \
                and not isinstance(reported_cost, bool):
            cost_usd = (cost_usd or 0.0) + float(reported_cost)
        if not turn["calls"]:
            break
        messages.append({"role": "assistant",
                         "content": turn["text"],
                         "tool_calls": [{
                             "id": call["id"], "type": "function",
                             "function": {
                                 "name": call["name"],
                                 "arguments": json.dumps(
                                     call["arguments"])},
                         } for call in turn["calls"]]})
        for call in turn["calls"]:
            name, args = call["name"], call["arguments"]
            result_text = ""
            try:
                if name not in ("memory_propose", "skill_propose"):
                    raise ValueError(
                        "reflection may only call memory_propose and "
                        "skill_propose; %r is not available and "
                        "nothing was written" % name)
                rationale = str(args.get("rationale") or "").strip()
                if not rationale:
                    raise ValueError(
                        "strict proposal schema: rationale is required")
                confidence = args.get("confidence")
                if confidence is None:
                    raise ValueError(
                        "strict proposal schema: confidence is required")
                evidence = [str(item) for item in
                            (args.get("evidence_event_ids") or [])
                            if str(item) in valid_event_ids]
                if not evidence:
                    # Provenance is attached by the harness from the
                    # session itself when the model cites nothing
                    # verifiable; unknown ids are never trusted.
                    evidence = digest["event_ids"][-5:]
                if name == "memory_propose":
                    entry = store.propose_memory(
                        str(args.get("kind", "")),
                        str(args.get("text", "")),
                        rationale=rationale,
                        evidence_event_ids=evidence,
                        confidence=confidence, author="reflection",
                        source_session=session_id)
                else:
                    preference = _preference_order_check(
                        store, digest, args)
                    if preference:
                        raise ValueError(preference)
                    entry = store.propose_skill(
                        str(args.get("action", "")),
                        str(args.get("name", "")),
                        description=str(args.get("description", "")),
                        body=str(args.get("body", "")),
                        old_text=str(args.get("old_text", "")),
                        new_text=str(args.get("new_text", "")),
                        support_path=str(args.get("support_path", "")),
                        support_content=str(
                            args.get("support_content", "")),
                        declared_tools=args.get("declared_tools"),
                        rationale=rationale,
                        evidence_event_ids=evidence,
                        confidence=confidence, author="reflection",
                        source_session=session_id)
                proposals.append({"id": entry["id"],
                                  "kind": entry["kind"],
                                  "action": entry["action"],
                                  "target": entry.get("target", "")})
                result_text = ("Proposal %s staged in the learning "
                               "inbox for human approval."
                               % entry["id"])
            except ValueError as exc:
                rejected.append({"tool": name, "error": str(exc)})
                result_text = "Proposal rejected: %s" % exc
            messages.append({"role": "tool",
                             "tool_call_id": call["id"],
                             "name": name, "content": result_text})
    record = store.record_reflection({
        "session_id": session_id,
        "mode": mode,
        "turns": turns,
        "proposals": proposals,
        "rejected": rejected,
        "usage": usage_total,
        "cost_usd": cost_usd,
        "cost_known": cost_usd is not None,
        "loaded_skills": digest["loaded_skills"],
    })
    return record


# -- /learn ---------------------------------------------------------------

def _slugify(text: str, fallback: str = "learned-skill") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    slug = slug[:64].strip("-")
    return slug or fallback


def distil_to_skill_body(title: str, source_label: str,
                         text: str) -> tuple[str, str]:
    """Deterministic distillation into the quality template.

    Used when no provider distils the source. Headings and list
    items become procedure steps; the result is labelled with its
    provenance and a modest confidence so a human reviews it as a
    draft lesson, not a verified procedure.
    """
    clean = redact_text(text or "")
    headings = []
    steps = []
    for line in clean.splitlines():
        stripped = line.strip()
        heading = re.match(r"^#{1,3}\s+(.+)$", stripped)
        if heading:
            headings.append(heading.group(1).strip())
            continue
        item = re.match(r"^(?:[-*]|\d+[.)])\s+(.+)$", stripped)
        if item and len(item.group(1)) > 8:
            steps.append(item.group(1).strip())
    if not steps:
        sentences = re.split(r"(?<=[.!?])\s+", " ".join(clean.split()))
        steps = [sentence.strip() for sentence in sentences
                 if len(sentence.strip()) > 30][:6]
    steps = steps[:10] or ["Read the source and extract the "
                           "repeatable steps before acting."]
    description = ("Learned from %s: %s" % (source_label, title))[:200]
    body = "\n".join([
        "## Trigger",
        "Use when working on: %s (source: %s)." % (title, source_label),
        "",
        "## Procedure",
        "\n".join("%d. %s" % (index + 1, step)
                  for index, step in enumerate(steps)),
        "",
        "## Pitfalls",
        "- Source claims may be stale or context-specific; verify "
        "against the current workspace before following them.",
        "- Do not copy secrets, credentials, or personal data from "
        "the source into memory or skills.",
        "",
        "## Verification",
        "- Re-run the relevant checks after applying the procedure "
        "and confirm the outcome matches the source intent.",
        "",
        "## Rollback",
        "- Remove or archive this skill (styx skills propose "
        "--action archive) if the procedure proves wrong; the "
        "ledger keeps its history.",
        "",
    ])
    return description, body


def learn_from_source(store: LearningStore, source: str, *,
                      name: str = "", event_store=None,
                      fetch_fn=None, author: str = "learn") -> dict:
    """Distil a file, URL, or session id into an inbox skill proposal.

    URL fetching goes through the caller's fetch function, which
    the CLI wires to the web_fetch gate (exact approval, SSRF
    guard, redaction). This function never fetches on its own.
    """
    source = (source or "").strip()
    if not source:
        raise ValueError("learn needs a file path, URL, or session id")
    evidence: list[str] = []
    source_session = ""
    if source.startswith(("http://", "https://")):
        if fetch_fn is None:
            raise ValueError(
                "URL learning needs the web_fetch gate; no fetch "
                "function was provided, so nothing was fetched")
        text = fetch_fn(source)
        title_match = re.search(r"(?m)^#\s+(.+)$", text)
        title = (title_match.group(1).strip() if title_match
                 else source.rstrip("/").rsplit("/", 1)[-1] or source)
        label = source
    elif os.path.isfile(source):
        with open(source, "r", encoding="utf-8",
                  errors="replace") as handle:
            text = handle.read(60000)
        title_match = re.search(r"(?m)^#\s+(.+)$", text)
        title = (title_match.group(1).strip() if title_match
                 else os.path.splitext(os.path.basename(source))[0])
        label = os.path.basename(source)
    else:
        if event_store is None:
            raise ValueError(
                "%r is not a file or URL and no event store was "
                "provided to treat it as a session id" % source)
        events = event_store.list_events(source)
        if not events:
            raise ValueError("no session or file matches %r" % source)
        digest = session_digest(events)
        source_session = source
        evidence = digest["event_ids"][-5:]
        title = digest["task"][:80] or ("session " + source)
        steps = []
        seen = set()
        for tool in digest["tool_sequence"]:
            if tool not in seen:
                seen.add(tool)
                steps.append("Use the %s tool for its step, then "
                             "verify the result before continuing."
                             % tool)
        text = "# %s\n\n%s\n\n%s" % (
            title, digest["final_text"],
            "\n".join("- " + step for step in steps))
        label = "session " + source
    skill_name = _slugify(name or title)
    description, body = distil_to_skill_body(title, label, text)
    return store.propose_skill(
        "create", skill_name, description=description, body=body,
        rationale="Distilled by /learn from %s. Review before "
                  "approving; deterministic distillation, not a "
                  "verified procedure." % label,
        evidence_event_ids=evidence, confidence=0.5, author=author,
        source_session=source_session)


# -- trajectory export ------------------------------------------------------

TRAJECTORY_FORMAT = "styx-trajectory/1"


def export_trajectory(event_store, session_id: str,
                      out_path: str) -> dict:
    """Export session trajectories as deterministic JSONL.

    Format styx-trajectory/1, one JSON object per line, keys
    sorted, no export timestamp, so the same event log always
    exports byte-identical output:
      trajectory_header  format, session_id, event_count
      event              seq, event_id, created_at, type, payload
                         (secret-redacted), event_hash
      trajectory_summary status, usage, cost_usd (null when
                         unknown), tool_calls, outcomes, final_text
    With session_id "all", sessions export in first-event order,
    each as its own header/events/summary block.
    """
    from styx_harness.session_search import SessionSearch

    if session_id == "all":
        search = SessionSearch(event_store.path)
        try:
            session_ids = search.session_ids()
        finally:
            search.close()
    else:
        session_ids = [session_id]
    lines = []
    exported = []
    for current in session_ids:
        events = event_store.list_events(current)
        if not events:
            raise ValueError("no events for session %r" % current)
        replay = event_store.replay(current)
        lines.append(json.dumps({
            "type": "trajectory_header",
            "format": TRAJECTORY_FORMAT,
            "session_id": current,
            "event_count": len(events),
        }, sort_keys=True))
        outcomes = {"ok": 0, "error": 0}
        tool_calls = 0
        for event in events:
            payload = redact_value(event.get("payload") or {})
            if event["type"] == "tool_call":
                tool_calls += 1
            if event["type"] == "tool_result":
                if payload.get("ok", True):
                    outcomes["ok"] += 1
                else:
                    outcomes["error"] += 1
            lines.append(json.dumps({
                "type": "event",
                "session_id": current,
                "seq": event["seq"],
                "event_id": event["event_id"],
                "created_at": event["created_at"],
                "event_type": event["type"],
                "payload": payload,
                "event_hash": event["event_hash"],
            }, sort_keys=True))
        lines.append(json.dumps({
            "type": "trajectory_summary",
            "session_id": current,
            "status": replay.get("status", "unknown"),
            "usage": replay.get("usage", {}),
            "cost_usd": replay.get("cost_usd"),
            "tool_calls": tool_calls,
            "outcomes": outcomes,
            "final_text": redact_text(replay.get("final_text", "")),
            "last_hash": replay.get("last_hash", ""),
        }, sort_keys=True))
        exported.append(current)
    directory = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(directory, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return {"sessions": exported, "lines": len(lines),
            "out": os.path.abspath(out_path),
            "format": TRAJECTORY_FORMAT}
